import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from forge.cli import app
from forge.persistence.markdown import MarkdownInvestigationRepository

runner = CliRunner()


@pytest.fixture
def cli_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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
    return tmp_path


def test_quick_investigation_completes_with_single_letter_choices(
    cli_environment: Path,
) -> None:
    result = runner.invoke(
        app,
        ["investigate", "--seed", "Why does the kettle whistle?", "--mode", "quick"],
        input="D\na\nA\n A \n",
    )

    assert result.exit_code == 0, result.output
    assert "Completed" in result.output
    assert "at most 8 model calls" in result.output
    match = re.search(r"inv_[a-z0-9]+", result.output)
    assert match is not None
    record_path = cli_environment / "outputs" / "investigations" / f"{match.group()}.md"
    assert record_path.is_file()
    record = MarkdownInvestigationRepository(record_path.parent).load(match.group())
    assert record.decisions[0].prompt.kind.value == "live_confirmation"
    assert record.decisions[0].selection.letter.value == "D"
    assert record.live_execution_approved is False

    listed = runner.invoke(app, ["list"])
    assert match.group() in listed.output
    assert "completed" in listed.output


def test_search_finds_records_by_seed_and_indexed_content(cli_environment: Path) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Why does the kettle whistle?", "--mode", "quick"],
        input="D\na\nA\n A \n",
    )
    assert started.exit_code == 0, started.output
    match = re.search(r"inv_[a-z0-9]+", started.output)
    assert match is not None

    by_seed = runner.invoke(app, ["search", "kettle"])
    assert by_seed.exit_code == 0, by_seed.output
    assert match.group() in by_seed.output

    by_content = runner.invoke(app, ["search", "constraint"])
    assert by_content.exit_code == 0, by_content.output
    assert match.group() in by_content.output

    nothing = runner.invoke(app, ["search", "zebra-parade"])
    assert nothing.exit_code == 0, nothing.output
    assert "No matches" in nothing.output


def test_show_renders_findings_for_a_saved_record(cli_environment: Path) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Why does the kettle whistle?", "--mode", "quick"],
        input="D\na\nA\n A \n",
    )
    assert started.exit_code == 0, started.output
    match = re.search(r"inv_[a-z0-9]+", started.output)
    assert match is not None

    shown = runner.invoke(app, ["show", match.group()])

    assert shown.exit_code == 0, shown.output
    assert "Findings" in shown.output
    assert "Machine-readable record" not in shown.output

    missing = runner.invoke(app, ["show", "inv_never_saved"])
    assert missing.exit_code == 1
    assert "No saved investigation" in missing.output


def test_declining_live_confirmation_starts_nothing(cli_environment: Path) -> None:
    result = runner.invoke(
        app,
        ["investigate", "--seed", "Do not spend anything.", "--mode", "quick"],
        input="B\n",
    )

    assert result.exit_code == 0, result.output
    assert "no provider call was made" in result.output
    repository = MarkdownInvestigationRepository(cli_environment / "outputs" / "investigations")
    assert repository.list_records() == ()


def test_reviewing_configuration_returns_to_live_confirmation(cli_environment: Path) -> None:
    result = runner.invoke(
        app,
        ["investigate", "--seed", "Review before deciding.", "--mode", "quick"],
        input="C\nB\n",
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("Start a live Quick investigation") == 2
    assert "Configured role models:" in result.output
    assert "Researcher: test/model" in result.output
    assert "test-key-never-used" not in result.output
    assert "no provider call was made" in result.output


def test_prior_investigation_can_seed_a_traceable_follow_up(cli_environment: Path) -> None:
    first = runner.invoke(
        app,
        ["investigate", "--seed", "Why does the kettle whistle?", "--mode", "quick"],
        input="D\nA\nA\nA\n",
    )
    assert first.exit_code == 0, first.output
    first_match = re.search(r"inv_[a-z0-9]+", first.output)
    assert first_match is not None
    first_id = first_match.group()

    # Standard depth retrieves prior conclusions; quick deliberately does not.
    follow_up = runner.invoke(
        app,
        [
            "investigate",
            "--seed",
            "What should we test next?",
            "--mode",
            "standard",
            "--prior",
            first_id,
        ],
        input="D\nA\nA\nA\nA\n",
    )

    assert follow_up.exit_code == 0, follow_up.output
    follow_up_id = re.findall(r"inv_[a-z0-9]+", follow_up.output)[-1]
    assert follow_up_id != first_id
    record = MarkdownInvestigationRepository(cli_environment / "outputs" / "investigations").load(
        follow_up_id
    )
    assert record.prior_investigation_ids == (first_id,)
    # The prior record's conclusions travel as referenced items, not as text
    # glued onto the new seed.
    assert record.prior_references
    assert all(reference.investigation_id == first_id for reference in record.prior_references)
    assert {reference.kind for reference in record.prior_references} >= {"hypothesis"}
    assert first_id not in record.seed


def test_interactive_mode_selection_uses_ae_when_flag_is_omitted(
    cli_environment: Path,
) -> None:
    result = runner.invoke(
        app,
        ["investigate", "--seed", "Choose a bounded mode with one letter."],
        input="A\nD\nA\nA\nA\n",
    )

    assert result.exit_code == 0, result.output
    assert "How deep should this investigation go?" in result.output
    assert "Starting" in result.output and "in quick mode" in result.output


def test_rebuild_index_command_restores_projection_from_markdown(
    cli_environment: Path,
) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Rebuild this canonical record.", "--mode", "quick"],
        input="D\nA\nA\nA\n",
    )
    assert started.exit_code == 0, started.output
    index_path = cli_environment / "data" / "forge.sqlite3"
    index_path.unlink()

    rebuilt = runner.invoke(app, ["rebuild-index"])

    assert rebuilt.exit_code == 0, rebuilt.output
    assert "from 1 canonical record" in rebuilt.output
    assert index_path.is_file()


