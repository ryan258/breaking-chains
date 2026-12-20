"""Deterministic, checkpoint-driven investigation orchestration."""

from __future__ import annotations

import asyncio
import fcntl
import os
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from pydantic import TypeAdapter, ValidationError

from forge.application.budgets import BudgetExceeded
from forge.domain.decisions import (
    ChoiceLetter,
    DecisionAttempt,
    DecisionKind,
    DecisionOption,
    DecisionPrompt,
    experiment_result_prompt,
    submit_decision,
)
from forge.domain.epistemics import (
    Confidence,
    ConfidenceLevel,
    EpistemicItem,
    EpistemicLink,
    Evidence,
    EvidenceVerification,
    ExperimentResultDetails,
    ExploratoryItem,
    ExploratoryType,
    LinkKind,
    PrimarySourceDetails,
    Provenance,
    dependency_edges,
)
from forge.domain.identifiers import InvestigationId
from forge.domain.investigation import (
    DEPTH_POLICIES,
    DepthMode,
    InvestigationWorkflow,
    WorkflowStage,
    WorkflowStatus,
)
from forge.domain.model_calls import ModelReceipt, ModelRole
from forge.gateways.model import FailureKind
from forge.persistence.metadata import (
    ActionProposal,
    ActionStatus,
    ApprovalBatch,
    ChallengeDisposition,
    ExecutionMode,
    InvestigationRecord,
    LocalSourceReference,
    PendingModelAttempt,
    PriorReference,
    RevisionCycle,
    SkepticalChallenge,
)

_INVESTIGATION_ID_ADAPTER = TypeAdapter(InvestigationId)


@dataclass(frozen=True)
class SpecialistContribution:
    epistemic_items: tuple[EpistemicItem, ...] = ()
    skeptical_challenges: tuple[SkepticalChallenge, ...] = ()
    selected_action: ActionProposal | None = None
    unresolved_questions: tuple[str, ...] = ()
    decision_prompt: DecisionPrompt | None = None
    model_receipts: tuple[ModelReceipt, ...] = ()


class SpecialistRunner(Protocol):
    async def run(
        self,
        role: ModelRole,
        record: InvestigationRecord,
    ) -> SpecialistContribution: ...


class SpecialistExecutionError(RuntimeError):
    """A sanitized specialist failure that must be persisted before recovery."""

    def __init__(
        self,
        message: str,
        *,
        failure_kind: FailureKind,
        receipt: ModelReceipt,
        prior_receipts: tuple[ModelReceipt, ...] = (),
    ) -> None:
        super().__init__(message)
        self.failure_kind = failure_kind
        self.receipt = receipt
        # Receipts of earlier attempts in the same stage that are not yet
        # persisted; they must survive so paid usage stays auditable.
        self.prior_receipts = prior_receipts


class InvestigationStore(Protocol):
    def save(self, record: InvestigationRecord) -> None: ...

    def load(self, investigation_id: str) -> InvestigationRecord: ...

    def exists(self, investigation_id: str) -> bool: ...


@dataclass(frozen=True)
class OrchestrationView:
    record: InvestigationRecord
    prompt: DecisionPrompt | None
    error: str | None = None


_ROLE_STAGES = {
    WorkflowStage.FOCUS_CHECKPOINT: (ModelRole.RESEARCHER, WorkflowStage.PREMISES_EXTRACTED),
    WorkflowStage.EVIDENCE_CHECKPOINT: (
        ModelRole.CONNECTION_FINDER,
        WorkflowStage.CONNECTIONS_GENERATED,
    ),
    WorkflowStage.CONNECTIONS_GENERATED: (
        ModelRole.SYNTHESIZER,
        WorkflowStage.HYPOTHESES_SYNTHESIZED,
    ),
    WorkflowStage.HYPOTHESES_SYNTHESIZED: (ModelRole.SKEPTIC, WorkflowStage.STRESS_TESTED),
    WorkflowStage.STRESS_TESTED: (
        ModelRole.EXPERIMENT_DESIGNER,
        WorkflowStage.ACTIONS_DESIGNED,
    ),
}

# Dispositions that send a hypothesis back for rework rather than accepting it.
_REWORK_DISPOSITIONS = frozenset({ChallengeDisposition.REVISE, ChallengeDisposition.REJECT})


