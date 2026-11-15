"""Versioned, validated content stored in canonical investigation records."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from forge.application.decisions import ChoiceLetter, DecisionAttempt, DecisionKind, DecisionPrompt
from forge.domain.epistemics import (
    DerivedClaim,
    EpistemicItem,
    ExploratoryItem,
    ExploratoryType,
    NonEmptyText,
    OptionalText,
    dependency_edges,
    find_dependency_cycle,
)
from forge.domain.identifiers import EpistemicItemId, InvestigationId
from forge.domain.investigation import InvestigationWorkflow, WorkflowStage
from forge.gateways.model import ModelReceipt, ModelRole

Sha256Digest = Annotated[
    str,
    StringConstraints(to_lower=True, pattern=r"^[a-f0-9]{64}$"),
]


class MetadataModel(BaseModel):
    """Immutable strict value used in the canonical metadata block."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class LocalSourceReference(MetadataModel):
    """Inspectable local source identity without embedding its contents."""

    path: NonEmptyText
    sha256: Sha256Digest
    locator: OptionalText = None

    @field_validator("path", "locator")
    @classmethod
    def reject_control_characters(cls, value: str | None) -> str | None:
        if value is not None and any(character in value for character in ("\x00", "\n", "\r")):
            raise ValueError("source locations cannot contain control characters")
        return value


class ExecutionMode(StrEnum):
    """Which specialist implementation last produced content for a record."""

    LIVE = "live"
    PREVIEW = "preview"
    # Records written before execution mode was tracked, whose history does not
    # establish an origin. Guessing either way would mislabel real work.
    UNKNOWN = "unknown"


class ActionStatus(StrEnum):
    """What the user decided about the proposed action."""

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    DEFERRED = "deferred"
    REJECTED = "rejected"


class ApprovalBatch(MetadataModel):
    """One approved live batch, snapshotted so later settings cannot change it."""

    id: NonEmptyText
    receipts_at_start: int = Field(ge=0)
    max_calls: int = Field(ge=1)
    max_output_tokens_per_call: int = Field(ge=1)


class RevisionCycle(MetadataModel):
    """One skeptical verdict that retired work, and where its replacements begin.

    `items_before` is how many epistemic items the record already held when the
    retirement happened. Without it, a hypothesis that merely survived the same
    review is indistinguishable from one synthesized to replace a retired peer.
    """

    retired_item_ids: tuple[EpistemicItemId, ...] = Field(min_length=1)
    items_before: int = Field(ge=0)
    # Whether the depth still allowed sending the retirement back for rework.
    # A retirement with no affordable rework can never gain a replacement.
    reworked: bool


class PriorReference(MetadataModel):
    """One explicitly selected conclusion carried over from an earlier record.

    A conclusion without its origin, confidence, and review outcome is not a
    conclusion; it is a sentence. All three travel with it so a later
    investigation cannot mistake synthetic or unaccepted material for a finding.
    """

    investigation_id: InvestigationId
    item_id: OptionalText = None
    kind: NonEmptyText
    statement: NonEmptyText
    execution_mode: ExecutionMode = ExecutionMode.UNKNOWN
    confidence: OptionalText = None
    status: OptionalText = None


class ChallengeDisposition(StrEnum):
    """Outcome of a skeptical challenge."""

    RETAIN = "retain"
    REVISE = "revise"
    REJECT = "reject"


class SkepticalChallenge(MetadataModel):
    """A challenge and its explicit effect on an exploratory item."""

    target_id: EpistemicItemId
    challenge: NonEmptyText
    disposition: ChallengeDisposition
    rationale: NonEmptyText


class ActionProposal(MetadataModel):
    """The smallest informative test or practical next action."""

    statement: NonEmptyText
    # Application-owned: which surviving hypotheses this action is bound to, and
    # whether the statement is still the one the model wrote.
    hypothesis_ids: tuple[EpistemicItemId, ...] = ()
    authored_by: Literal["model", "user"] = "model"
    procedure: OptionalText = None
    expected_observation: NonEmptyText
    disconfirming_observation: NonEmptyText
    cost: NonEmptyText
    risk: NonEmptyText
    stopping_condition: NonEmptyText
    reproducibility_needs: OptionalText = None


class PendingModelAttempt(MetadataModel):
    """Durable uncertainty marker; never a fabricated provider receipt."""

    stage: WorkflowStage
    role: ModelRole
    approval_batch_id: OptionalText = None


