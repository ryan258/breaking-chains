from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from forge.application.source_ingestion import import_local_source
from forge.domain.epistemics import (
    DerivedClaim,
    Evidence,
    EvidenceVerification,
    Premise,
    PrimarySourceDetails,
)
from forge.domain.investigation import DepthMode, InvestigationWorkflow
from forge.domain.model_calls import ModelRole
from forge.persistence.metadata import InvestigationRecord
from forge.roles.researcher import (
    RESEARCHER_PROMPT_VERSION,
    build_researcher_request,
    parse_researcher_output,
)


def record() -> InvestigationRecord:
    return InvestigationRecord(
        id="inv_researcher_contract",
        seed="A sample weighed 2.4 kilograms on a calibrated scale.",
        workflow=InvestigationWorkflow.start(
            depth=DepthMode.QUICK,
            at=datetime(2026, 7, 17, 12, 0, tzinfo=UTC),
        ),
    )


def valid_output() -> dict[str, object]:
    confidence = {"level": "medium", "rationale": "The setup needs independent review."}
    return {
        "epistemic_items": [
            {
                "id": "epi_scale_calibrated",
                "category": "premise",
                "statement": "The scale calibration is valid.",
                "uncertainty": confidence,
                "origin": "User-described setup",
            },
            {
                "id": "epi_mass_measurement",
                "category": "evidence",
                "statement": "The sample measured 2.4 kilograms.",
                "uncertainty": confidence,
                "provenance": {"origin": "User observation"},
                "details": {
                    "evidence_type": "measurement",
                    "method": "Calibrated scale",
                    "unit": "kilogram",
                    "conditions": "Single indoor reading",
                },
            },
            {
                "id": "epi_sample_nonzero_mass",
                "category": "derived_claim",
                "statement": "The sample has nonzero mass.",
                "uncertainty": confidence,
                "provenance": {"origin": "Researcher deduction"},
                "dependencies": ["epi_scale_calibrated", "epi_mass_measurement"],
                "derivation": "A valid positive mass measurement implies nonzero mass.",
            },
        ],
        "unsupported_assumptions": ["The indoor conditions did not bias the reading."],
    }


def test_researcher_output_preserves_epistemic_categories_and_assumptions() -> None:
    output = parse_researcher_output(valid_output(), record=record())

    assert isinstance(output.epistemic_items[0], Premise)
    assert isinstance(output.epistemic_items[1], Evidence)
    assert isinstance(output.epistemic_items[2], DerivedClaim)
    assert output.unsupported_assumptions == ("The indoor conditions did not bias the reading.",)


def test_researcher_rejects_dangling_derived_claim_dependencies() -> None:
    payload = valid_output()
    payload["epistemic_items"][2]["dependencies"] = ["epi_missing_evidence"]

    with pytest.raises(ValidationError, match="unknown local epistemic item"):
        parse_researcher_output(payload, record=record())


def test_researcher_schema_rejects_exploratory_items_as_evidence() -> None:
    payload = valid_output()
    payload["epistemic_items"][1] = {
        "id": "epi_guess",
        "category": "exploratory_item",
        "statement": "The sample may be unusually dense.",
        "uncertainty": {"level": "low", "rationale": "This is only a guess."},
        "provenance": {"origin": "Model suggestion"},
        "exploratory_type": "speculation",
    }

    with pytest.raises(ValidationError):
        parse_researcher_output(payload, record=record())


def test_researcher_request_is_versioned_and_requires_unsupported_assumptions() -> None:
    request = build_researcher_request(
        record(),
        model="vendor/researcher-model",
        call_id="call_researcher_contract",
        max_output_tokens=1200,
    )

    assert request.role is ModelRole.RESEARCHER
    assert request.prompt_contract_version == RESEARCHER_PROMPT_VERSION
    assert request.output_schema_name == "researcher_epistemics_v1"
    assert "unsupported assumptions" in request.messages[0].content.lower()


def test_researcher_anchors_verbatim_quote_to_verified_source_span(tmp_path: Path) -> None:
    source_file = tmp_path / "bench-log.md"
    source_file.write_text(
        "# Bench Log\nLine two: ΔT rose by 4.5 °C under load.\nLine three: stable.\n",
        encoding="utf-8",
    )
    imported = import_local_source(source_file)
    rec = record().model_copy(update={"source_references": (imported.reference,)})
    quote = "Line two: ΔT rose by 4.5 °C under load."
    payload = {
        "epistemic_items": [
            {
                "id": "epi_temp_rise",
                "category": "evidence",
                "statement": "Temperature rose by 4.5 °C under load.",
                "uncertainty": {"level": "high", "rationale": "Directly logged in bench notes."},
                "provenance": {"origin": "Bench log", "locator": imported.reference.path},
                "details": {
                    "evidence_type": "primary_source",
                    "source_reference": imported.reference.path,
                    "content_hash": imported.reference.sha256,
                    "quote": quote,
                    # A spoofed model span must be overwritten by the real file offsets.
                    "span": {
                        "start_char": 1,
                        "end_char": 2,
                        "start_byte": 1,
                        "end_byte": 2,
                        "start_line": 99,
                        "end_line": 99,
                    },
                },
            }
        ],
        "unsupported_assumptions": [],
    }

    parsed = parse_researcher_output(payload, record=rec)
    item = parsed.epistemic_items[0]
    assert isinstance(item, Evidence)
    assert item.verification is EvidenceVerification.SOURCE_ANCHORED
    assert isinstance(item.details, PrimarySourceDetails)
    assert item.details.span is not None
    assert item.details.span.start_line == 2
    assert item.details.span.end_line == 2
    assert imported.content[item.details.span.start_char : item.details.span.end_char] == quote
    encoded = imported.content.encode("utf-8")
    assert (
        encoded[item.details.span.start_byte : item.details.span.end_byte].decode("utf-8") == quote
    )


def test_researcher_rejects_fabricated_quote_not_present_in_source(tmp_path: Path) -> None:
    source_file = tmp_path / "bench-log.md"
    source_file.write_text("# Bench Log\nOnly baseline readings were recorded.\n", encoding="utf-8")
    imported = import_local_source(source_file)
    rec = record().model_copy(update={"source_references": (imported.reference,)})
    payload = {
        "epistemic_items": [
            {
                "id": "epi_fabricated_quote",
                "category": "evidence",
                "statement": "The sample melted at 900 K.",
                "uncertainty": {"level": "high", "rationale": "Claimed from source."},
                "provenance": {"origin": "Bench log"},
                "details": {
                    "evidence_type": "primary_source",
                    "source_reference": imported.reference.path,
                    "content_hash": imported.reference.sha256,
                    "quote": "This sentence does not exist anywhere in the file.",
                },
                "verification": "source_anchored",
            }
        ],
        "unsupported_assumptions": [],
    }

    parsed = parse_researcher_output(payload, record=rec)
    item = parsed.epistemic_items[0]
    assert isinstance(item, Evidence)
    assert item.verification is EvidenceVerification.UNVERIFIED
    assert isinstance(item.details, PrimarySourceDetails)
    assert item.details.span is None
