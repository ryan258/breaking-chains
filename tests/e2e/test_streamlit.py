from datetime import UTC, datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from forge.application.budgets import DepthBudget, live_run_confirmation_prompt
from forge.application.orchestrator import _recovery_prompt
from forge.domain.decisions import submit_decision
from forge.domain.investigation import DepthMode, InvestigationWorkflow, WorkflowStage
from forge.domain.model_calls import ModelReceipt, ModelRole, ModelUsage
from forge.gateways.model import FailureKind
from forge.persistence.markdown import MarkdownInvestigationRepository
from forge.persistence.metadata import InvestigationRecord
from forge.ui.view_models import markdown_heading_text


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
    return tmp_path


def app_test() -> AppTest:
    app_path = Path(__file__).parents[2] / "src/forge/ui/streamlit_app.py"
    return AppTest.from_file(app_path, default_timeout=5)


def test_streamlit_home_uses_the_case_file_design_language(
    streamlit_environment: Path,
) -> None:
    at = app_test().run()

    assert at.title[0].value == "First-Principles Forge"
    assert "Start a case" in [heading.value for heading in at.header]
    assert at.text_area(key="seed").label == "What are you investigating?"
    assert at.button(key="prepare_start").label == "Open case"
    assert "Case archive" in [heading.value for heading in at.header]
    assert any("careful reasoning" in caption.value.lower() for caption in at.caption)
    assert not at.exception


def test_streamlit_home_surfaces_recent_cases_as_openable_case_cards(
    streamlit_environment: Path,
) -> None:
    older_record = InvestigationRecord(
        id="inv_a_older_case_card",
        seed="An older case should appear second.",
        workflow=InvestigationWorkflow.start(
            depth=DepthMode.QUICK,
            at=datetime(2026, 7, 17, tzinfo=UTC),
        ),
    )
    record = InvestigationRecord(
        id="inv_z_recent_case_card",
        seed="Why do **recurring** patterns cost $5?\nSecond line",
        workflow=InvestigationWorkflow.start(
            depth=DepthMode.QUICK,
            at=datetime(2026, 7, 18, tzinfo=UTC),
        ),
    )
    case_repository = MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    )
    case_repository.save(older_record)
    case_repository.save(record)

    at = app_test().run()

    assert "Your case files" in [heading.value for heading in at.subheader]
    recent_button_key = f"open_case_card_{record.id}"
    assert at.button(key=recent_button_key).label == "View case file"
    expected_titles = {
        markdown_heading_text(record.seed),
        markdown_heading_text(older_record.seed),
    }
    assert any(
        expected_titles & set(markdown.value.removeprefix("### ") for markdown in at.markdown)
    )
    card_titles = [
        markdown.value.removeprefix("### ")
        for markdown in at.markdown
        if markdown.value.removeprefix("### ") in expected_titles
    ]
    assert card_titles == [
        markdown_heading_text(record.seed),
        markdown_heading_text(older_record.seed),
    ]

    at.button(key=recent_button_key).click().run()

    assert at.button(key="decision_A").label == "A — Resume from saved work"
    assert not at.exception


