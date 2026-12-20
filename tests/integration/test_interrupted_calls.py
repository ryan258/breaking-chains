"""Offline crash/restart proof using only temporary canonical records and fake runners."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from forge.application.budgets import DepthBudget, live_run_confirmation_prompt
from forge.application.orchestrator import InvestigationOrchestrator
from forge.application.preview_runner import DeterministicSpecialistRunner
from forge.domain.decisions import DecisionKind, submit_decision
from forge.domain.investigation import (
    DepthMode,
    InvestigationWorkflow,
    WorkflowStage,
    WorkflowStatus,
)
from forge.domain.model_calls import ModelRole
from forge.persistence.markdown import MarkdownInvestigationRepository
from forge.persistence.metadata import ApprovalBatch, ExecutionMode, InvestigationRecord
from forge.persistence.sqlite import SQLiteProjection
from forge.persistence.unit_of_work import InvestigationUnitOfWork

AT = datetime(2026, 10, 26, 12, tzinfo=UTC)


def approved_record():
    prompt = live_run_confirmation_prompt(
        investigation_id="inv_interruption",
        depth=DepthMode.QUICK,
        budget=DepthBudget(max_calls=6, max_output_tokens_per_call=1200),
        source_attached=False,
    )
    return InvestigationRecord(
        id="inv_interruption",
        seed="What survives a process stop before its result was saved?",
        workflow=InvestigationWorkflow.start(depth=DepthMode.QUICK, at=AT),
        decisions=(submit_decision(prompt, "A"),),
        live_execution_approved=True,
        execution_mode=ExecutionMode.LIVE,
        approval_batch=ApprovalBatch(
            id="batch-before-stop",
            receipts_at_start=0,
            max_calls=6,
            max_output_tokens_per_call=1200,
        ),
    )


def repository(tmp_path):
    return InvestigationUnitOfWork(
        MarkdownInvestigationRepository(tmp_path / "records"),
        SQLiteProjection(tmp_path / "projection.sqlite3"),
    )


def orchestrator(store, runner, tmp_path):
    tick = AT

    def clock():
        nonlocal tick
        tick += timedelta(seconds=1)
        return tick

    return InvestigationOrchestrator(
        store=store,
        specialists=runner,
        clock=clock,
        lock_root=tmp_path / "locks",
    )


class StopDuringCall:
    def __init__(self, store):
        self.store = store
        self.calls = []

    async def run(self, role, record):
        self.calls.append(role)
        saved = self.store.load(record.id)
        assert saved.pending_model_attempt.role is role
        assert saved.pending_model_attempt.stage is record.workflow.stage
        raise asyncio.CancelledError("simulated hard interruption, no provider involved")


async def interrupted(tmp_path):
    store = repository(tmp_path)
    store.save(approved_record())
    stopping = StopDuringCall(store)
    with pytest.raises(asyncio.CancelledError):
        await orchestrator(store, stopping, tmp_path).run_until_checkpoint("inv_interruption")
    assert stopping.calls == [ModelRole.LEAD]
    return store


@pytest.mark.asyncio
async def test_restart_preserves_unknown_attempt_and_never_replays_it(tmp_path: Path):
    store = await interrupted(tmp_path)
    # Construct a fresh repository and orchestrator: recovery is on disk, not in memory.
    store = repository(tmp_path)
    runner = DeterministicSpecialistRunner()
    restarted = orchestrator(store, runner, tmp_path)
    view = await restarted.run_until_checkpoint("inv_interruption")
    again = await restarted.run_until_checkpoint(view.record.id)
    assert view.prompt.kind is DecisionKind.RECOVERY
    assert "may have completed or been billed" in view.prompt.question
    assert again.prompt == view.prompt
    assert view.record.model_receipts == ()
    assert runner.calls == []
    assert store.load(view.record.id).pending_model_attempt.role is ModelRole.LEAD


@pytest.mark.asyncio
async def test_uncertain_spend_cannot_reuse_the_old_approved_batch(tmp_path: Path):
    store = await interrupted(tmp_path)
    runner = DeterministicSpecialistRunner()
    restarted = orchestrator(store, runner, tmp_path)
    view = await restarted.run_until_checkpoint("inv_interruption")
    refused = await restarted.submit_decision(
        view.record.id, prompt_id=view.prompt.id, raw_choice="A"
    )
    assert "fresh bounded approval" in refused.error
    assert refused.record.pending_model_attempt is not None
    assert runner.calls == []


@pytest.mark.asyncio
async def test_pause_keeps_uncertainty_and_reasks_on_resume(tmp_path: Path):
    store = await interrupted(tmp_path)
    runner = DeterministicSpecialistRunner()
    restarted = orchestrator(store, runner, tmp_path)
    view = await restarted.run_until_checkpoint("inv_interruption")
    paused = await restarted.submit_decision(
        view.record.id, prompt_id=view.prompt.id, raw_choice="B"
    )
    assert paused.record.workflow.status is WorkflowStatus.PAUSED
    assert paused.record.pending_model_attempt is not None
    resumed = await restarted.resume(view.record.id)
    assert resumed.prompt == view.prompt
    assert runner.calls == []


class SuccessfulLead:
    def __init__(self):
        self.calls = []

    async def run(self, role, record):
        from forge.application.orchestrator import (
            SpecialistContribution,
            checkpoint_decision_prompt,
        )

        self.calls.append(role)
        return SpecialistContribution(
            decision_prompt=checkpoint_decision_prompt(record, WorkflowStage.FOCUS_CHECKPOINT)
        )


@pytest.mark.asyncio
async def test_fresh_bounded_approval_and_explicit_retry_clear_marker_only_on_save(tmp_path: Path):
    store = await interrupted(tmp_path)
    runner = SuccessfulLead()
    restarted = orchestrator(store, runner, tmp_path)
    view = await restarted.run_until_checkpoint("inv_interruption")
    await restarted.record_live_confirmation(
        view.record.id,
        view.record.decisions[0],
        approval_batch=ApprovalBatch(
            id="fresh-bounded-batch",
            receipts_at_start=0,
            max_calls=2,
            max_output_tokens_per_call=1200,
        ),
    )
    retried = await restarted.submit_decision(
        view.record.id, prompt_id=view.prompt.id, raw_choice="A"
    )
    assert runner.calls == [ModelRole.LEAD]
    assert retried.record.workflow.stage is WorkflowStage.FOCUS_CHECKPOINT
    saved = store.load(view.record.id)
    assert saved.pending_model_attempt is None
    assert saved.decisions[-1].prompt.kind is DecisionKind.RECOVERY
    assert "unknown provider result" in saved.decisions[-1].prompt.question


@pytest.mark.asyncio
async def test_explicit_local_continuation_does_not_require_paid_reapproval(tmp_path: Path):
    store = await interrupted(tmp_path)
    runner = SuccessfulLead()
    restarted = orchestrator(store, runner, tmp_path)
    view = await restarted.resume("inv_interruption", execution_mode=ExecutionMode.PREVIEW)
    continued = await restarted.submit_decision(
        view.record.id, prompt_id=view.prompt.id, raw_choice="A"
    )
    assert continued.record.pending_model_attempt is None
    assert continued.record.execution_mode is ExecutionMode.PREVIEW
    assert runner.calls == [ModelRole.LEAD]


@pytest.mark.asyncio
async def test_failed_result_save_preserves_marker_instead_of_repeating_stage(tmp_path: Path):
    store = repository(tmp_path)
    store.save(approved_record())

    class FailResultSave:
        def load(self, key):
            return store.load(key)

        def exists(self, key):
            return store.exists(key)

        def save(self, record):
            if record.workflow.stage is WorkflowStage.FOCUS_CHECKPOINT:
                raise OSError("synthetic result publication failure")
            store.save(record)

    runner = SuccessfulLead()
    with pytest.raises(OSError, match="publication failure"):
        await orchestrator(FailResultSave(), runner, tmp_path).run_until_checkpoint(
            "inv_interruption"
        )
    assert runner.calls == [ModelRole.LEAD]
    assert store.load("inv_interruption").pending_model_attempt is not None
    resumed_runner = SuccessfulLead()
    recovered = await orchestrator(store, resumed_runner, tmp_path).run_until_checkpoint(
        "inv_interruption"
    )
    assert recovered.prompt.kind is DecisionKind.RECOVERY
    assert resumed_runner.calls == []


def test_legacy_record_without_marker_remains_readable():
    payload = approved_record().model_dump(mode="json")
    payload.pop("pending_model_attempt")
    assert InvestigationRecord.model_validate(payload).pending_model_attempt is None