class InvestigationOrchestrator:
    def __init__(
        self,
        *,
        store: InvestigationStore,
        specialists: SpecialistRunner,
        clock: Callable[[], datetime],
        lock_root: Path,
    ) -> None:
        self._store = store
        self._specialists = specialists
        self._clock = clock
        self._lock_root = lock_root

    async def start(
        self,
        *,
        investigation_id: str,
        seed: str,
        depth: DepthMode,
        at: datetime,
        source_reference: LocalSourceReference | None = None,
        prior_investigation_ids: tuple[str, ...] = (),
        preflight_decisions: tuple[DecisionAttempt, ...] = (),
        live_confirmation: DecisionAttempt | None = None,
        approval_batch: ApprovalBatch | None = None,
    ) -> OrchestrationView:
        if (
            live_confirmation is not None
            and live_confirmation.prompt.id != f"{investigation_id}-live-confirmation-v1"
        ):
            raise ValueError("live confirmation does not belong to this investigation")
        async with self._investigation_lock(investigation_id):
            if not self._store.exists(investigation_id):
                prior_references = self._prior_references(prior_investigation_ids, depth)
                live_approved = bool(
                    live_confirmation is not None
                    and live_confirmation.selection is not None
                    and live_confirmation.prompt.kind is DecisionKind.LIVE_CONFIRMATION
                    and live_confirmation.selection.letter is ChoiceLetter.A
                )
                record = InvestigationRecord(
                    id=investigation_id,
                    seed=seed,
                    workflow=InvestigationWorkflow.start(depth=depth, at=at),
                    decisions=(
                        *preflight_decisions,
                        *((live_confirmation,) if live_confirmation else ()),
                    ),
                    source_references=(source_reference,) if source_reference else (),
                    prior_investigation_ids=prior_investigation_ids,
                    prior_references=prior_references,
                    unresolved_questions=_synthetic_prior_warning(prior_references, live_approved),
                    live_execution_approved=live_approved,
                    execution_mode=(ExecutionMode.LIVE if live_approved else ExecutionMode.PREVIEW),
                    approval_batch=approval_batch if live_approved else None,
                )
                self._store.save(record)
            return await self._run_until_checkpoint_locked(investigation_id)

    async def run_until_checkpoint(self, investigation_id: str) -> OrchestrationView:
        async with self._investigation_lock(investigation_id):
            return await self._run_until_checkpoint_locked(investigation_id)

    async def record_live_confirmation(
        self,
        investigation_id: str,
        confirmation: DecisionAttempt,
        approval_batch: ApprovalBatch | None = None,
    ) -> InvestigationRecord:
        """Persist a fresh A approval and the batch allowance it grants."""

        if (
            confirmation.error is not None
            or confirmation.selection is None
            or confirmation.prompt.kind is not DecisionKind.LIVE_CONFIRMATION
            or confirmation.prompt.id != f"{investigation_id}-live-confirmation-v1"
            or confirmation.selection.letter is not ChoiceLetter.A
        ):
            raise ValueError("resuming live execution requires an A confirmation")
        async with self._investigation_lock(investigation_id):
            record = self._store.load(investigation_id)
            updates: dict[str, object] = {
                "decisions": (*record.decisions, confirmation),
                "live_execution_approved": True,
                "execution_mode": ExecutionMode.LIVE,
            }
            if approval_batch is not None:
                # An approved batch starts counting from the receipts already on
                # record, so pausing early never banks unused calls for later.
                updates["approval_batch"] = approval_batch.model_copy(
                    update={"receipts_at_start": len(record.model_receipts)}
                )
            updated = record.model_copy(update=updates)
            self._store.save(updated)
            return updated

    async def _run_until_checkpoint_locked(self, investigation_id: str) -> OrchestrationView:
        record = self._store.load(investigation_id)
        while record.workflow.status is WorkflowStatus.ACTIVE:
            if record.workflow.stage is WorkflowStage.COMPLETED:
                return OrchestrationView(record=record, prompt=None)
            if record.pending_model_attempt is not None and record.pending_decision is None:
                record = record.model_copy(
                    update={"pending_decision": _interrupted_model_prompt(record)}
                )
                self._store.save(record)
            if record.pending_decision is not None:
                return OrchestrationView(record=record, prompt=record.pending_decision)
            try:
                record = await self._advance_one_stage(record)
            except SpecialistExecutionError as error:
                recovery = record.model_copy(
                    update={
                        "model_receipts": (
                            *record.model_receipts,
                            *error.prior_receipts,
                            error.receipt,
                        ),
                        "pending_decision": _recovery_prompt(
                            record.id,
                            record.workflow.stage,
                            failure_kind=error.failure_kind,
                        ),
                    }
                )
                self._store.save(recovery)
                return OrchestrationView(
                    record=recovery,
                    prompt=recovery.pending_decision,
                    error=str(error),
                )
            except BudgetExceeded as error:
                stopped = record.model_copy(
                    update={
                        "pending_decision": _budget_exhausted_prompt(
                            record.id, record.workflow.stage
                        )
                    }
                )
                self._store.save(stopped)
                return OrchestrationView(
                    record=stopped,
                    prompt=stopped.pending_decision,
                    error=str(error),
                )
        return OrchestrationView(record=record, prompt=record.pending_decision)

    async def submit_decision(
        self,
        investigation_id: str,
        *,
        prompt_id: str,
        raw_choice: str,
        custom_answer: str | None = None,
    ) -> OrchestrationView:
        async with self._investigation_lock(investigation_id):
            return await self._submit_decision_locked(
                investigation_id,
                prompt_id=prompt_id,
                raw_choice=raw_choice,
                custom_answer=custom_answer,
            )

    async def _submit_decision_locked(
        self,
        investigation_id: str,
        *,
        prompt_id: str,
        raw_choice: str,
        custom_answer: str | None,
    ) -> OrchestrationView:
        record = self._store.load(investigation_id)
        prompt = record.pending_decision
        expected_kind = (
            prompt.kind
            if prompt is not None
            and prompt.kind in {DecisionKind.RECOVERY, DecisionKind.BUDGET_EXHAUSTED}
            else self._expected_decision_kind(record.workflow.stage)
        )
        if record.workflow.status is WorkflowStatus.PAUSED:
            return OrchestrationView(
                record=record,
                prompt=prompt,
                error="Resume this investigation before choosing.",
            )
        if prompt is None or prompt.id != prompt_id or prompt.kind is not expected_kind:
            return OrchestrationView(
                record=record,
                prompt=prompt,
                error="That choice belongs to an older or different question.",
            )
        attempt = submit_decision(prompt, raw_choice, custom_answer=custom_answer)
        if attempt.error is not None:
            return OrchestrationView(record=record, prompt=prompt, error=attempt.error)
        assert attempt.selection is not None

        if prompt.kind is DecisionKind.BUDGET_EXHAUSTED:
            stopped_updates: dict[str, object] = {
                "decisions": (*record.decisions, attempt),
                "pending_decision": None,
                "workflow": record.workflow.pause(at=self._at(record)),
            }
            if attempt.custom_answer:
                stopped_updates["unresolved_questions"] = (
                    *record.unresolved_questions,
                    attempt.custom_answer,
                )
            record = record.model_copy(update=stopped_updates)
            self._store.save(record)
            return OrchestrationView(record=record, prompt=None)

        if prompt.kind is DecisionKind.RECOVERY:
            interrupted = record.pending_model_attempt
            if (
                attempt.selection.letter is ChoiceLetter.A
                and interrupted is not None
                and record.execution_mode is not ExecutionMode.PREVIEW
                and (
                    record.approval_batch is None
                    or record.approval_batch.id == interrupted.approval_batch_id
                )
            ):
                # Unknown prior spend cannot be charged to the old allowance as
                # if it never happened. A fresh, bounded approval is required.
                return OrchestrationView(
                    record=record,
                    prompt=prompt,
                    error=(
                        "The interrupted attempt has unknown spend. Pause, then resume live "
                        "with a fresh bounded approval before choosing A; or continue locally."
                    ),
                )
            recovery_updates: dict[str, object] = {
                "decisions": (*record.decisions, attempt),
                "pending_decision": None,
            }
            if attempt.selection.letter is ChoiceLetter.A:
                recovery_updates["pending_model_attempt"] = None
            else:
                recovery_updates["workflow"] = record.workflow.pause(at=self._at(record))
                recovery_updates["pending_decision"] = prompt
                if attempt.custom_answer:
                    recovery_updates["unresolved_questions"] = (
                        *record.unresolved_questions,
                        attempt.custom_answer,
                    )
            record = record.model_copy(update=recovery_updates)
            self._store.save(record)
            if attempt.selection.letter is not ChoiceLetter.A:
                return OrchestrationView(record=record, prompt=None)
            return await self._run_until_checkpoint_locked(investigation_id)

        updates: dict[str, object] = {
            "decisions": (*record.decisions, attempt),
            "pending_decision": None,
        }
        stage = record.workflow.stage
        letter = attempt.selection.letter
        action_deferred = stage is WorkflowStage.ACTION_CHECKPOINT and letter in {
            ChoiceLetter.B,
            ChoiceLetter.D,
        }
        source_paused = stage is WorkflowStage.SOURCE_CONSENT and letter is ChoiceLetter.D
        should_pause = (
            (stage is WorkflowStage.EVIDENCE_CHECKPOINT and letter is ChoiceLetter.D)
            or action_deferred
            or source_paused
        )
        if should_pause:
            # Pausing is not answering: every unfinished checkpoint keeps its
            # question so resume re-asks it instead of advancing past it.
            updates["workflow"] = record.workflow.pause(at=self._at(record))
            updates["pending_decision"] = prompt

        if stage is WorkflowStage.SOURCE_CONSENT:
            updates["source_transmission_approved"] = letter is ChoiceLetter.A
            if letter in {ChoiceLetter.B, ChoiceLetter.C}:
                updates["unresolved_questions"] = (
                    *record.unresolved_questions,
                    "Local source transmission declined; add premises or evidence manually.",
                )
                if letter is ChoiceLetter.C:
                    updates["epistemic_items"] = (
                        *record.epistemic_items,
                        *_manual_source_evidence(record),
                    )
            elif letter is ChoiceLetter.E:
                updates["unresolved_questions"] = (
                    *record.unresolved_questions,
                    attempt.custom_answer,
                )
        elif stage is WorkflowStage.FOCUS_CHECKPOINT:
            updates["selected_focus"] = attempt.custom_answer or attempt.selection.label
        elif stage is WorkflowStage.EVIDENCE_CHECKPOINT:
            caveat = attempt.custom_answer or _EVIDENCE_CAVEATS.get(letter)
            if caveat:
                updates["unresolved_questions"] = (*record.unresolved_questions, caveat)
        elif stage is WorkflowStage.ACTION_CHECKPOINT:
            updates["action_status"] = {
                ChoiceLetter.A: ActionStatus.ACCEPTED,
                ChoiceLetter.B: ActionStatus.DEFERRED,
                ChoiceLetter.C: ActionStatus.REJECTED,
                ChoiceLetter.D: ActionStatus.PROPOSED,
                ChoiceLetter.E: ActionStatus.ACCEPTED,
            }[letter]
            if letter is ChoiceLetter.C:
                updates["selected_action"] = None
            elif letter is ChoiceLetter.E and record.selected_action is not None:
                updates["selected_action"] = record.selected_action.model_copy(
                    update={"statement": attempt.custom_answer, "authored_by": "user"}
                )
                # Only the statement was rewritten. Saying so is cheaper and more
                # honest than silently presenting the old procedure as matching.
                updates["unresolved_questions"] = (
                    *record.unresolved_questions,
                    "The action statement was rewritten by hand. Its procedure, expected and "
                    "disconfirming signals, cost, risk, and stopping condition still come from "
                    "the earlier proposal and were not revalidated against the new statement.",
                )
        record = record.model_copy(update=updates)
        self._store.save(record)
        if should_pause:
            return OrchestrationView(record=record, prompt=None)
        return await self._run_until_checkpoint_locked(investigation_id)

    async def pause(self, investigation_id: str) -> OrchestrationView:
        async with self._investigation_lock(investigation_id):
            record = self._store.load(investigation_id)
            if record.workflow.status is WorkflowStatus.ACTIVE:
                record = record.model_copy(
                    update={"workflow": record.workflow.pause(at=self._at(record))}
                )
                self._store.save(record)
            return OrchestrationView(record=record, prompt=record.pending_decision)

    async def resume(
        self,
        investigation_id: str,
        *,
        execution_mode: ExecutionMode | None = None,
    ) -> OrchestrationView:
        async with self._investigation_lock(investigation_id):
            record = self._store.load(investigation_id)
            if execution_mode is not None and record.execution_mode is not execution_mode:
                record = record.model_copy(update={"execution_mode": execution_mode})
                self._store.save(record)
            if record.workflow.status is WorkflowStatus.PAUSED:
                record = record.model_copy(
                    update={"workflow": record.workflow.resume(at=self._at(record))}
                )
                self._store.save(record)
            return await self._run_until_checkpoint_locked(investigation_id)

    async def record_experiment_result(
        self,
        investigation_id: str,
        *,
        raw_choice: str,
        observation: str | None = None,
        procedure: str | None = None,
        reproducibility_notes: str | None = None,
        custom_answer: str | None = None,
        target_hypothesis_ids: tuple[str, ...] = (),
    ) -> OrchestrationView:
        """Record a user-attested empirical result and update tested hypothesis confidence."""

        async with self._investigation_lock(investigation_id):
            record = self._store.load(investigation_id)
            prompt = experiment_result_prompt(
                investigation_id=record.id,
                revision=decision_revision(record, DecisionKind.EXPERIMENT_RESULT),
            )
            attempt = submit_decision(prompt, raw_choice, custom_answer=custom_answer)
            if attempt.error is not None:
                return OrchestrationView(record=record, prompt=prompt, error=attempt.error)
            assert attempt.selection is not None
            letter = attempt.selection.letter
            if letter is ChoiceLetter.D:
                return OrchestrationView(record=record, prompt=None)

            active_hypotheses_by_id = {item.id: item for item in record.active_hypotheses}
            all_hypotheses_by_id = {
                item.id: item
                for item in record.epistemic_items
                if isinstance(item, ExploratoryItem)
                and item.exploratory_type is ExploratoryType.HYPOTHESIS
            }
            if target_hypothesis_ids:
                if not set(target_hypothesis_ids).issubset(all_hypotheses_by_id):
                    return OrchestrationView(
                        record=record,
                        prompt=prompt,
                        error="Target hypothesis identifiers must name hypotheses in this record.",
                    )
                tested_ids = tuple(dict.fromkeys(target_hypothesis_ids))
            elif record.selected_action is not None and record.selected_action.hypothesis_ids:
                tested_ids = record.selected_action.hypothesis_ids
            else:
                tested_ids = tuple(active_hypotheses_by_id)

            if not tested_ids:
                return OrchestrationView(
                    record=record,
                    prompt=prompt,
                    error=(
                        "This investigation has no hypotheses to evaluate with an "
                        "experiment result."
                    ),
                )

            action = record.selected_action
            if letter is ChoiceLetter.A:
                link_kind = LinkKind.SUPPORTS
                new_level = ConfidenceLevel.HIGH
                outcome_label = "supported"
                default_statement = (
                    action.expected_observation
                    if action is not None
                    else "The empirical test confirmed the expected signal."
                )
            elif letter is ChoiceLetter.B:
                link_kind = LinkKind.CONTRADICTS
                new_level = ConfidenceLevel.LOW
                outcome_label = "contradicted"
                default_statement = (
                    action.disconfirming_observation
                    if action is not None
                    else "The empirical test produced a disconfirming signal."
                )
            elif letter is ChoiceLetter.C:
                link_kind = LinkKind.QUALIFIES
                new_level = ConfidenceLevel.MEDIUM
                outcome_label = "qualified (inconclusive)"
                default_statement = "The empirical test was inconclusive or showed mixed results."
            else:
                link_kind, new_level, outcome_label, cleaned_custom = (
                    _resolve_custom_experiment_outcome(attempt.custom_answer or "")
                )
                default_statement = cleaned_custom

            statement = (observation or "").strip() or default_statement
            resolved_procedure = (
                (procedure or "").strip()
                or (action.procedure if action is not None and action.procedure else None)
                or (action.statement if action is not None else "User-executed empirical test")
            )
            resolved_reproducibility = (
                (reproducibility_notes or "").strip()
                or (
                    action.reproducibility_needs
                    if action is not None and action.reproducibility_needs
                    else None
                )
                or "Recorded directly by the user via Forge result ingestion."
            )
            existing_ids = {item.id for item in record.epistemic_items}
            result_number = (
                sum(
                    1
                    for item in record.epistemic_items
                    if isinstance(item, Evidence)
                    and item.details.evidence_type == "experiment_result"
                )
                + 1
            )
            evidence_id = f"epi_experiment_result_{result_number}"
            while evidence_id in existing_ids:
                result_number += 1
                evidence_id = f"epi_experiment_result_{result_number}"

            evidence_item = Evidence(
                id=evidence_id,
                statement=statement,
                uncertainty=Confidence(
                    level=ConfidenceLevel.HIGH,
                    rationale="Directly attested by the user from a real-world test outcome.",
                ),
                provenance=Provenance(
                    origin="User-recorded experiment result",
                    locator=action.statement if action is not None else None,
                ),
                details=ExperimentResultDetails(
                    procedure=resolved_procedure,
                    reproducibility_notes=resolved_reproducibility,
                ),
                verification=EvidenceVerification.USER_ATTESTED,
                links=tuple(
                    EpistemicLink(kind=link_kind, target_id=hypothesis_id)
                    for hypothesis_id in tested_ids
                ),
                notes=(
                    attempt.custom_answer
                    if letter is ChoiceLetter.E and (observation or "").strip()
                    else None
                ),
            )

            tested_set = set(tested_ids)
            updated_items: list[EpistemicItem] = []
            for item in record.epistemic_items:
                if item.id in tested_set and isinstance(item, ExploratoryItem):
                    updated_items.append(
                        item.model_copy(
                            update={
                                "uncertainty": Confidence(
                                    level=new_level,
                                    rationale=(
                                        f"Empirical result {evidence_id} ({outcome_label}): "
                                        f"{statement} [prior ({item.uncertainty.level.value}): "
                                        f"{item.uncertainty.rationale}]"
                                    ),
                                )
                            }
                        )
                    )
                else:
                    updated_items.append(item)
            updated_items.append(evidence_item)

            updated_record = record.model_copy(
                update={
                    "epistemic_items": tuple(updated_items),
                    "decisions": (*record.decisions, attempt),
                }
            )
            self._store.save(updated_record)
            return OrchestrationView(record=updated_record, prompt=None)

    async def _advance_one_stage(self, record: InvestigationRecord) -> InvestigationRecord:
        stage = record.workflow.stage
        if stage is WorkflowStage.SEEDED:
            if record.source_references:
                return self._persist_checkpoint(record, WorkflowStage.SOURCE_CONSENT)
            return await self._persist_focus_checkpoint(record)
        if stage is WorkflowStage.SOURCE_CONSENT:
            return await self._persist_focus_checkpoint(record)
        if stage is WorkflowStage.PREMISES_EXTRACTED:
            return self._persist_checkpoint(record, WorkflowStage.EVIDENCE_CHECKPOINT)
        if stage is WorkflowStage.ACTIONS_DESIGNED:
            return self._persist_checkpoint(record, WorkflowStage.ACTION_CHECKPOINT)
        if stage is WorkflowStage.ACTION_CHECKPOINT:
            return self._persist_transition(record, WorkflowStage.COMPLETED)

        role_stage = _ROLE_STAGES.get(stage)
        if role_stage is None:
            raise RuntimeError(f"orchestrator cannot advance stage {stage}")
        role, next_stage = role_stage
        if role is ModelRole.EXPERIMENT_DESIGNER and not record.active_hypotheses:
            # Nothing survived review. Designing a test anyway would bind an
            # action to a hypothesis the reviewer rejected.
            return self._persist_transition(
                record.model_copy(
                    update={
                        "selected_action": None,
                        "unresolved_questions": (
                            *record.unresolved_questions,
                            "No hypothesis survived skeptical review, so no test was designed. "
                            "The retired hypotheses and their challenges are recorded above.",
                        ),
                    }
                ),
                next_stage,
            )
        contribution = await self._run_specialist(role, record)
        record = self._apply_contribution(record, role, contribution)
        if role is ModelRole.SKEPTIC:
            reworked = self._revision_is_affordable(record)
            record, retired_now = self._retire_challenged_hypotheses(
                record, contribution, reworked=reworked
            )
            if retired_now and reworked:
                return self._persist_checkpoint(
                    record.model_copy(
                        update={"skeptical_revision_cycles": record.skeptical_revision_cycles + 1}
                    ),
                    WorkflowStage.EVIDENCE_CHECKPOINT,
                )
        return self._persist_transition(record, next_stage)

    @staticmethod
    def _retire_challenged_hypotheses(
        record: InvestigationRecord,
        contribution: SpecialistContribution,
        *,
        reworked: bool,
    ) -> tuple[InvestigationRecord, bool]:
        """Apply the reviewer's verdict, whether or not a rework is affordable.

        Revise and reject both mean the hypothesis as written does not stand.
        Withholding retirement when the revision allowance is spent would leave a
        rejected hypothesis looking like a survivor and let an action bind to it.
        """

        active_ids = {item.id for item in record.active_epistemic_items}
        retired = {
            challenge.target_id
            for challenge in contribution.skeptical_challenges
            if challenge.disposition in _REWORK_DISPOSITIONS and challenge.target_id in active_ids
        }
        if not retired:
            return record, False
        superseded = {*record.superseded_item_ids, *retired}
        # Anything built on a retired hypothesis is retired with it.
        changed = True
        while changed:
            changed = False
            for item in record.epistemic_items:
                if item.id not in superseded and superseded.intersection(dependency_edges(item)):
                    superseded.add(item.id)
                    changed = True
        # Record where this retirement happened in the item sequence, so a
        # hypothesis that merely survived the same review is never later
        # mistaken for one synthesized to replace a retired peer.
        cycle = RevisionCycle(
            retired_item_ids=tuple(
                item.id for item in record.epistemic_items if item.id in retired
            ),
            items_before=len(record.epistemic_items),
            reworked=reworked,
        )
        retired_record = record.model_copy(
            update={
                "superseded_item_ids": tuple(
                    item.id for item in record.epistemic_items if item.id in superseded
                ),
                "revision_cycles": (*record.revision_cycles, cycle),
            }
        )
        return retired_record, True

    @staticmethod
    def _revision_is_affordable(record: InvestigationRecord) -> bool:
        """Whether this depth still allows sending a retired hypothesis back."""

        allowance = DEPTH_POLICIES[record.workflow.depth].max_skeptical_revisions
        return record.skeptical_revision_cycles < allowance

    async def _run_specialist(
        self, role: ModelRole, record: InvestigationRecord
    ) -> SpecialistContribution:
        if record.live_execution_approved and record.execution_mode is not ExecutionMode.PREVIEW:
            # Save before crossing the provider boundary. If cancellation, a hard
            # stop, or the result save fails, restart must ask rather than repeat
            # a potentially paid stage. Normal success/failure saves the caller's
            # original record plus its receipts, clearing this marker atomically.
            self._store.save(
                record.model_copy(
                    update={
                        "pending_model_attempt": PendingModelAttempt(
                            stage=record.workflow.stage,
                            role=role,
                            approval_batch_id=(
                                record.approval_batch.id if record.approval_batch else None
                            ),
                        )
                    }
                )
            )
        return await self._specialists.run(role, record)

    async def _persist_focus_checkpoint(
        self,
        record: InvestigationRecord,
    ) -> InvestigationRecord:
        if not record.live_execution_approved:
            return self._persist_checkpoint(record, WorkflowStage.FOCUS_CHECKPOINT)
        contribution = await self._run_specialist(ModelRole.LEAD, record)
        if contribution.decision_prompt is None:
            raise RuntimeError("live Lead did not return a focus decision")
        record = self._apply_contribution(record, ModelRole.LEAD, contribution)
        advanced = record.workflow.advance(WorkflowStage.FOCUS_CHECKPOINT, at=self._at(record))
        checkpoint = record.model_copy(
            update={
                "workflow": advanced,
                "pending_decision": contribution.decision_prompt,
            }
        )
        self._store.save(checkpoint)
        return checkpoint

    def _persist_checkpoint(
        self,
        record: InvestigationRecord,
        stage: WorkflowStage,
    ) -> InvestigationRecord:
        advanced = record.workflow.advance(stage, at=self._at(record))
        checkpoint = record.model_copy(
            update={
                "workflow": advanced,
                "pending_decision": checkpoint_decision_prompt(record, stage),
            }
        )
        self._store.save(checkpoint)
        return checkpoint

    def _persist_transition(
        self,
        record: InvestigationRecord,
        stage: WorkflowStage,
    ) -> InvestigationRecord:
        advanced = record.model_copy(
            update={"workflow": record.workflow.advance(stage, at=self._at(record))}
        )
        self._store.save(advanced)
        return advanced

    @staticmethod
    def _apply_contribution(
        record: InvestigationRecord,
        role: ModelRole,
        contribution: SpecialistContribution,
    ) -> InvestigationRecord:
        updates: dict[str, object] = {
            "epistemic_items": (*record.epistemic_items, *contribution.epistemic_items),
            "unresolved_questions": (
                *record.unresolved_questions,
                *contribution.unresolved_questions,
            ),
            "model_receipts": (*record.model_receipts, *contribution.model_receipts),
        }
        if role is ModelRole.SKEPTIC:
            updates["skeptical_challenges"] = (
                *record.skeptical_challenges,
                *contribution.skeptical_challenges,
            )
        if role is ModelRole.EXPERIMENT_DESIGNER:
            action = contribution.selected_action
            if action is not None:
                action = action.model_copy(
                    update={"hypothesis_ids": tuple(item.id for item in record.active_hypotheses)}
                )
            updates["selected_action"] = action
            updates["action_status"] = ActionStatus.PROPOSED
        return record.model_copy(update=updates)

    @staticmethod
    def _expected_decision_kind(stage: WorkflowStage) -> DecisionKind | None:
        return {
            WorkflowStage.SOURCE_CONSENT: DecisionKind.SOURCE_CONSENT,
            WorkflowStage.FOCUS_CHECKPOINT: DecisionKind.FOCUS_CHECKPOINT,
            WorkflowStage.EVIDENCE_CHECKPOINT: DecisionKind.EVIDENCE_CHECKPOINT,
            WorkflowStage.ACTION_CHECKPOINT: DecisionKind.ACTION_CHECKPOINT,
        }.get(stage)

    def _prior_references(
        self,
        prior_investigation_ids: tuple[str, ...],
        depth: DepthMode,
    ) -> tuple[PriorReference, ...]:
        """Carry the selected prior records' conclusions, not just their seeds.

        Only records the user explicitly chose are read, and only their focus,
        surviving hypotheses, and accepted action travel forward, each keeping a
        stable reference back to the record it came from.
        """

        if not DEPTH_POLICIES[depth].retrieve_prior_conclusions:
            return ()
        references: list[PriorReference] = []
        for prior_id in prior_investigation_ids:
            try:
                prior = self._store.load(prior_id)
            except Exception:
                # A prior record that cannot be read is simply not carried over;
                # the new investigation must not fail because of an old one.
                continue
            reviewed = {
                challenge.target_id: challenge.disposition.value
                for challenge in prior.skeptical_challenges
            }
            if prior.selected_focus:
                references.append(
                    PriorReference(
                        investigation_id=prior.id,
                        kind="focus",
                        statement=prior.selected_focus,
                        execution_mode=prior.execution_mode,
                    )
                )
            references.extend(
                PriorReference(
                    investigation_id=prior.id,
                    item_id=item.id,
                    kind="hypothesis",
                    statement=item.statement,
                    execution_mode=prior.execution_mode,
                    confidence=item.uncertainty.level.value,
                    status=reviewed.get(item.id, "not reviewed"),
                )
                for item in prior.active_hypotheses
            )
            # Only an action the user actually accepted is a conclusion. A
            # proposed or deferred one is still an open question over there.
            if prior.selected_action is not None and prior.action_status is ActionStatus.ACCEPTED:
                references.append(
                    PriorReference(
                        investigation_id=prior.id,
                        kind="action",
                        statement=prior.selected_action.statement,
                        execution_mode=prior.execution_mode,
                        status=prior.action_status.value,
                    )
                )
            references.extend(
                PriorReference(
                    investigation_id=prior.id,
                    item_id=item.id,
                    kind="experiment_result",
                    statement=item.statement,
                    execution_mode=prior.execution_mode,
                    confidence=item.uncertainty.level.value,
                    status=item.verification.value,
                )
                for item in prior.active_epistemic_items
                if isinstance(item, Evidence) and item.details.evidence_type == "experiment_result"
            )
        return tuple(references)

    def _at(self, record: InvestigationRecord) -> datetime:
        """Keep persisted workflow time monotonic across restarts and clock skew."""

        return max(self._clock(), record.workflow.updated_at)

    @asynccontextmanager
    async def _investigation_lock(self, investigation_id: str):
        try:
            safe_id = _INVESTIGATION_ID_ADAPTER.validate_python(investigation_id)
        except ValidationError:
            raise ValueError("invalid investigation identifier") from None
        lock_root_existed = self._lock_root.exists()
        self._lock_root.mkdir(parents=True, exist_ok=True)
        if not lock_root_existed:
            os.chmod(self._lock_root, 0o700)
        lock_path = self._lock_root / f"{safe_id}.lock"
        flags = os.O_RDWR | os.O_CREAT
        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(lock_path, flags, 0o600)
        except OSError as error:
            raise ValueError("unable to open investigation lock safely") from error
        acquired = False
        try:
            os.fchmod(descriptor, 0o600)
            # ponytail: poll a non-blocking lock instead of parking a worker
            # thread, so cancelling here cannot close the descriptor out from
            # under a thread still waiting on it. A notify path would only be
            # worth it under real multi-process contention.
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            acquired = True
            yield
        finally:
            if acquired:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