def test_streamlit_home_loads_the_case_archive_once_per_rerun(
    streamlit_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = MarkdownInvestigationRepository.list_records_with_failures

    def counted_list_records(
        case_repository: MarkdownInvestigationRepository,
    ) -> tuple[InvestigationRecord, ...]:
        nonlocal calls
        calls += 1
        return original(case_repository)

    monkeypatch.setattr(
        MarkdownInvestigationRepository,
        "list_records_with_failures",
        counted_list_records,
    )

    at = app_test().run()

    assert calls == 1
    assert not at.exception


def test_streamlit_completes_deterministic_investigation_with_ae_controls(
    streamlit_environment: Path,
) -> None:
    seed = "Why does the **kettle** whistle for $5?\nSecond line"
    at = app_test().run()

    assert not at.exception
    at.text_area(key="seed").input(seed)
    at.button(key="prepare_start").click().run()
    at.button(key="decision_A").click().run()

    assert any("at most 8 model calls" in block.value for block in at.markdown)
    assert [button.label[0] for button in at.button if button.key.startswith("decision_")] == [
        "A",
        "B",
        "C",
        "D",
        "E",
    ]

    at.button(key="decision_D").click().run()
    for _ in range(3):
        at.button(key="decision_A").click().run()

    assert not at.exception
    assert "Completed" in [status.label for status in at.status]
    records = MarkdownInvestigationRepository(
        streamlit_environment / "outputs" / "investigations"
    ).list_records()
    assert len(records) == 1
    assert records[0].workflow.stage.value == "completed"
    assert records[0].decisions[0].prompt.kind.value == "mode"
    assert records[0].decisions[0].selection.letter.value == "A"
    assert records[0].decisions[1].selection.letter.value == "D"
    assert "View saved Markdown record" in [expander.label for expander in at.expander]
    assert f"### {markdown_heading_text(seed)}" in [markdown.value for markdown in at.markdown]
    assert at.code[-1].value.startswith("# Investigation: Why does the **kettle** whistle for $5?")
    # The label says whether a format is a full archive or a shareable report,
    # so nobody hands over local paths without meaning to.
    assert at.selectbox(key="export_format").options == [
        "Markdown (full archive)",
        "HTML report (shareable)",
        "HTML for kids (shareable)",
        "Plain text (full archive)",
    ]
    at.selectbox(key="export_format").select("HTML for kids (shareable)").run()
    assert at.selectbox(key="export_format").value == "HTML for kids (shareable)"
    assert not at.exception


def test_streamlit_configuration_review_keeps_live_confirmation_open(
    streamlit_environment: Path,
) -> None:
    at = app_test().run()
    at.text_area(key="seed").input("Review the models before deciding.")
    at.button(key="prepare_start").click().run()
    at.button(key="decision_A").click().run()

    at.button(key="decision_C").click().run()

    assert at.button(key="decision_A").label == "A — Approve live execution"
    assert any("Configured role models" in info.value for info in at.info)
    assert not any("test-key-never-used" in info.value for info in at.info)
    assert not at.exception


def test_paused_investigation_can_continue_locally_without_model_calls(
    streamlit_environment: Path,
) -> None:
    at = app_test().run()
    at.text_area(key="seed").input("Continue after a pause without another provider call.")
    at.button(key="prepare_start").click().run()
    at.button(key="decision_A").click().run()
    at.button(key="decision_D").click().run()
    at.button(key="decision_A").click().run()
    at.button(key="decision_D").click().run()

    assert at.button(key="decision_A").label == "A — Continue live with configured models"
    assert at.button(key="decision_B").label == "B — Continue locally without model calls"

    at.button(key="decision_B").click().run()

    record = MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    ).list_records()[0]
    # Pausing at evidence review preserved that question, so continuing locally
    # re-asks it rather than running the rest of the workflow unreviewed.
    assert record.workflow.stage is WorkflowStage.EVIDENCE_CHECKPOINT
    assert record.workflow.status.value == "active"
    assert len(record.model_receipts) == 0
    assert at.button(key="decision_A").label == "A — Accept"

    at.button(key="decision_A").click().run()

    finished = MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    ).list_records()[0]
    assert finished.workflow.stage is WorkflowStage.ACTION_CHECKPOINT
    assert len(finished.model_receipts) == 0


def test_saved_records_filter_matches_seed_and_hides_misses(
    streamlit_environment: Path,
) -> None:
    at = app_test().run()
    at.text_area(key="seed").input("Why does the kettle whistle?")
    at.button(key="prepare_start").click().run()
    at.button(key="decision_A").click().run()
    at.button(key="decision_D").click().run()
    for _ in range(3):
        at.button(key="decision_A").click().run()
    at.button(key="return_home").click().run()

    at.text_input(key="record_filter").input("zebra-parade").run()
    assert not any(box.key == "saved_record" for box in at.selectbox)

    at.text_input(key="record_filter").input("kettle").run()
    assert any(
        option.startswith("Why does the kettle whistle?")
        for option in at.selectbox(key="saved_record").options
    )
    assert not at.exception


def test_custom_answer_field_is_hidden_until_e_is_selected(
    streamlit_environment: Path,
) -> None:
    at = app_test().run()
    at.text_area(key="seed").input("Let me add detail with minimal typing.")
    at.button(key="prepare_start").click().run()

    assert not any(field.key == "custom_answer" for field in at.text_area)
    at.button(key="decision_E").click().run()

    assert at.text_area(key="custom_answer").label == "Custom answer"
    assert at.button(key="submit_custom").label == "Submit custom answer"


def test_saved_cli_record_is_available_to_resume_in_streamlit(
    streamlit_environment: Path,
) -> None:
    from typer.testing import CliRunner

    from forge.cli import app

    started = CliRunner().invoke(
        app,
        ["investigate", "--seed", "Move between interfaces.", "--mode", "quick"],
        input="D\nA\nD\n",
    )
    assert started.exit_code == 0, started.output

    at = app_test().run()
    saved_option = next(
        option
        for option in at.selectbox(key="saved_record").options
        if option.startswith("Move between interfaces.")
    )
    at.selectbox(key="saved_record").select(saved_option)
    at.button(key="resume_saved").click().run()

    assert at.button(key="decision_A").label == "A — Resume from saved work"
    at.button(key="decision_A").click().run()
    resumed = MarkdownInvestigationRepository(
        streamlit_environment / "outputs" / "investigations"
    ).list_records()[0]
    # The CLI run paused at evidence review; resuming re-opens that question.
    assert resumed.workflow.stage.value == "evidence_checkpoint"
    assert resumed.workflow.status.value == "active"


