"""Presentation-only views derived from canonical investigation records."""

import re
from dataclasses import dataclass

from forge.application.decisions import DecisionKind
from forge.domain.epistemics import (
    DerivedClaim,
    Evidence,
    ExploratoryItem,
    Premise,
    PrimarySourceDetails,
    format_source_span,
    group_epistemic_items,
)
from forge.domain.investigation import WorkflowStage
from forge.persistence.markdown import (
    CHALLENGE_LABELS,
    VERIFICATION_LABELS,
    key_findings,
    progress_summary,
    replacement_state,
)
from forge.persistence.metadata import InvestigationRecord

_STAGES = (
    WorkflowStage.SEEDED,
    WorkflowStage.SOURCE_CONSENT,
    WorkflowStage.FOCUS_CHECKPOINT,
    WorkflowStage.PREMISES_EXTRACTED,
    WorkflowStage.EVIDENCE_CHECKPOINT,
    WorkflowStage.CONNECTIONS_GENERATED,
    WorkflowStage.HYPOTHESES_SYNTHESIZED,
    WorkflowStage.STRESS_TESTED,
    WorkflowStage.ACTIONS_DESIGNED,
    WorkflowStage.ACTION_CHECKPOINT,
    WorkflowStage.COMPLETED,
)

# Which sections of the record each checkpoint is actually asking about. A
# checkpoint that shows none of its subject is not an informed approval.
_CHECKPOINT_SUBJECTS: dict[DecisionKind, tuple[str, ...]] = {
    DecisionKind.SOURCE_CONSENT: ("Local sources",),
    DecisionKind.FOCUS_CHECKPOINT: ("Findings",),
    DecisionKind.EVIDENCE_CHECKPOINT: ("Premises", "Evidence", "Derived claims"),
    DecisionKind.ACTION_CHECKPOINT: (
        "Proposed action",
        "Connections and hypotheses",
        "Skeptical challenges",
    ),
}


@dataclass(frozen=True, slots=True)
class ReviewSection:
    title: str
    lines: tuple[str, ...]


def completed_stage_labels(record: InvestigationRecord) -> tuple[str, ...]:
    """Return stages this investigation has actually finished.

    The stage it is currently waiting at has been reached, not completed, so it
    is excluded rather than presented as done.
    """

    reached = {event.to_stage for event in record.workflow.history}
    reached.add(WorkflowStage.SEEDED)
    reached.discard(record.workflow.stage)
    return tuple(stage.value.replace("_", " ").title() for stage in _STAGES if stage in reached)


def markdown_heading_text(value: str) -> str:
    """Render untrusted text literally inside a one-line Markdown heading."""

    normalized = " ".join(value.splitlines())
    return re.sub(r"([!\"#$%&'()*+,\-./:;<=>?@[\\\]^_`{|}~])", r"\\\1", normalized)


def markdown_inline_text(value: str) -> str:
    """Render untrusted text literally inside Markdown body copy.

    Model and source strings reach the page unescaped otherwise, where they can
    become links or pull in a remote image.
    """

    return re.sub(r"([\\`*_{}\[\]()#+\-.!|<>~])", r"\\\1", value)


def review_sections(record: InvestigationRecord) -> tuple[ReviewSection, ...]:
    """Group canonical content for concise, non-authoritative UI review panels."""

    superseded = frozenset(record.superseded_item_ids)

    def item_line(item) -> str:
        retired = " [retired from use by review]" if item.id in superseded else ""
        detail = ""
        if isinstance(item, Evidence):
            detail = (
                f" — {item.details.evidence_type}, {VERIFICATION_LABELS[item.verification]}"
                f", source: {item.provenance.origin}"
            )
            if item.provenance.locator:
                detail += f" ({item.provenance.locator})"
            if (
                isinstance(item.details, PrimarySourceDetails)
                and item.details.span is not None
                and format_source_span(item.details.span) != item.provenance.locator
            ):
                detail += f" [{format_source_span(item.details.span)}]"
        elif isinstance(item, Premise):
            detail = f" — origin: {item.origin}"
        elif isinstance(item, DerivedClaim):
            detail = f" — depends on {', '.join(item.dependencies)}; derivation: {item.derivation}"
        elif isinstance(item, ExploratoryItem):
            detail = f" — {item.exploratory_type.value}"
            if item.based_on:
                detail += f", based on {', '.join(item.based_on)}"
        return (
            f"{item.id}{retired}: {item.statement} — Confidence: "
            f"{item.uncertainty.level.value} ({item.uncertainty.rationale}){detail}"
        )

    groups = group_epistemic_items(record.epistemic_items)
    challenges = tuple(
        f"{CHALLENGE_LABELS[item.disposition]} — target {item.target_id}"
        + (
            f" (retired from use; {replacement_state(record, item.target_id).value})"
            if item.target_id in superseded
            else " (still standing; no revision was performed)"
        )
        + f": {item.challenge} — {item.rationale}"
        for item in record.skeptical_challenges
    )
    sources = tuple(
        f"{source.path} — SHA-256 {source.sha256}"
        + (
            " — approved for transmission"
            if record.source_transmission_approved
            else " — not approved for transmission"
        )
        for source in record.source_references
    )
    return (
        ReviewSection("Findings", key_findings(record)),
        ReviewSection("Local sources", sources),
        ReviewSection("Premises", tuple(item_line(item) for item in groups.premises)),
        ReviewSection("Evidence", tuple(item_line(item) for item in groups.evidence)),
        ReviewSection("Derived claims", tuple(item_line(item) for item in groups.claims)),
        ReviewSection(
            "Connections and hypotheses",
            tuple(item_line(item) for item in groups.exploratory),
        ),
        ReviewSection("Skeptical challenges", challenges),
        ReviewSection("Proposed action", action_lines(record)),
        ReviewSection("Open questions and corrections", record.unresolved_questions),
    )


def action_lines(record: InvestigationRecord) -> tuple[str, ...]:
    """Render the complete proposal, not just its headline sentence."""

    action = record.selected_action
    if action is None:
        return ()
    lines = [
        f"Action: {action.statement}",
        f"Decision so far: {record.action_status.value}",
        f"Authored by: {action.authored_by}",
        "Tests hypotheses: " + (", ".join(action.hypothesis_ids) or "none recorded"),
    ]
    if action.procedure:
        lines.append(f"Procedure: {action.procedure}")
    lines.extend(
        [
            f"Expected signal: {action.expected_observation}",
            f"Disconfirming signal: {action.disconfirming_observation}",
            f"Cost: {action.cost}",
            f"Risk: {action.risk}",
            f"Stop when: {action.stopping_condition}",
        ]
    )
    if action.reproducibility_needs:
        lines.append(f"Reproducibility: {action.reproducibility_needs}")
    return tuple(lines)


def checkpoint_review(
    record: InvestigationRecord,
    kind: DecisionKind,
) -> tuple[ReviewSection, ...]:
    """Return exactly the record content a checkpoint is asking approval for."""

    wanted = _CHECKPOINT_SUBJECTS.get(kind)
    if wanted is None:
        return ()
    by_title = {section.title: section for section in review_sections(record)}
    sections = [by_title[title] for title in wanted if title in by_title]
    sections.append(by_title["Open questions and corrections"])
    return tuple(section for section in sections if section.lines)


def status_label(record: InvestigationRecord) -> str:
    """One plain lifecycle phrase, not a raw workflow enum."""

    return progress_summary(record)


__all__ = [
    "ReviewSection",
    "action_lines",
    "checkpoint_review",
    "completed_stage_labels",
    "markdown_heading_text",
    "markdown_inline_text",
    "review_sections",
    "status_label",
]