# Checkpoint copy: (question, options as (label, description), recommended letter or None).
# Descriptions state what actually happens next; a recommendation appears only
# where one choice is the defensible default rather than a real judgment call.
_CHECKPOINT_COPY: dict[
    WorkflowStage,
    tuple[str, tuple[tuple[str, str], ...], ChoiceLetter | None],
] = {
    WorkflowStage.SOURCE_CONSENT: (
        "May this local source be sent to the configured OpenRouter role models?",
        (
            ("Approve transmission", "Send the source text to the role models with the seed."),
            (
                "Continue without source",
                "Investigate without it; nothing from the source leaves this machine.",
            ),
            (
                "Use manual evidence",
                "Keep the source local and record it as evidence to review by hand.",
            ),
            (
                "Pause before deciding",
                "Save everything and stop; this question is asked again on resume.",
            ),
            ("Custom answer", "Record a concern or instruction; the source is not transmitted."),
        ),
        None,
    ),
    WorkflowStage.FOCUS_CHECKPOINT: (
        "Which focus should guide this investigation?",
        (
            ("Trace constraints", "Follow what physically or logically limits the system."),
            ("Challenge assumptions", "Probe the premises that are easiest to take for granted."),
            ("Seek connections", "Look for structure shared with better-understood problems."),
            ("Keep broad", "Defer narrowing until premises and evidence are on the table."),
            ("Custom answer", "State the focus in your own words; it becomes the recorded focus."),
        ),
        None,
    ),
    WorkflowStage.EVIDENCE_CHECKPOINT: (
        "How should we proceed with these premises and evidence?",
        (
            ("Accept", "Treat the premises and evidence above as the working base and continue."),
            (
                "Emphasize uncertainty",
                "Continue, recording that the low-confidence items deserve extra weight.",
            ),
            (
                "Proceed cautiously",
                "Continue, recording that every later claim should be read as provisional.",
            ),
            ("Pause here", "Save the record and stop; resuming continues from this point."),
            (
                "Custom answer",
                "Add a question or caveat to the record; the investigation continues.",
            ),
        ),
        ChoiceLetter.A,
    ),
    WorkflowStage.ACTION_CHECKPOINT: (
        "What should we do with the proposed test or action?",
        (
            ("Accept action", "Adopt this proposal as the investigation's outcome and finish."),
            ("Defer action", "Pause with the action undecided; resume asks this question again."),
            ("Reject action", "Discard the proposal and finish without a selected action."),
            ("Pause here", "Save everything and stop; resume returns to this question."),
            ("Custom answer", "Rewrite the action in your own words and finish with it."),
        ),
        ChoiceLetter.A,
    ),
}