def test_streamlit_record_is_available_to_resume_in_cli(
    streamlit_environment: Path,
) -> None:
    from typer.testing import CliRunner

    from forge.cli import app

    at = app_test().run()
    at.text_area(key="seed").input("Start here and finish in the terminal.")
    at.button(key="prepare_start").click().run()
    at.button(key="decision_A").click().run()
    at.button(key="decision_D").click().run()
    at.button(key="decision_A").click().run()
    at.button(key="decision_D").click().run()

    repository = MarkdownInvestigationRepository(
        streamlit_environment / "outputs" / "investigations"
    )
    paused = repository.list_records()[0]
    assert paused.workflow.status.value == "paused"

    # Resuming re-asks the preserved evidence question before the action one.
    resumed = CliRunner().invoke(app, ["resume", paused.id], input="A\nA\nA\n")

    assert resumed.exit_code == 0, resumed.output
    assert repository.load(paused.id).workflow.stage.value == "completed"


def test_live_saved_record_requires_fresh_ae_confirmation_without_exposing_secret(
    streamlit_environment: Path,
) -> None:
    investigation_id = "inv_live_streamlit_resume"
    prompt = live_run_confirmation_prompt(
        investigation_id=investigation_id,
        depth=DepthMode.QUICK,
        budget=DepthBudget(max_calls=8, max_output_tokens_per_call=1200),
        source_attached=False,
    )
    record = InvestigationRecord(
        id=investigation_id,
        seed="Resume paid work only after another confirmation.",
        workflow=InvestigationWorkflow.start(
            depth=DepthMode.QUICK,
            at=datetime(2026, 7, 17, tzinfo=UTC),
        ),
        decisions=(submit_decision(prompt, "A"),),
        live_execution_approved=True,
    )
    MarkdownInvestigationRepository(streamlit_environment / "outputs" / "investigations").save(
        record
    )

    at = app_test().run()
    saved_option = next(
        option
        for option in at.selectbox(key="saved_record").options
        if option.startswith("Resume paid work")
    )
    at.selectbox(key="saved_record").select(saved_option)
    at.button(key="resume_saved").click().run()

    assert any("Continue a live Quick investigation" in block.value for block in at.markdown)
    assert at.button(key="decision_A").label == "A — Approve live execution"
    assert "test-key-never-used" not in str(at.session_state)


def test_exhausted_live_record_opens_the_local_continuation_path(
    streamlit_environment: Path,
) -> None:
    investigation_id = "inv_exhausted_live_resume"
    at_time = datetime(2026, 7, 18, tzinfo=UTC)
    workflow = InvestigationWorkflow.start(depth=DepthMode.QUICK, at=at_time)
    for stage in (
        WorkflowStage.FOCUS_CHECKPOINT,
        WorkflowStage.PREMISES_EXTRACTED,
        WorkflowStage.EVIDENCE_CHECKPOINT,
        WorkflowStage.CONNECTIONS_GENERATED,
    ):
        workflow = workflow.advance(stage, at=at_time)
    workflow = workflow.pause(at=at_time)
    approval_prompt = live_run_confirmation_prompt(
        investigation_id=investigation_id,
        depth=DepthMode.QUICK,
        budget=DepthBudget(max_calls=8, max_output_tokens_per_call=1200),
        source_attached=False,
    )
    receipts = tuple(
        ModelReceipt(
            role=ModelRole.CONNECTION_FINDER,
            model="test/model",
            started_at=at_time,
            finished_at=at_time,
            duration_ms=0,
            attempts=1,
            usage=ModelUsage(),
            prompt_contract_version="connection-finder-v1",
            artifact_path=streamlit_environment / f"outputs/model-calls/call_{index}.json",
        )
        for index in range(8)
    )
    record = InvestigationRecord(
        id=investigation_id,
        seed="Continue locally after the live budget is exhausted.",
        workflow=workflow,
        decisions=(submit_decision(approval_prompt, "A"),),
        live_execution_approved=True,
        model_receipts=receipts,
    )
    MarkdownInvestigationRepository(streamlit_environment / "outputs/investigations").save(record)

    at = app_test().run()
    saved_option = next(
        option
        for option in at.selectbox(key="saved_record").options
        if option.startswith("Continue locally")
    )
    at.selectbox(key="saved_record").select(saved_option)
    at.button(key="resume_saved").click().run()

    assert at.button(key="decision_A").label == "A — Continue live with configured models"
    assert at.button(key="decision_B").label == "B — Continue locally without model calls"
    assert not any("Approve live execution" in button.label for button in at.button)

    at.button(key="decision_A").click().run()

    assert at.button(key="decision_A").label == "A — Approve live execution"
    assert not at.exception


