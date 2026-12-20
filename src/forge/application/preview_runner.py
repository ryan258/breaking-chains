"""Deterministic typed specialist contributions for local preview runs."""

from pathlib import Path

from forge.application.orchestrator import SpecialistContribution, checkpoint_decision_prompt
from forge.application.source_ingestion import (
    SourceImportError,
    import_local_source,
    resolve_source_span,
)
from forge.domain.epistemics import (
    Confidence,
    ConfidenceLevel,
    EpistemicItem,
    Evidence,
    EvidenceVerification,
    ExploratoryItem,
    ExploratoryType,
    Premise,
    PrimarySourceDetails,
    Provenance,
    format_source_span,
)
from forge.domain.investigation import DEPTH_POLICIES, WorkflowStage
from forge.domain.model_calls import ModelRole
from forge.persistence.metadata import (
    ActionProposal,
    ChallengeDisposition,
    InvestigationRecord,
    SkepticalChallenge,
)

_PREVIEW_NOTE = "Synthetic preview output. No model produced it and it is not a finding."


def _latest(record: InvestigationRecord, predicate) -> EpistemicItem | None:
    return next((item for item in reversed(record.active_epistemic_items) if predicate(item)), None)


class DeterministicSpecialistRunner:
    """Local stand-in specialists. Every item it writes is labelled as synthetic."""

    def __init__(self) -> None:
        self.calls: list[ModelRole] = []

    async def run(
        self,
        role: ModelRole,
        record: InvestigationRecord,
    ) -> SpecialistContribution:
        self.calls.append(role)
        cycle = record.skeptical_revision_cycles
        confidence = Confidence(
            level=ConfidenceLevel.MEDIUM,
            rationale="Synthetic preview output requiring verification before any use.",
        )
        if role is ModelRole.LEAD:
            return SpecialistContribution(
                decision_prompt=checkpoint_decision_prompt(record, WorkflowStage.FOCUS_CHECKPOINT)
            )
        if role is ModelRole.RESEARCHER:
            source_evidence = _anchored_preview_evidence(record, cycle=cycle, confidence=confidence)
            return SpecialistContribution(
                epistemic_items=(
                    Premise(
                        id=f"epi_constraint_premise_{cycle}",
                        statement=(
                            "The relevant system operates under at least one binding constraint."
                        ),
                        uncertainty=confidence,
                        origin="First-principles decomposition",
                        notes=_PREVIEW_NOTE,
                    ),
                    # The seed is a question the user asked, not something anyone
                    # observed; calling it evidence would manufacture provenance.
                    Premise(
                        id=f"epi_seed_statement_{cycle}",
                        statement=record.seed,
                        uncertainty=confidence,
                        origin="User-provided investigation seed",
                        notes=_PREVIEW_NOTE,
                    ),
                    *source_evidence,
                )
            )
        if role is ModelRole.CONNECTION_FINDER:
            # Base the connection on whatever this record actually holds; fixed
            # ids only work on records this runner also seeded.
            basis = tuple(
                item.id
                for item in record.active_epistemic_items
                if not isinstance(item, ExploratoryItem)
            )[-2:]
            if not basis:
                raise ValueError("deterministic connections require a saved premise or evidence")
            return SpecialistContribution(
                epistemic_items=(
                    ExploratoryItem(
                        id=f"epi_constraint_connection_{cycle}",
                        statement=(
                            "Binding constraints may reveal analogous behavior across domains."
                        ),
                        uncertainty=confidence,
                        provenance=Provenance(origin="Deterministic Connection Finder (preview)"),
                        exploratory_type=ExploratoryType.CONNECTION,
                        based_on=basis,
                        notes=_PREVIEW_NOTE,
                    ),
                )
            )
        if role is ModelRole.SYNTHESIZER:
            connection = _latest(
                record,
                lambda item: (
                    isinstance(item, ExploratoryItem)
                    and item.exploratory_type is ExploratoryType.CONNECTION
                ),
            )
            if connection is None:
                raise ValueError("deterministic synthesis requires a saved connection")
            return SpecialistContribution(
                epistemic_items=(
                    ExploratoryItem(
                        id=f"epi_constraint_hypothesis_{cycle}",
                        statement=(
                            "The same constraint pattern predicts a testable cross-domain effect."
                        ),
                        uncertainty=confidence,
                        provenance=Provenance(origin="Deterministic Synthesizer (preview)"),
                        exploratory_type=ExploratoryType.HYPOTHESIS,
                        based_on=(connection.id,),
                        notes=_PREVIEW_NOTE,
                    ),
                )
            )
        if role is ModelRole.SKEPTIC:
            hypotheses = record.active_hypotheses
            if not hypotheses:
                raise ValueError("deterministic skepticism requires a saved hypothesis")
            # Every hypothesis needs exactly one disposition. Asking for rework
            # the depth cannot afford would retire the only hypothesis and leave
            # the preview with no action, so mirror the configured allowance.
            allowance = DEPTH_POLICIES[record.workflow.depth].max_skeptical_revisions
            disposition = (
                ChallengeDisposition.REVISE if cycle < allowance else ChallengeDisposition.RETAIN
            )
            return SpecialistContribution(
                skeptical_challenges=tuple(
                    SkepticalChallenge(
                        target_id=hypothesis.id,
                        challenge=(
                            "The proposed analogy may preserve language but not causal structure."
                        ),
                        disposition=disposition,
                        rationale="Retain only predictions that can be independently tested.",
                    )
                    for hypothesis in hypotheses
                )
            )
        if role is ModelRole.EXPERIMENT_DESIGNER:
            return SpecialistContribution(
                selected_action=ActionProposal(
                    statement="Compare the predicted effect in two constrained systems.",
                    expected_observation=(
                        "Both systems change in the predicted direction near the limit."
                    ),
                    disconfirming_observation="The systems diverge despite equivalent constraints.",
                    cost="One bounded comparison.",
                    risk="Low; conceptual overreach is the primary risk.",
                    stopping_condition=(
                        "Stop after one disconfirming comparison or two consistent results."
                    ),
                    procedure=(
                        "Choose two systems with the same binding constraint, vary that "
                        "constraint alone, and record both outcomes."
                    ),
                    reproducibility_needs="Record both systems, the constraint, and each outcome.",
                )
            )
        raise ValueError(f"unsupported deterministic specialist role: {role}")


def _anchored_preview_evidence(
    record: InvestigationRecord,
    *,
    cycle: int,
    confidence: Confidence,
) -> tuple[Evidence, ...]:
    if not record.source_transmission_approved or not record.source_references:
        return ()
    items: list[Evidence] = []
    for index, reference in enumerate(record.source_references, start=1):
        try:
            imported = import_local_source(Path(reference.path))
        except SourceImportError:
            continue
        if imported.reference.sha256 != reference.sha256:
            continue
        quote = next((line.strip() for line in imported.content.splitlines() if line.strip()), "")
        if not quote:
            continue
        quote = quote[:160]
        span = resolve_source_span(imported.content, quote)
        if span is None:
            continue
        items.append(
            Evidence(
                id=f"epi_source_span_{cycle}_{index}",
                statement=f'Primary source states: "{quote}"',
                uncertainty=confidence,
                provenance=Provenance(
                    origin=reference.path,
                    locator=format_source_span(span),
                ),
                details=PrimarySourceDetails(
                    source_reference=reference.path,
                    content_hash=reference.sha256,
                    quote=quote,
                    span=span,
                ),
                verification=EvidenceVerification.SOURCE_ANCHORED,
                notes=_PREVIEW_NOTE,
            )
        )
    return tuple(items)


__all__ = ["DeterministicSpecialistRunner"]