def decision_revision(record: InvestigationRecord, kind: DecisionKind) -> int:
    """Count how many times this question has already been answered."""

    return sum(
        1
        for decision in record.decisions
        if decision.prompt.kind is kind and decision.selection is not None
    )


def checkpoint_decision_prompt(record: InvestigationRecord, stage: WorkflowStage) -> DecisionPrompt:
    kind = InvestigationOrchestrator._expected_decision_kind(stage)
    if kind is None:
        raise ValueError("only checkpoint stages have decision prompts")
    question, copy, recommended = _CHECKPOINT_COPY[stage]
    investigation_id = record.id
    options = tuple(
        DecisionOption(
            letter=letter,
            label=label,
            description=description,
            is_recommended=letter is recommended,
            accepts_custom_input=letter is ChoiceLetter.E,
        )
        for letter, (label, description) in zip(ChoiceLetter, copy, strict=True)
    )
    # A later revision of the same question is a different decision. Binding the
    # revision into the identity keeps a stale tab from answering it.
    return DecisionPrompt(
        id=f"{investigation_id}-{kind.value}-v1-r{decision_revision(record, kind)}",
        kind=kind,
        question=question,
        options=options,
    )


def _synthetic_prior_warning(
    prior_references: tuple[PriorReference, ...],
    live_approved: bool,
) -> tuple[str, ...]:
    """Carry the preview label with the material, not just with its own record."""

    synthetic = {
        reference.investigation_id
        for reference in prior_references
        if reference.execution_mode is not ExecutionMode.LIVE
    }
    if not synthetic or not live_approved:
        return ()
    return (
        "Prior conclusions carried over from "
        + ", ".join(sorted(synthetic))
        + " came from a preview or unverified run: they are synthetic or of unestablished "
        "origin and must not be treated as findings of this investigation.",
    )