def test_recovery_screen_shows_quarantined_model_output_without_trusting_it(
    streamlit_environment: Path,
) -> None:
    investigation_id = "inv_quarantined_response"
    at_time = datetime(2026, 7, 18, tzinfo=UTC)
    workflow = InvestigationWorkflow.start(depth=DepthMode.QUICK, at=at_time)
    for stage in (
        WorkflowStage.FOCUS_CHECKPOINT,
        WorkflowStage.PREMISES_EXTRACTED,
        WorkflowStage.EVIDENCE_CHECKPOINT,
    ):
        workflow = workflow.advance(stage, at=at_time)
    approval_prompt = live_run_confirmation_prompt(
        investigation_id=investigation_id,
        depth=DepthMode.QUICK,
        budget=DepthBudget(max_calls=8, max_output_tokens_per_call=1200),
        source_attached=False,
    )
    artifact_path = (
        streamlit_environment / "outputs/model-calls" / investigation_id / "call_invalid.json"
    )
    artifact_path.parent.mkdir(parents=True)
    artifact_path.write_text(
        '{"response":{"choices":[{"message":{"content":"<b>model output, not HTML</b>"}}]}}',
        encoding="utf-8",
    )
    receipt = ModelReceipt(
        role=ModelRole.CONNECTION_FINDER,
        model="test/model",
        started_at=at_time,
        finished_at=at_time,
        duration_ms=0,
        attempts=1,
        usage=ModelUsage(),
        prompt_contract_version="connection-finder-v1",
        artifact_path=artifact_path,
    )
    record = InvestigationRecord(
        id=investigation_id,
        seed="Let me inspect rejected output.",
        workflow=workflow,
        decisions=(submit_decision(approval_prompt, "A"),),
        pending_decision=_recovery_prompt(
            investigation_id,
            workflow.stage,
            failure_kind=FailureKind.MALFORMED_OUTPUT,
        ),
        live_execution_approved=True,
        model_receipts=(receipt,),
    )
    MarkdownInvestigationRepository(streamlit_environment / "outputs/investigations").save(record)

    at = app_test().run()
    saved_option = next(
        option
        for option in at.selectbox(key="saved_record").options
        if option.startswith("Let me inspect")
    )
    at.selectbox(key="saved_record").select(saved_option)
    at.button(key="resume_saved").click().run()
    at.button(key="decision_A").click().run()

    assert any("quarantined" in item.value.lower() for item in at.markdown)
    assert any("quarantined" in block.value.lower() for block in at.markdown)
    assert any(item.value == "<b>model output, not HTML</b>" for item in at.code)
    assert not at.exception


def test_streamlit_defaults_to_loopback_binding() -> None:
    config = (Path(__file__).parents[2] / ".streamlit/config.toml").read_text(encoding="utf-8")

    assert 'address = "127.0.0.1"' in config
    assert 'backgroundColor = "#0c0b09"' in config
    assert 'secondaryBackgroundColor = "#161411"' in config
    assert 'textColor = "#e7d5b0"' in config


def test_streamlit_records_experiment_result_and_renders_source_citation_highlights(
    streamlit_environment: Path,
) -> None:
    from typer.testing import CliRunner

    from forge.cli import app

    source_file = streamlit_environment / "thermal-notes.md"
    source_file.write_text(
        "Measured heat flux dropped by 42% after sealing the flange.\nSecond observation line.\n",
        encoding="utf-8",
    )
    started = CliRunner().invoke(
        app,
        [
            "investigate",
            "--seed",
            "Does flange sealing explain the heat-flux drop?",
            "--mode",
            "quick",
            "--source",
            str(source_file),
        ],
        input="D\nA\nA\nA\nA\n",
    )
    assert started.exit_code == 0, started.output

    at = app_test().run()
    saved_option = next(
        option
        for option in at.selectbox(key="saved_record").options
        if option.startswith("Does flange sealing")
    )
    at.selectbox(key="saved_record").select(saved_option)
    at.button(key="resume_saved").click().run()

    assert "Source citation highlights" in [expander.label for expander in at.expander]
    assert any("epi\\_source\\_span\\_0\\_1" in md.value for md in at.markdown)

    assert at.button(key="open_record_result").label == "Record experiment result"
    at.button(key="open_record_result").click().run()
    at.text_input(key="result_observation").input(
        "Bench repeat confirmed a 41% drop across two sealed flanges."
    )
    at.button(key="decision_A").click().run()

    assert not at.exception
    assert any("Recorded epi_experiment_result_1" in info.value for info in at.info)
    record = MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    ).list_records()[0]
    assert record.active_hypotheses[0].uncertainty.level.value == "high"
    assert record.epistemic_items[-1].id == "epi_experiment_result_1"
