"""Human-readable canonical Markdown repository with lossless metadata."""

import html
import os
import tempfile
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from forge.domain.epistemics import (
    DerivedClaim,
    EpistemicItem,
    Evidence,
    EvidenceVerification,
    ExploratoryItem,
    ExploratoryType,
    Premise,
    PrimarySourceDetails,
    format_source_span,
    group_epistemic_items,
)
from forge.domain.identifiers import InvestigationId
from forge.domain.investigation import WorkflowStage, WorkflowStatus
from forge.persistence.metadata import (
    ChallengeDisposition,
    ExecutionMode,
    InvestigationRecord,
)

VERIFICATION_LABELS = {
    EvidenceVerification.UNVERIFIED: "unverified (model-asserted, not checked)",
    EvidenceVerification.SOURCE_ANCHORED: "anchored to a supplied source",
    EvidenceVerification.USER_ATTESTED: "attested by the user",
}


class RevisionState(StrEnum):
    """How far a retirement has actually progressed toward a replacement."""

    NONE = "none"
    ABANDONED = "retired without rework"
    PENDING = "revision pending"
    SYNTHESIZED = "replacement synthesized, not yet reviewed"
    REVIEWED = "replacement reviewed"


def replacement_state(record: InvestigationRecord, retired_item_id: str) -> RevisionState:
    """Report what one retirement achieved, not what it was meant to achieve.

    Replacement is established by lineage: only a hypothesis synthesized *after*
    the retirement can be its replacement. A hypothesis that survived the very
    same review is an original that stood, and counting it here would credit the
    record with rework it never did.
    """

    cycle = next(
        (
            candidate
            for candidate in record.revision_cycles
            if retired_item_id in candidate.retired_item_ids
        ),
        None,
    )
    if cycle is None:
        return RevisionState.NONE
    if not cycle.reworked:
        # The depth had no revision allowance left, so nothing will replace it.
        return RevisionState.ABANDONED
    superseded = set(record.superseded_item_ids)
    replacements = [
        item
        for item in record.epistemic_items[cycle.items_before :]
        if isinstance(item, ExploratoryItem)
        and item.exploratory_type is ExploratoryType.HYPOTHESIS
        and item.id not in superseded
    ]
    if not replacements:
        return RevisionState.PENDING
    reviewed = {challenge.target_id for challenge in record.skeptical_challenges}
    if all(replacement.id in reviewed for replacement in replacements):
        return RevisionState.REVIEWED
    return RevisionState.SYNTHESIZED


# Least-advanced first: an aggregate must not report the best case.
_REVISION_ORDER = (
    RevisionState.ABANDONED,
    RevisionState.PENDING,
    RevisionState.SYNTHESIZED,
    RevisionState.REVIEWED,
)


def revision_state(record: InvestigationRecord) -> RevisionState:
    """Summarize every retirement by its least advanced outcome."""

    states = [replacement_state(record, item_id) for item_id in record.superseded_item_ids]
    states = [state for state in states if state is not RevisionState.NONE]
    if not states:
        return RevisionState.NONE
    return min(states, key=_REVISION_ORDER.index)


CHALLENGE_LABELS = {
    ChallengeDisposition.RETAIN: "Retained",
    ChallengeDisposition.REVISE: "Revision requested",
    ChallengeDisposition.REJECT: "Rejected by the reviewer",
}

_METADATA_HEADER = "<!-- forge-record:begin v1 -->\n```json\n"
_METADATA_FOOTER = "\n```\n<!-- forge-record:end -->\n"
_MAX_RECORD_BYTES = 10 * 1024 * 1024
_INVESTIGATION_ID_ADAPTER = TypeAdapter(InvestigationId)


class RecordFormatError(ValueError):
    """A canonical record is missing, unsupported, or invalid."""


