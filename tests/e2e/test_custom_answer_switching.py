"""An opened custom editor must not trap the visible ordinary choices."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from forge.application.decisions import ChoiceLetter
from forge.persistence.markdown import MarkdownInvestigationRepository
from forge.persistence.metadata import ExecutionMode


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
    for directory in ("data", "outputs", "logs"):
        variable = {"data": "DATA", "outputs": "OUTPUT", "logs": "LOG"}[directory]
        monkeypatch.setenv(f"FORGE_{variable}_DIR", str(tmp_path / directory))
    return tmp_path


def _open_mode() -> AppTest:
    app_path = Path(__file__).parents[2] / "src/forge/ui/streamlit_app.py"
    at = AppTest.from_file(app_path, default_timeout=10).run()
    at.text_area(key="seed").input("Fabricated custom-choice recovery question")
    at.button(key="prepare_start").click().run()
    return at


@pytest.mark.parametrize(
    "letter,depth", [("A", "quick"), ("B", "standard"), ("C", "deep"), ("D", None)]
)
def test_ordinary_mode_choice_ignores_unsubmitted_custom_text(
    streamlit_environment: Path, letter: str, depth: str | None
) -> None:
    at = _open_mode()
    at.button(key="decision_E").click().run()
    at.text_area(key="custom_answer").input("abcde stays typed text").run()
    at.button(key=f"decision_{letter}").click().run()

    assert not at.exception
    if depth is None:
        assert "pending_start" not in at.session_state.filtered_state
        assert at.button(key="prepare_start").label == "Open case"
    else:
        pending = at.session_state["pending_start"]
        assert pending["depth"].value == depth
        assert pending["mode_attempt"].selection.letter is ChoiceLetter(letter)
        assert pending["mode_attempt"].custom_answer is None
        assert at.button(key="decision_D").label == "D — Use deterministic preview"
    assert not MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    ).list_records()


def test_preview_can_replace_unsubmitted_custom_live_answer(streamlit_environment: Path) -> None:
    at = _open_mode()
    at.button(key="decision_A").click().run()
    at.button(key="decision_E").click().run()
    at.text_area(key="custom_answer").input("abcde stays typed text").run()
    at.button(key="decision_D").click().run()

    assert not at.exception
    assert at.button(key="decision_A").label == "A — Trace constraints"
    records = MarkdownInvestigationRepository(
        streamlit_environment / "outputs/investigations"
    ).list_records()
    assert len(records) == 1
    assert records[0].execution_mode is ExecutionMode.PREVIEW
    assert not records[0].model_receipts
    assert records[0].decisions[-1].selection.letter is ChoiceLetter.D
    assert records[0].decisions[-1].custom_answer is None


def test_custom_mode_still_requires_explicit_submission(streamlit_environment: Path) -> None:
    at = _open_mode()
    at.button(key="decision_E").click().run()
    at.text_area(key="custom_answer").input("Quick with fabricated notes").run()
    assert at.session_state["pending_start"]["prompt"].kind.value == "mode"
    at.button(key="submit_custom").click().run()

    assert not at.exception
    pending = at.session_state["pending_start"]
    assert pending["depth"].value == "quick"
    assert pending["mode_attempt"].selection.letter is ChoiceLetter.E
    assert pending["mode_attempt"].custom_answer == "Quick with fabricated notes"