_EVIDENCE_CAVEATS: dict[ChoiceLetter, str] = {
    ChoiceLetter.B: (
        "The user asked for extra weight on uncertainty: treat every low-confidence item "
        "above as weak support and say so in later claims."
    ),
    ChoiceLetter.C: (
        "The user asked to proceed cautiously: treat every later claim as provisional and "
        "state what would overturn it."
    ),
}


def _manual_source_evidence(record: InvestigationRecord) -> tuple[Evidence, ...]:
    """Retain inspectable source identities without copying or transmitting content."""

    return tuple(
        Evidence(
            id=f"epi_manual_source_{index}",
            statement=f"Local primary source retained for manual review: {Path(source.path).name}",
            uncertainty=Confidence(
                level=ConfidenceLevel.LOW,
                rationale="The source content has not been interpreted or transmitted.",
            ),
            provenance=Provenance(
                origin="User-supplied local primary source",
                locator=source.path,
            ),
            details=PrimarySourceDetails(
                source_reference=source.path,
                content_hash=source.sha256,
            ),
            verification=EvidenceVerification.USER_ATTESTED,
        )
        for index, source in enumerate(record.source_references, start=1)
    )


def _interrupted_model_prompt(record: InvestigationRecord) -> DecisionPrompt:
    assert record.pending_model_attempt is not None
    return DecisionPrompt(
        id=f"{record.id}-interrupted-{record.workflow.stage.value}-v1",
        kind=DecisionKind.RECOVERY,
        question=(
            f"The previous {record.pending_model_attempt.role.value} attempt was interrupted "
            "before its result and receipt were saved. It may have completed or been billed. "
            "Forge has not retried it and cannot reconcile the unknown provider result."
        ),
        options=(
            DecisionOption(
                letter=ChoiceLetter.A,
                label="Retry with possible duplicate cost",
                description=(
                    "Requires a fresh bounded live approval after the interrupted batch, "
                    "or an explicitly selected local preview continuation."
                ),
            ),
            DecisionOption(
                letter=ChoiceLetter.B,
                label="Pause and review",
                description="Preserve saved work and check provider usage before retrying.",
                is_recommended=True,
            ),
            DecisionOption(
                letter=ChoiceLetter.C,
                label="Change model or continue locally",
                description="Pause, then select a different execution mode on resume.",
            ),
            DecisionOption(
                letter=ChoiceLetter.D,
                label="Stop here",
                description=(
                    "Keep the saved record and its unresolved attempt without another call."
                ),
            ),
            DecisionOption(
                letter=ChoiceLetter.E,
                label="Custom answer",
                description="Record a note and pause without making a provider call.",
                accepts_custom_input=True,
            ),
        ),
    )