class MarkdownInvestigationRepository:
    """Store complete investigations as atomic canonical Markdown files."""

    def __init__(self, root: Path, *, max_record_bytes: int = _MAX_RECORD_BYTES) -> None:
        if max_record_bytes < 1:
            raise ValueError("max_record_bytes must be positive")
        self.root = root
        self.max_record_bytes = max_record_bytes

    def save(self, record: InvestigationRecord) -> Path:
        """Atomically replace a record only after fully rendering it."""

        try:
            validated_record = InvestigationRecord.model_validate(record.model_dump(mode="python"))
        except ValidationError:
            raise RecordFormatError("invalid investigation record") from None
        rendered_bytes = render_record(validated_record).encode("utf-8")
        if len(rendered_bytes) > self.max_record_bytes:
            raise RecordFormatError("investigation record exceeds the configured size limit")

        self.root.mkdir(parents=True, exist_ok=True)
        target = self._target(validated_record.id)
        _reject_symbolic_link(target)
        temporary_path: Path | None = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.root,
                prefix=f".{validated_record.id}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(rendered_bytes)
                temporary.flush()
                os.fsync(temporary.fileno())
            os.replace(temporary_path, target)
            _sync_directory(self.root)
        except Exception:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise

        return target

    def load(self, investigation_id: str) -> InvestigationRecord:
        """Load and validate the complete machine-readable record boundary."""

        target = self._target(investigation_id)
        _reject_symbolic_link(target)
        with target.open("rb") as record_file:
            record_bytes = record_file.read(self.max_record_bytes + 1)
        if len(record_bytes) > self.max_record_bytes:
            raise RecordFormatError("investigation record exceeds the configured size limit")
        try:
            text = record_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise RecordFormatError("investigation record is not valid UTF-8") from None
        return parse_record(text)

    def exists(self, investigation_id: str) -> bool:
        """Return whether a canonical record exists for a validated identifier."""

        target = self._target(investigation_id)
        _reject_symbolic_link(target)
        return target.is_file()

    def list_records(self) -> tuple[InvestigationRecord, ...]:
        """Load every readable canonical record in deterministic identifier order.

        One malformed file used to abort the whole listing, taking every healthy
        record with it. Unreadable files are reported separately instead.
        """

        records, _ = self.list_records_with_failures()
        return records

    def list_records_with_failures(
        self,
    ) -> tuple[tuple[InvestigationRecord, ...], tuple[str, ...]]:
        """Return readable records plus the identifiers that could not be read."""

        if not self.root.exists():
            return (), ()
        records = []
        failures = []
        for path in sorted(self.root.glob("inv_*.md")):
            try:
                if path.is_symlink():
                    raise RecordFormatError("canonical record cannot be a symbolic link")
                records.append(self.load(path.stem))
            except (RecordFormatError, OSError):
                failures.append(path.stem)
        return tuple(records), tuple(failures)

    def _target(self, investigation_id: str) -> Path:
        try:
            safe_id = _INVESTIGATION_ID_ADAPTER.validate_python(investigation_id)
        except ValidationError:
            raise RecordFormatError("invalid investigation identifier") from None
        return self.root / f"{safe_id}.md"


def progress_summary(record: InvestigationRecord) -> str:
    """State plainly where this investigation actually stands."""

    if record.workflow.stage is WorkflowStage.COMPLETED:
        return "Completed"
    if record.workflow.status is WorkflowStatus.PAUSED:
        return f"Paused at {record.workflow.stage.value.replace('_', ' ')}"
    return f"In progress at {record.workflow.stage.value.replace('_', ' ')}"


