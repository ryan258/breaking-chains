"""Adapter-level guarantees that a backend-only test cannot establish.

Both defects here lived entirely in the browser boundary: the backend was asked
to do exactly the wrong thing, correctly.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from forge.application.budgets import DepthBudget, live_approval_scope
from forge.application.decisions import ChoiceLetter, submit_decision
from forge.application.runtime import orchestrator_context
from forge.config import load_settings
from forge.domain.investigation import DepthMode, InvestigationWorkflow
from forge.persistence.markdown import MarkdownInvestigationRepository
from forge.persistence.metadata import ExecutionMode, InvestigationRecord


@pytest.fixture
def streamlit_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-never-used")
    for role in (
        "LEAD",
        "RESEARCHER",
        "CONNECTION_FINDER",
        "SYNTHESIZER",
        "SKEPTIC",
        "EXPERIMENT_DESIGNER",
    ):
        monkeypatch.setenv(f"FORGE_MODEL_{role}", "test/model")
    monkeypatch.setenv("FORGE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FORGE_OUTPUT_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("FORGE_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("FORGE_QUICK_MAX_CALLS", "8")
    return tmp_path


def app_test() -> AppTest:
    app_path = Path(__file__).parents[2] / "src/forge/ui/streamlit_app.py"
    return AppTest.from_file(app_path, default_timeout=10)


def records(environment: Path) -> MarkdownInvestigationRepository:
    return MarkdownInvestigationRepository(environment / "outputs" / "investigations")


def _widen_configured_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Simulate configuration being edited while a confirmation is on screen."""

    monkeypatch.setenv("FORGE_QUICK_MAX_CALLS", "80")
    monkeypatch.setenv("FORGE_QUICK_MAX_OUTPUT_TOKENS_PER_CALL", "24000")


def _click_decision(at: AppTest, letter: str) -> AppTest:
    return at.button(key=f"decision_{letter}").click().run()


def _reach_new_start_confirmation(at: AppTest) -> AppTest:
    at.text_area(key="seed").input("Does the saved allowance match the shown one?")
    at.button(key="prepare_start").click().run()
    return _click_decision(at, "A")  # Quick


def _reach_continuation_confirmation(at: AppTest) -> AppTest:
    _reach_new_start_confirmation(at)
    _click_decision(at, "D")  # deterministic preview
    _click_decision(at, "A")  # focus
    _click_decision(at, "D")  # pause at evidence review
    return _click_decision(at, "A")  # continue live with configured models


def _save_live_approved_paused_record(environment: Path) -> None:
    """A previously approved investigation, saved mid-run and closed."""

    started = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)
    scope = live_approval_scope(
        investigation_id="inv_saved_live_case",
        depth=DepthMode.QUICK,
        budget=DepthBudget(max_calls=8, max_output_tokens_per_call=2400),
        source_attached=False,
    )
    workflow = InvestigationWorkflow.start(depth=DepthMode.QUICK, at=started)
    records(environment).save(
        InvestigationRecord(
            id="inv_saved_live_case",
            seed="A saved live case reopened later.",
            workflow=workflow.pause(at=started),
            decisions=(submit_decision(scope.prompt, ChoiceLetter.A),),
            live_execution_approved=True,
            execution_mode=ExecutionMode.LIVE,
            approval_batch=scope.batch,
        )
    )


def _reach_saved_resume_confirmation(at: AppTest) -> AppTest:
    at.button(key="resume_saved").click().run()
    return at


@pytest.mark.parametrize(
    "reach_confirmation",
    [
        pytest.param(_reach_new_start_confirmation, id="new-start"),
        pytest.param(_reach_continuation_confirmation, id="live-continuation"),
        pytest.param(_reach_saved_resume_confirmation, id="saved-case-resume"),
    ],
)
def test_the_approved_allowance_is_the_one_that_was_displayed(
    streamlit_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
    reach_confirmation,
) -> None:
    """Every approval path must persist the ceiling it drew, not a fresher one.

    A click is a rerun, so a handler that rebuilds its scope reads configuration
    again and can save an allowance the user was never shown.
    """

    if reach_confirmation is _reach_saved_resume_confirmation:
        _save_live_approved_paused_record(streamlit_environment)
    at = app_test().run()
    at = reach_confirmation(at) or at

    displayed = [block.value for block in at.markdown if "output tokens per call" in block.value]
    assert displayed, "the confirmation must state its limits"
    assert "at most 8 model calls" in displayed[-1]
    assert "2,400 output tokens" in displayed[-1]

    _widen_configured_limits(monkeypatch)
    at = _click_decision(at, "A")
    if any(
        "Approve live execution" in button.label
        for button in at.button
        if button.key.startswith("decision_")
    ):
        # The accumulated frame can still hold the panel that was just answered.
        at = _click_decision(at, "A")

    record = records(streamlit_environment).list_records()[0]
    assert record.approval_batch is not None, "an approved live batch must be persisted"
    assert record.approval_batch.max_calls == 8, "the persisted ceiling must be the shown one"
    assert record.approval_batch.max_output_tokens_per_call == 2400


def test_a_button_drawn_against_an_older_revision_cannot_answer_a_newer_one(
    streamlit_environment: Path,
) -> None:
    """A second client advancing the record must invalidate this browser's click."""

    at = app_test().run()
    at.text_area(key="seed").input("Can an old tab answer a new question?")
    at.button(key="prepare_start").click().run()
    at.button(key="decision_B").click().run()  # Standard
    at.button(key="decision_D").click().run()  # deterministic preview
    at.button(key="decision_A").click().run()  # focus

    repository = records(streamlit_environment)
    investigation_id = repository.list_records()[0].id
    displayed = repository.load(investigation_id).pending_decision
    assert displayed.id.endswith("-r0")

    async def advance_elsewhere() -> None:
        async with orchestrator_context(load_settings(), live=False) as orchestrator:
            await orchestrator.submit_decision(
                investigation_id, prompt_id=displayed.id, raw_choice="A"
            )

    asyncio.run(advance_elsewhere())
    assert repository.load(investigation_id).pending_decision.id.endswith("-r1")

    before = repository.load(investigation_id).workflow.stage
    at.button(key="decision_A").click().run()
    after = repository.load(investigation_id)

    assert after.workflow.stage is before, "a stale click must not advance the record"
    assert after.pending_decision.id.endswith("-r1")
    assert any("older or different question" in notice.value for notice in at.info)
