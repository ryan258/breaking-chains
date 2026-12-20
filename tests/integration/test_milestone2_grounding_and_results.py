from datetime import UTC, datetime
from pathlib import Path

import pytest

from forge.application.orchestrator import InvestigationOrchestrator
from forge.application.preview_runner import DeterministicSpecialistRunner
from forge.application.source_ingestion import (
    import_local_source,
    render_highlighted_source,
    resolve_source_span,
)
from forge.domain.epistemics import (
    ConfidenceLevel,
    Evidence,
    EvidenceVerification,
    ExperimentResultDetails,
    LinkKind,
    PrimarySourceDetails,
    format_source_span,
)
from forge.domain.investigation import DepthMode, WorkflowStage
from forge.exports import ExportFormat, export_record
from forge.persistence.markdown import (
    MarkdownInvestigationRepository,
    key_findings,
    render_record,
)
from forge.persistence.sqlite import SQLiteProjection, rebuild_projection
from forge.persistence.unit_of_work import InvestigationUnitOfWork


def make_runtime(tmp_path: Path):
    markdown = MarkdownInvestigationRepository(tmp_path / "outputs" / "investigations")
    sqlite_path = tmp_path / "data" / "forge.sqlite3"
    projection = SQLiteProjection(sqlite_path)
    store = InvestigationUnitOfWork(markdown, projection)
    runner = DeterministicSpecialistRunner()
    orchestrator = InvestigationOrchestrator(
        store=store,
        specialists=runner,
        clock=lambda: datetime.now(UTC),
        lock_root=tmp_path / "data" / "locks",
    )
    return orchestrator, markdown, projection, sqlite_path


def test_resolve_source_span_computes_utf8_byte_char_and_line_ranges() -> None:
    content = "Title: αβγ\nSecond line: 100 µm ± 2 µm\nThird line\n"
    quote = "Second line: 100 µm ± 2 µm"

    span = resolve_source_span(content, quote)

    assert span is not None
    assert span.start_line == 2
    assert span.end_line == 2
    assert content[span.start_char : span.end_char] == quote
    assert content.encode("utf-8")[span.start_byte : span.end_byte].decode("utf-8") == quote
    # Multi-byte Greek characters in line 1 make byte offsets strictly larger than char offsets.
    assert span.start_byte > span.start_char
    assert "line 2" in format_source_span(span)