def _recovery_prompt(
    investigation_id: str,
    stage: WorkflowStage,
    *,
    failure_kind: FailureKind | None = None,
) -> DecisionPrompt:
    invalid_request = failure_kind is FailureKind.INVALID_REQUEST
    question = (
        "The model returned a response, but Forge quarantined it because it did not satisfy "
        "the role contract. Review it below, then choose what should happen next."
        if failure_kind is FailureKind.MALFORMED_OUTPUT
        else (
            "The provider rejected this request as invalid, so retrying unchanged will fail "
            "again. Pause and change the model or configuration before continuing."
            if invalid_request
            else "The live model call failed. What should happen next?"
        )
    )
    return DecisionPrompt(
        id=f"{investigation_id}-recovery-{stage.value}-v1",
        kind=DecisionKind.RECOVERY,
        question=question,
        options=(
            DecisionOption(
                letter=ChoiceLetter.A,
                label="Retry now",
                description=(
                    "Retry only after the application or provider configuration has changed."
                    if invalid_request
                    else "Retry the same unfinished stage within the remaining call budget."
                ),
                is_recommended=not invalid_request,
            ),
            DecisionOption(
                letter=ChoiceLetter.B,
                label="Resume later",
                description="Pause and keep this recovery question for the next session.",
            ),
            DecisionOption(
                letter=ChoiceLetter.C,
                label="Change model or configuration" if invalid_request else "Change model",
                description="Pause so the role model can be changed in local configuration.",
                is_recommended=invalid_request,
            ),
            DecisionOption(
                letter=ChoiceLetter.D,
                label="Stop here",
                description="Pause without discarding completed work or the failed receipt.",
            ),
            DecisionOption(
                letter=ChoiceLetter.E,
                label="Custom answer",
                description="Add only as much detail as desired and pause safely.",
                accepts_custom_input=True,
            ),
        ),
    )