def key_findings(record: InvestigationRecord) -> tuple[str, ...]:
    """Summarize what this investigation concluded, in plain unescaped text."""

    lines: list[str] = []
    if record.execution_mode is ExecutionMode.PREVIEW and record.epistemic_items:
        lines.append(
            "Preview run: the content below was produced by local synthetic specialists, "
            "not by a model, and is not a finding."
        )
    if record.selected_focus:
        lines.append(f"Focus: {record.selected_focus}")
    lines.extend(
        f"Hypothesis ({item.uncertainty.level.value} confidence): {item.statement}"
        for item in record.active_hypotheses[-3:]
    )
    active_ids = {item.id for item in record.active_epistemic_items}
    # A recommendation to revise is not a revision. Only report challenges whose
    # target is still standing, and say that the rework did not happen.
    outstanding = [
        challenge
        for challenge in record.skeptical_challenges
        if challenge.disposition is not ChallengeDisposition.RETAIN
        and challenge.target_id in active_ids
    ]
    if outstanding:
        lines.append(
            f"Unaddressed objection ({CHALLENGE_LABELS[outstanding[-1].disposition].lower()}, "
            f"no revision was performed): {outstanding[-1].challenge}"
        )
    state = revision_state(record)
    if state is not RevisionState.NONE:
        lines.append(
            f"Retired after review: {len(record.superseded_item_ids)} item(s) withdrawn from "
            f"use — {state.value}."
        )
    if record.selected_action is not None:
        lines.append(
            f"{record.action_status.value.title()} action: {record.selected_action.statement}"
        )
    experiment_results = [
        item
        for item in record.active_epistemic_items
        if isinstance(item, Evidence) and item.details.evidence_type == "experiment_result"
    ]
    lines.extend(
        f"Recorded result ({item.id}): {item.statement}" for item in experiment_results[-3:]
    )
    if record.unresolved_questions:
        lines.append(f"Open questions: {len(record.unresolved_questions)} recorded below.")
    return tuple(lines)


def render_record(record: InvestigationRecord) -> str:
    """Render a readable report followed by the lossless versioned record."""

    groups = group_epistemic_items(record.epistemic_items)
    superseded = frozenset(record.superseded_item_ids)
    findings = [f"- {_markdown_text(line)}" for line in key_findings(record)] or [
        "- Nothing to summarize yet; the investigation has not reached synthesis."
    ]

    lines = [
        f"# Investigation: {_markdown_text(record.seed)}",
        "",
        "## Findings",
        "",
        *findings,
        "",
        "## Overview",
        "",
        f"- **ID:** {_markdown_text(record.id)}",
        f"- **Progress:** {progress_summary(record)}",
        f"- **Stage:** {record.workflow.stage.value}",
        f"- **Status:** {record.workflow.status.value}",
        f"- **Execution mode:** {record.execution_mode.value}",
        f"- **Revision cycles performed:** {record.skeptical_revision_cycles}",
        f"- **Depth:** {record.workflow.depth.value}",
        f"- **Created:** {record.workflow.created_at.isoformat()}",
        f"- **Updated:** {record.workflow.updated_at.isoformat()}",
        f"- **Selected focus:** {_markdown_text(record.selected_focus or 'Not selected yet')}",
        "- **Prior investigations:** " + (", ".join(record.prior_investigation_ids) or "None"),
        "",
        "## Local source references",
        "",
        *_source_lines(record),
        "",
        "## Premises",
        "",
        *_epistemic_lines(groups.premises, superseded),
        "",
        "## Evidence",
        "",
        *_epistemic_lines(groups.evidence, superseded),
        "",
        "## Derived claims",
        "",
        *_epistemic_lines(groups.claims, superseded),
        "",
        "## Connections and hypotheses",
        "",
        *_epistemic_lines(groups.exploratory, superseded),
        "",
        "## Skeptical challenges",
        "",
        *_challenge_lines(record),
        "",
        "## Selected action",
        "",
        *_action_lines(record),
        "",
        "## Unresolved questions",
        "",
        *(_bullet_lines(record.unresolved_questions)),
        "",
        "## Decisions",
        "",
        *_decision_lines(record),
        "",
        "## Workflow history",
        "",
        *_history_lines(record),
        "",
        "## Machine-readable record",
        "",
        "This versioned block is the canonical data used to resume and rebuild indexes.",
        "",
        "Only this block is read back. Editing the prose above changes nothing and is",
        "overwritten the next time the record is saved.",
        "",
        _METADATA_HEADER.rstrip("\n"),
        record.model_dump_json(indent=2),
        _METADATA_FOOTER.rstrip("\n"),
        "",
    ]
    return "\n".join(lines)