@pytest.mark.asyncio
async def test_approved_source_produces_span_anchored_evidence_and_safe_highlights(
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "experiment-notes.md"
    source_path.write_text(
        "Valve pressure peaked at 4.2 bar before opening.\n<script>alert(1)</script>\n",
        encoding="utf-8",
    )
    imported = import_local_source(source_path)
    orchestrator, markdown, _, _ = make_runtime(tmp_path)

    view = await orchestrator.start(
        investigation_id="inv_span_anchor",
        seed="Why did the relief valve open early?",
        depth=DepthMode.QUICK,
        at=datetime(2026, 7, 17, 12, 0, tzinfo=UTC),
        source_reference=imported.reference,
    )
    while view.prompt is not None:
        view = await orchestrator.submit_decision(
            view.record.id,
            prompt_id=view.prompt.id,
            raw_choice="A",
        )

    record = markdown.load("inv_span_anchor")
    anchored = [
        item
        for item in record.epistemic_items
        if isinstance(item, Evidence)
        and item.verification is EvidenceVerification.SOURCE_ANCHORED
        and isinstance(item.details, PrimarySourceDetails)
        and item.details.span is not None
    ]
    assert len(anchored) == 1
    span = anchored[0].details.span
    assert span is not None
    assert span.start_line == 1
    assert span.end_line == 1

    highlighted = render_highlighted_source(
        imported.content,
        record.epistemic_items,
        source_path=imported.reference.path,
        source_sha256=imported.reference.sha256,
    )
    assert '<mark class="forge-citation-highlight"' in highlighted
    assert "Valve pressure peaked at 4.2 bar before opening." in highlighted
    assert "<script>" not in highlighted
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in highlighted

    # Shareable HTML exports render the human-readable span without leaking local paths.
    html_export = export_record(record, ExportFormat.HTML).data.decode("utf-8")
    assert str(source_path) not in html_export
    assert "line 1" in html_export


@pytest.mark.asyncio
async def test_record_experiment_result_updates_hypothesis_confidence_and_rebuilds_index(
    tmp_path: Path,
) -> None:
    orchestrator, markdown, projection, sqlite_path = make_runtime(tmp_path)
    view = await orchestrator.start(
        investigation_id="inv_empirical_loop",
        seed="Does pre-heating reduce pressure lag?",
        depth=DepthMode.QUICK,
        at=datetime(2026, 7, 17, 12, 0, tzinfo=UTC),
    )
    while view.prompt is not None:
        view = await orchestrator.submit_decision(
            view.record.id,
            prompt_id=view.prompt.id,
            raw_choice="A",
        )
    assert view.record.workflow.stage is WorkflowStage.COMPLETED
    initial_hypothesis = view.record.active_hypotheses[0]
    assert initial_hypothesis.uncertainty.level is ConfidenceLevel.MEDIUM

    # Record a confirming real-world test outcome (Choice A).
    result_view = await orchestrator.record_experiment_result(
        "inv_empirical_loop",
        raw_choice="A",
        observation="Lag dropped from 1.8 s to 0.4 s across three heated runs.",
        procedure="Pre-heated manifold to 65 C before opening main valve.",
        reproducibility_notes="Three consecutive bench trials at 1 atm ambient.",
    )
    assert result_view.error is None
    updated_record = markdown.load("inv_empirical_loop")
    updated_hypothesis = updated_record.active_hypotheses[0]
    assert updated_hypothesis.uncertainty.level is ConfidenceLevel.HIGH
    assert "epi_experiment_result_1 (supported)" in updated_hypothesis.uncertainty.rationale

    result_evidence = updated_record.epistemic_items[-1]
    assert isinstance(result_evidence, Evidence)
    assert result_evidence.verification is EvidenceVerification.USER_ATTESTED
    assert isinstance(result_evidence.details, ExperimentResultDetails)
    assert result_evidence.links[0].kind is LinkKind.SUPPORTS
    assert result_evidence.links[0].target_id == updated_hypothesis.id
    assert any(
        finding.startswith("Recorded result (epi_experiment_result_1):")
        for finding in key_findings(updated_record)
    )
    assert "Recorded result \\(epi_experiment_result_1\\)" in render_record(updated_record)

    # Rebuild SQLite index from canonical Markdown and verify relationships & search survive.
    rebuilt = rebuild_projection(sqlite_path, markdown.list_records())
    hits = rebuilt.search("Lag dropped from 1.8 s", category="evidence")
    assert len(hits) == 1
    assert hits[0].subtype == "experiment_result"
    assert (
        "epi_experiment_result_1",
        "supports",
        "inv_empirical_loop",
        updated_hypothesis.id,
    ) in rebuilt.relationships("inv_empirical_loop")

    # Follow-up investigation at Standard depth carries forward the updated high confidence
    # and the recorded experiment_result reference.
    follow_up = await orchestrator.start(
        investigation_id="inv_empirical_followup",
        seed="What happens at higher flow rates?",
        depth=DepthMode.STANDARD,
        at=datetime(2026, 7, 17, 13, 0, tzinfo=UTC),
        prior_investigation_ids=("inv_empirical_loop",),
    )
    by_kind = {ref.kind: ref for ref in follow_up.record.prior_references}
    assert "experiment_result" in by_kind
    assert by_kind["experiment_result"].statement.startswith("Lag dropped from 1.8 s")
    assert by_kind["hypothesis"].confidence == "high"