def test_invalid_choice_repeats_the_same_question_before_continuing(
    cli_environment: Path,
) -> None:
    result = runner.invoke(
        app,
        ["investigate", "--seed", "What survives a bad input?", "--mode", "quick"],
        input="D\nnot-a-choice\nA\nA\nA\n",
    )

    assert result.exit_code == 0, result.output
    assert "Choose A, B, C, D, or E." in result.output
    assert result.output.count("Which focus should guide this investigation?") == 2
    assert "Completed" in result.output


def test_deferred_action_pauses_and_resume_reasks_the_question(
    cli_environment: Path,
) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Can I decide later?", "--mode", "quick"],
        input="D\nA\nA\nB\n",
    )

    assert started.exit_code == 0, started.output
    assert "Paused at action checkpoint" in started.output
    match = re.search(r"Resume later with: forge resume (inv_[a-z0-9]+)", started.output)
    assert match is not None

    resumed = runner.invoke(app, ["resume", match.group(1)], input="A\nA\n")

    assert resumed.exit_code == 0, resumed.output
    assert "What should we do with the proposed test or action?" in resumed.output
    assert "Completed" in resumed.output


def test_local_source_requires_consent_and_can_stay_local(
    cli_environment: Path,
) -> None:
    source = cli_environment / "private-observation.md"
    source.write_text("This should remain local.", encoding="utf-8")

    result = runner.invoke(
        app,
        [
            "investigate",
            "--seed",
            "What follows from the private observation?",
            "--mode",
            "quick",
            "--source",
            str(source),
        ],
        input="D\nC\nA\nA\nA\n",
    )

    assert result.exit_code == 0, result.output
    assert "will leave this machine only after explicit approval" in result.output
    assert "May this local source be sent" in result.output
    match = re.search(r"inv_[a-z0-9]+", result.output)
    assert match is not None
    repository = MarkdownInvestigationRepository(cli_environment / "outputs" / "investigations")
    record = repository.load(match.group())
    assert record.source_transmission_approved is False
    assert record.source_references[0].path == str(source)


def test_unsupported_local_source_fails_before_investigation_creation(
    cli_environment: Path,
) -> None:
    source = cli_environment / "unsupported.pdf"
    source.write_bytes(b"%PDF-1.7")

    result = runner.invoke(
        app,
        ["investigate", "--seed", "Do not start.", "--source", str(source)],
    )

    assert result.exit_code == 2
    assert "Only UTF-8 .txt and .md sources are supported." in result.output
    repository = MarkdownInvestigationRepository(cli_environment / "outputs" / "investigations")
    assert repository.list_records() == ()


def test_config_check_reports_missing_settings_without_secrets(
    cli_environment: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FORGE_MODEL_SKEPTIC")

    result = runner.invoke(app, ["config-check"])

    assert result.exit_code == 1
    assert "FORGE_MODEL_SKEPTIC" in result.output
    assert "test-key-never-used" not in result.output


def test_record_result_cli_logs_outcome_with_single_letter_choice_and_updates_hypothesis(
    cli_environment: Path,
) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Does insulation halve cooling rate?", "--mode", "quick"],
        input="D\nA\nA\nA\n",
    )
    assert started.exit_code == 0, started.output
    match = re.search(r"inv_[a-z0-9]+", started.output)
    assert match is not None
    inv_id = match.group()

    recorded = runner.invoke(
        app,
        [
            "record-result",
            inv_id,
            "--observation",
            "Cooling rate dropped by only 12%, disconfirming the 50% prediction.",
        ],
        input="B\n",
    )
    assert recorded.exit_code == 0, recorded.output
    assert "Recorded epi_experiment_result_1" in recorded.output
    assert "low confidence" in recorded.output

    record = MarkdownInvestigationRepository(cli_environment / "outputs" / "investigations").load(
        inv_id
    )
    assert record.active_hypotheses[0].uncertainty.level.value == "low"
    assert record.epistemic_items[-1].id == "epi_experiment_result_1"
    assert record.epistemic_items[-1].verification.value == "user_attested"


def test_export_command_writes_shareable_html_and_text(cli_environment: Path) -> None:
    started = runner.invoke(
        app,
        ["investigate", "--seed", "Why do bearings wear unevenly?"],
        input="A\nD\nA\nA\nA\n",
    )
    assert started.exit_code == 0, started.output
    match = re.search(r"inv_[0-9a-f]+", started.output)
    assert match is not None
    inv_id = match.group()

    html_out = cli_environment / "report.html"
    exported_html = runner.invoke(
        app,
        ["export", inv_id, "--format", "html", "--output", str(html_out)],
    )
    assert exported_html.exit_code == 0, exported_html.output
    assert "HTML report (shareable)" in exported_html.output
    html_text = html_out.read_text(encoding="utf-8")
    assert "Why do bearings wear unevenly?" in html_text
    assert "## Machine-readable record" not in html_text

    text_out = cli_environment / "archive.txt"
    exported_text = runner.invoke(
        app,
        ["export", inv_id, "--format", "text", "--output", str(text_out)],
    )
    assert exported_text.exit_code == 0, exported_text.output
    assert text_out.exists()
    assert "Why do bearings wear unevenly?" in text_out.read_text(encoding="utf-8")