def _budget_exhausted_prompt(investigation_id: str, stage: WorkflowStage) -> DecisionPrompt:
    return DecisionPrompt(
        id=f"{investigation_id}-budget-exhausted-{stage.value}-v1",
        kind=DecisionKind.BUDGET_EXHAUSTED,
        question="The approved model-call budget is exhausted. How should this run stop?",
        options=(
            DecisionOption(
                letter=ChoiceLetter.A,
                label="Stop safely",
                description="Pause without making another provider call.",
                is_recommended=True,
            ),
            DecisionOption(
                letter=ChoiceLetter.B,
                label="Review receipts",
                description="Pause so saved call usage and cost can be inspected.",
            ),
            DecisionOption(
                letter=ChoiceLetter.C,
                label="Review depth",
                description="Pause before starting a separately approved investigation.",
            ),
            DecisionOption(
                letter=ChoiceLetter.D,
                label="Stop here",
                description="Pause and preserve all completed work.",
            ),
            DecisionOption(
                letter=ChoiceLetter.E,
                label="Custom answer",
                description="Add only as much detail as desired and pause safely.",
                accepts_custom_input=True,
            ),
        ),
    )


def _resolve_custom_experiment_outcome(
    custom_answer: str,
) -> tuple[LinkKind, ConfidenceLevel, str, str]:
    """Parse an optional supports/contradicts/qualifies prefix from custom E input."""

    text = custom_answer.strip()
    head, separator, remainder = text.partition(":")
    prefix = head.strip().lower()
    cleaned = remainder.strip() if separator and remainder.strip() else text
    if prefix in {"supports", "support", "confirmed", "confirm", "high"}:
        return LinkKind.SUPPORTS, ConfidenceLevel.HIGH, "supported", cleaned
    if prefix in {"contradicts", "contradict", "disconfirmed", "disconfirm", "low"}:
        return LinkKind.CONTRADICTS, ConfidenceLevel.LOW, "contradicted", cleaned
    return LinkKind.QUALIFIES, ConfidenceLevel.MEDIUM, "qualified (custom)", cleaned


__all__ = [
    "InvestigationOrchestrator",
    "OrchestrationView",
    "SpecialistContribution",
    "SpecialistExecutionError",
    "SpecialistRunner",
]