class InvestigationRecord(MetadataModel):
    """Complete intellectual and workflow content for one investigation."""

    schema_version: Literal[1] = 1
    id: InvestigationId
    seed: NonEmptyText
    selected_focus: OptionalText = None
    workflow: InvestigationWorkflow
    epistemic_items: tuple[EpistemicItem, ...] = ()
    decisions: tuple[DecisionAttempt, ...] = ()
    pending_decision: DecisionPrompt | None = None
    source_references: tuple[LocalSourceReference, ...] = ()
    prior_investigation_ids: tuple[InvestigationId, ...] = ()
    source_transmission_approved: bool = False
    live_execution_approved: bool = False
    model_receipts: tuple[ModelReceipt, ...] = ()
    pending_model_attempt: PendingModelAttempt | None = None
    skeptical_challenges: tuple[SkepticalChallenge, ...] = ()
    skeptical_revision_cycles: int = Field(default=0, ge=0)
    # Items retired by an executed revision cycle. They stay in the record as
    # history but never support later claims or reach a model again.
    superseded_item_ids: tuple[EpistemicItemId, ...] = ()
    revision_cycles: tuple[RevisionCycle, ...] = ()
    selected_action: ActionProposal | None = None
    action_status: ActionStatus = ActionStatus.PROPOSED
    unresolved_questions: tuple[NonEmptyText, ...] = ()
    execution_mode: ExecutionMode = ExecutionMode.PREVIEW
    approval_batch: ApprovalBatch | None = None
    prior_references: tuple[PriorReference, ...] = ()

    @property
    def active_epistemic_items(self) -> tuple[EpistemicItem, ...]:
        """Items that may still support reasoning in this record."""

        superseded = set(self.superseded_item_ids)
        return tuple(item for item in self.epistemic_items if item.id not in superseded)

    @property
    def active_hypotheses(self) -> tuple[ExploratoryItem, ...]:
        """Hypotheses that have not been retired by a revision cycle."""

        return tuple(
            item
            for item in self.active_epistemic_items
            if isinstance(item, ExploratoryItem)
            and item.exploratory_type is ExploratoryType.HYPOTHESIS
        )

    @model_validator(mode="before")
    @classmethod
    def migrate_untracked_history(cls, data: object) -> object:
        """Infer fields added after a record was written, from its own history.

        Applying a new default to an old record rewrites history: a live
        investigation would start describing itself as synthetic. These fields
        are inferred from recorded receipts and decisions instead, and stay
        unknown where the history cannot settle it.
        """

        if not isinstance(data, dict) or "workflow" not in data:
            return data
        if "execution_mode" in data and not (
            "action_status" not in data and data.get("selected_action") is not None
        ):
            return data
        migrated = dict(data)  # never mutate the caller's payload
        if "execution_mode" not in migrated:
            if migrated.get("model_receipts"):
                migrated["execution_mode"] = ExecutionMode.LIVE
            elif migrated.get("live_execution_approved"):
                # Approved, but nothing ran: the origin is genuinely unsettled.
                migrated["execution_mode"] = ExecutionMode.UNKNOWN
            else:
                migrated["execution_mode"] = ExecutionMode.PREVIEW
        if "action_status" not in migrated and migrated.get("selected_action") is not None:
            migrated["action_status"] = _recorded_action_status(migrated.get("decisions") or ())
        return migrated

    @model_validator(mode="after")
    def validate_canonical_record(self) -> "InvestigationRecord":
        expected_decision = {
            WorkflowStage.SOURCE_CONSENT: DecisionKind.SOURCE_CONSENT,
            WorkflowStage.FOCUS_CHECKPOINT: DecisionKind.FOCUS_CHECKPOINT,
            WorkflowStage.EVIDENCE_CHECKPOINT: DecisionKind.EVIDENCE_CHECKPOINT,
            WorkflowStage.ACTION_CHECKPOINT: DecisionKind.ACTION_CHECKPOINT,
        }.get(self.workflow.stage)
        if (
            self.pending_decision is not None
            and self.pending_decision.kind
            not in {DecisionKind.RECOVERY, DecisionKind.BUDGET_EXHAUSTED}
            and self.pending_decision.kind is not expected_decision
        ):
            raise ValueError("pending decision does not match the current workflow stage")
        if self.source_transmission_approved:
            recorded_approval = any(
                decision.prompt.kind is DecisionKind.SOURCE_CONSENT
                and decision.selection is not None
                and decision.selection.letter is ChoiceLetter.A
                for decision in self.decisions
            )
            if not self.source_references or not recorded_approval:
                raise ValueError("source transmission requires a recorded A approval")
        if self.live_execution_approved:
            recorded_live_approval = any(
                decision.prompt.kind is DecisionKind.LIVE_CONFIRMATION
                and decision.selection is not None
                and decision.selection.letter is ChoiceLetter.A
                for decision in self.decisions
            )
            if not recorded_live_approval:
                raise ValueError("live execution requires a recorded A approval")
        if self.pending_model_attempt is not None:
            if not self.live_execution_approved:
                raise ValueError("a pending model attempt requires approved live execution")
            if self.pending_model_attempt.stage is not self.workflow.stage:
                raise ValueError("a pending model attempt must match the saved workflow stage")
        if self.model_receipts and not self.live_execution_approved:
            raise ValueError("model receipts require approved live execution")
        item_ids = tuple(item.id for item in self.epistemic_items)
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("epistemic item identifiers must be unique within a record")
        item_id_set = set(item_ids)
        for item in self.epistemic_items:
            for link in item.links:
                target_investigation_id = link.target_investigation_id or self.id
                if target_investigation_id == self.id and link.target_id == item.id:
                    raise ValueError("an epistemic item cannot link to itself")
                if target_investigation_id == self.id and link.target_id not in item_id_set:
                    raise ValueError("relationship references an unknown local epistemic item")
            local_references: tuple[EpistemicItemId, ...] = ()
            if isinstance(item, DerivedClaim):
                local_references = item.dependencies
            elif isinstance(item, ExploratoryItem):
                local_references = item.based_on
            if not set(local_references).issubset(item_id_set):
                raise ValueError("item references an unknown local epistemic item")
        if cycle := find_dependency_cycle(self.epistemic_items):
            raise ValueError(f"derivation graph contains a cycle: {' -> '.join(cycle)}")
        challenge_targets = {challenge.target_id for challenge in self.skeptical_challenges}
        if not challenge_targets.issubset(item_ids):
            raise ValueError("skeptical challenges must target an item in the record")
        if not set(self.superseded_item_ids).issubset(item_id_set):
            raise ValueError("superseded identifiers must name an item in the record")
        if len(self.superseded_item_ids) != len(set(self.superseded_item_ids)):
            raise ValueError("superseded identifiers must be unique")
        superseded = set(self.superseded_item_ids)
        for item in self.epistemic_items:
            if item.id in superseded:
                continue
            if superseded.intersection(dependency_edges(item)):
                raise ValueError("an active item cannot depend on a superseded item")
        if self.selected_action is not None and not set(
            self.selected_action.hypothesis_ids
        ).issubset(item_id_set - superseded):
            raise ValueError("an action must be bound to surviving hypotheses")
        if self.approval_batch is not None and self.approval_batch.receipts_at_start > len(
            self.model_receipts
        ):
            raise ValueError("an approval batch cannot start after the receipts it counts")
        for cycle in self.revision_cycles:
            if not set(cycle.retired_item_ids).issubset(superseded):
                raise ValueError("a revision cycle must retire items the record marks superseded")
            if cycle.items_before > len(self.epistemic_items):
                raise ValueError("a revision cycle cannot begin after the items it precedes")
        return self


def _recorded_action_status(decisions: object) -> str:
    """Read the action outcome out of the decision the user actually answered."""

    letters = {
        ChoiceLetter.A: ActionStatus.ACCEPTED,
        ChoiceLetter.B: ActionStatus.DEFERRED,
        ChoiceLetter.C: ActionStatus.REJECTED,
        ChoiceLetter.D: ActionStatus.PROPOSED,
        ChoiceLetter.E: ActionStatus.ACCEPTED,
    }
    status = ActionStatus.PROPOSED
    for decision in decisions if isinstance(decisions, list | tuple) else ():
        attempt = (
            DecisionAttempt.model_validate(decision) if isinstance(decision, dict) else decision
        )
        if (
            isinstance(attempt, DecisionAttempt)
            and attempt.prompt.kind is DecisionKind.ACTION_CHECKPOINT
            and attempt.selection is not None
        ):
            status = letters[attempt.selection.letter]
    return status


__all__ = [
    "ActionProposal",
    "ActionStatus",
    "ApprovalBatch",
    "ChallengeDisposition",
    "ExecutionMode",
    "InvestigationId",
    "InvestigationRecord",
    "LocalSourceReference",
    "PriorReference",
    "RevisionCycle",
    "SkepticalChallenge",
]