def parse_record(text: str) -> InvestigationRecord:
    """Extract and validate the final anchored canonical metadata block."""

    if not text.endswith(_METADATA_FOOTER):
        raise RecordFormatError("canonical metadata block is missing or unsupported")
    header_index = text.rfind(_METADATA_HEADER)
    if header_index < 0:
        raise RecordFormatError("canonical metadata block is missing or unsupported")
    json_start = header_index + len(_METADATA_HEADER)
    json_end = len(text) - len(_METADATA_FOOTER)
    try:
        return InvestigationRecord.model_validate_json(text[json_start:json_end])
    except ValidationError:
        raise RecordFormatError("canonical metadata block is invalid") from None


def _epistemic_lines(
    items: Iterable[EpistemicItem],
    superseded: frozenset[str] = frozenset(),
) -> list[str]:
    lines: list[str] = []
    for item in items:
        subtype = ""
        if isinstance(item, Evidence):
            subtype = f" / {item.details.evidence_type}"
        elif isinstance(item, ExploratoryItem):
            subtype = f" / {item.exploratory_type.value}"
        retired = " _(retired by review)_" if item.id in superseded else ""
        lines.extend(
            (
                f"- **{_markdown_text(item.id)}** `{item.category}{subtype}`{retired} — "
                f"{_markdown_text(item.statement)}",
                f"  - Confidence: {item.uncertainty.level.value} — "
                f"{_markdown_text(item.uncertainty.rationale)}",
            )
        )
        if isinstance(item, Evidence):
            lines.append(f"  - Verification: {VERIFICATION_LABELS[item.verification]}")
            lines.extend(_provenance_lines(item.provenance.origin, item.provenance.locator))
            for field_name, value in item.details.model_dump(mode="json").items():
                if field_name != "evidence_type" and value is not None:
                    label = field_name.replace("_", " ").title()
                    if (
                        field_name == "span"
                        and isinstance(item.details, PrimarySourceDetails)
                        and item.details.span is not None
                    ):
                        rendered_value = format_source_span(item.details.span)
                    else:
                        rendered_value = str(value)
                    lines.append(f"  - {label}: {_markdown_text(rendered_value)}")
        elif isinstance(item, Premise):
            lines.append(f"  - Origin: {_markdown_text(item.origin)}")
        if isinstance(item, DerivedClaim):
            lines.extend(_provenance_lines(item.provenance.origin, item.provenance.locator))
            lines.append(f"  - Dependencies: {', '.join(item.dependencies)}")
            lines.append(f"  - Derivation: {_markdown_text(item.derivation)}")
        elif isinstance(item, ExploratoryItem):
            lines.extend(_provenance_lines(item.provenance.origin, item.provenance.locator))
            if item.based_on:
                lines.append(f"  - Based on: {', '.join(item.based_on)}")
        if item.links:
            rendered_links = ", ".join(
                f"{link.kind.value} "
                f"{f'{link.target_investigation_id}/' if link.target_investigation_id else ''}"
                f"{link.target_id}"
                # A reference into another record is not resolved here, so it is
                # never presented as established support.
                + (" (external, unresolved)" if link.target_investigation_id else "")
                for link in item.links
            )
            lines.append(f"  - Relationships: {_markdown_text(rendered_links)}")
    return lines or ["- None recorded."]


def _source_lines(record: InvestigationRecord) -> list[str]:
    if not record.source_references:
        return ["- None recorded."]
    return [
        "- **Transmission approved:** " + ("yes" if record.source_transmission_approved else "no"),
        *[
            f"- **Path:** {_markdown_text(source.path)} — **SHA-256:** {source.sha256}"
            + (f" — **Location:** {_markdown_text(source.locator)}" if source.locator else "")
            for source in record.source_references
        ],
    ]


def _challenge_lines(record: InvestigationRecord) -> list[str]:
    if not record.skeptical_challenges:
        return ["- None recorded."]
    superseded = frozenset(record.superseded_item_ids)
    return [
        f"- **{CHALLENGE_LABELS[challenge.disposition]} — {challenge.target_id}"
        + (
            f" (retired from use; {replacement_state(record, challenge.target_id).value})"
            if challenge.target_id in superseded
            else " (still standing; no revision was performed)"
        )
        + f":** {_markdown_text(challenge.challenge)} — {_markdown_text(challenge.rationale)}"
        for challenge in record.skeptical_challenges
    ]


def _action_lines(record: InvestigationRecord) -> list[str]:
    action = record.selected_action
    if action is None:
        return ["- None selected."]
    lines = [
        f"- **Action:** {_markdown_text(action.statement)}",
        f"- **Decision:** {record.action_status.value}",
        f"- **Authored by:** {action.authored_by}",
        "- **Tests hypotheses:** " + (", ".join(action.hypothesis_ids) or "None recorded"),
    ]
    if action.procedure is not None:
        lines.append(f"- **Procedure:** {_markdown_text(action.procedure)}")
    lines.extend(
        [
            f"- **Expected:** {_markdown_text(action.expected_observation)}",
            f"- **Disconfirming:** {_markdown_text(action.disconfirming_observation)}",
            f"- **Cost:** {_markdown_text(action.cost)}",
            f"- **Risk:** {_markdown_text(action.risk)}",
            f"- **Stop when:** {_markdown_text(action.stopping_condition)}",
        ]
    )
    if action.reproducibility_needs is not None:
        lines.append(f"- **Reproducibility:** {_markdown_text(action.reproducibility_needs)}")
    return lines


def _decision_lines(record: InvestigationRecord) -> list[str]:
    if not record.decisions:
        return ["- None recorded."]
    lines = []
    for attempt in record.decisions:
        if attempt.selection is not None:
            answer = attempt.custom_answer or attempt.selection.label
            lines.append(
                f"- **{attempt.prompt.kind.value}: {attempt.selection.letter.value}** — "
                f"{_markdown_text(answer)}"
            )
        else:
            lines.append(
                f"- **{attempt.prompt.kind.value}: invalid** — {_markdown_text(attempt.error)}"
            )
    return lines


def _history_lines(record: InvestigationRecord) -> list[str]:
    if not record.workflow.history:
        return ["- No state changes recorded."]
    return [
        f"- {event.occurred_at.isoformat()} — {event.kind.value}: "
        f"{event.from_stage.value} → {event.to_stage.value}"
        for event in record.workflow.history
    ]


def _bullet_lines(values: Iterable[str]) -> list[str]:
    lines = [f"- {_markdown_text(value)}" for value in values]
    return lines or ["- None recorded."]


def _markdown_text(value: str | None) -> str:
    escaped = html.escape(value or "", quote=False)
    for character in ("\\", "`", "[", "]", "(", ")"):
        escaped = escaped.replace(character, f"\\{character}")
    return escaped.replace("\n", "\n    ")


def _provenance_lines(origin: str, locator: str | None) -> list[str]:
    location = f" — {_markdown_text(locator)}" if locator else ""
    return [f"  - Provenance: {_markdown_text(origin)}{location}"]


def _sync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _reject_symbolic_link(path: Path) -> None:
    if path.is_symlink():
        raise RecordFormatError("canonical record cannot be a symbolic link")


__all__ = [
    "CHALLENGE_LABELS",
    "VERIFICATION_LABELS",
    "RevisionState",
    "replacement_state",
    "revision_state",
    "MarkdownInvestigationRepository",
    "RecordFormatError",
    "key_findings",
    "progress_summary",
    "parse_record",
    "render_record",
]
