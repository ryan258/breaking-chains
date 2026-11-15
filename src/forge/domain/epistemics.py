"""Traceable epistemic categories and their validation rules."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

from forge.domain.identifiers import EpistemicItemId, InvestigationId, new_epistemic_item_id

NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] | None


class DomainModel(BaseModel):
    """Shared safe defaults for immutable domain values."""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_default=True)


class ConfidenceLevel(StrEnum):
    """Coarse uncertainty level paired with a required rationale."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class Confidence(DomainModel):
    """An uncertainty label that never changes epistemic category."""

    level: ConfidenceLevel
    rationale: NonEmptyText


class EvidenceVerification(StrEnum):
    """Whether an evidence item's provenance was checked against a real input."""

    UNVERIFIED = "unverified"
    SOURCE_ANCHORED = "source_anchored"
    USER_ATTESTED = "user_attested"


class Provenance(DomainModel):
    """Where an evidence item came from and where it can be inspected."""

    origin: NonEmptyText
    locator: OptionalText = None


class LinkKind(StrEnum):
    """Traceable relationships between epistemic items."""

    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    QUALIFIES = "qualifies"
    CONNECTS = "connects"


class EpistemicLink(DomainModel):
    """A typed relationship to another epistemic item."""

    kind: LinkKind
    target_id: EpistemicItemId
    target_investigation_id: InvestigationId | None = None


class DirectObservationDetails(DomainModel):
    """Required context for something directly perceived or recorded."""

    evidence_type: Literal["direct_observation"] = "direct_observation"
    observer: NonEmptyText
    conditions: NonEmptyText


class SourceSpan(DomainModel):
    """Verified character, byte, and 1-based line range in a UTF-8 primary source."""

    start_char: int = Field(ge=0)
    end_char: int = Field(gt=0)
    start_byte: int = Field(ge=0)
    end_byte: int = Field(gt=0)
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def validate_bounds(self) -> "SourceSpan":
        if self.end_char <= self.start_char:
            raise ValueError("source span end_char must exceed start_char")
        if self.end_byte <= self.start_byte:
            raise ValueError("source span end_byte must exceed start_byte")
        if self.end_line < self.start_line:
            raise ValueError("source span end_line cannot precede start_line")
        return self


def format_source_span(span: SourceSpan) -> str:
    """Format a verified source span for human-readable reports and review panels."""

    line_label = (
        f"line {span.start_line}"
        if span.start_line == span.end_line
        else f"lines {span.start_line}–{span.end_line}"
    )
    return (
        f"{line_label} "
        f"(chars {span.start_char}–{span.end_char}, bytes {span.start_byte}–{span.end_byte})"
    )


class PrimarySourceDetails(DomainModel):
    """Required context for an original document or first-hand record."""

    evidence_type: Literal["primary_source"] = "primary_source"
    source_reference: NonEmptyText
    content_hash: OptionalText = None
    quote: OptionalText = None
    span: SourceSpan | None = None


class MeasurementDetails(DomainModel):
    """Required context for a reproducible measurement."""

    evidence_type: Literal["measurement"] = "measurement"
    method: NonEmptyText
    unit: NonEmptyText
    conditions: NonEmptyText


class ExperimentResultDetails(DomainModel):
    """Required context for the outcome of an experiment."""

    evidence_type: Literal["experiment_result"] = "experiment_result"
    procedure: NonEmptyText
    reproducibility_notes: NonEmptyText


EvidenceDetails = Annotated[
    DirectObservationDetails | PrimarySourceDetails | MeasurementDetails | ExperimentResultDetails,
    Field(discriminator="evidence_type"),
]


class BaseEpistemicItem(DomainModel):
    """Fields shared by all epistemic categories."""

    id: EpistemicItemId = Field(default_factory=new_epistemic_item_id)
    statement: NonEmptyText
    uncertainty: Confidence
    links: tuple[EpistemicLink, ...] = ()
    notes: OptionalText = None

    @model_validator(mode="after")
    def validate_links(self) -> "BaseEpistemicItem":
        link_keys = tuple(
            (link.kind, link.target_investigation_id, link.target_id) for link in self.links
        )
        if any(
            link.target_id == self.id and link.target_investigation_id is None
            for link in self.links
        ):
            raise ValueError("epistemic items cannot link to themselves")
        if len(link_keys) != len(set(link_keys)):
            raise ValueError("epistemic links must be unique")
        return self


class Premise(BaseEpistemicItem):
    """An explicitly adopted assumption, definition, or axiom—not evidence."""

    category: Literal["premise"] = "premise"
    origin: NonEmptyText


class Evidence(BaseEpistemicItem):
    """An inspectable input with subtype-specific provenance requirements."""

    category: Literal["evidence"] = "evidence"
    provenance: Provenance
    details: EvidenceDetails
    # Application-owned: role parsers overwrite whatever a model claims here, so
    # a fabricated provenance structure can never present itself as checked.
    verification: EvidenceVerification = EvidenceVerification.UNVERIFIED


class DerivedClaim(BaseEpistemicItem):
    """A conclusion with an explicit derivation and dependency set."""

    category: Literal["derived_claim"] = "derived_claim"
    provenance: Provenance
    dependencies: tuple[EpistemicItemId, ...] = Field(min_length=1)
    derivation: NonEmptyText

    @model_validator(mode="after")
    def validate_dependencies(self) -> "DerivedClaim":
        if self.id in self.dependencies:
            raise ValueError("derived claims cannot depend on themselves")
        if len(self.dependencies) != len(set(self.dependencies)):
            raise ValueError("derived claim dependencies must be unique")
        return self


class ExploratoryType(StrEnum):
    """Kinds of ideas that must remain visibly non-evidentiary."""

    INTERPRETATION = "interpretation"
    SPECULATION = "speculation"
    CONNECTION = "connection"
    HYPOTHESIS = "hypothesis"
    MODEL_SUGGESTION = "model_suggestion"


class ExploratoryItem(BaseEpistemicItem):
    """An interpretation or possibility that has not become evidence."""

    category: Literal["exploratory_item"] = "exploratory_item"
    provenance: Provenance
    exploratory_type: ExploratoryType
    based_on: tuple[EpistemicItemId, ...] = ()


EpistemicItem = Annotated[
    Premise | Evidence | DerivedClaim | ExploratoryItem,
    Field(discriminator="category"),
]
_EPISTEMIC_ITEM_ADAPTER = TypeAdapter(EpistemicItem)


@dataclass(frozen=True, slots=True)
class EpistemicGroups:
    """Validated epistemic items partitioned by their durable category."""

    premises: tuple[Premise, ...]
    evidence: tuple[Evidence, ...]
    claims: tuple[DerivedClaim, ...]
    exploratory: tuple[ExploratoryItem, ...]


def group_epistemic_items(items: Iterable[EpistemicItem]) -> EpistemicGroups:
    """Partition validated items once for presentation and persistence consumers."""

    premises: list[Premise] = []
    evidence: list[Evidence] = []
    claims: list[DerivedClaim] = []
    exploratory: list[ExploratoryItem] = []
    for item in items:
        if isinstance(item, Premise):
            premises.append(item)
        elif isinstance(item, Evidence):
            evidence.append(item)
        elif isinstance(item, DerivedClaim):
            claims.append(item)
        else:
            exploratory.append(item)
    return EpistemicGroups(
        premises=tuple(premises),
        evidence=tuple(evidence),
        claims=tuple(claims),
        exploratory=tuple(exploratory),
    )


def dependency_edges(item: EpistemicItem) -> tuple[EpistemicItemId, ...]:
    """Return the local items this item claims to be derived from or based on."""

    if isinstance(item, DerivedClaim):
        return item.dependencies
    if isinstance(item, ExploratoryItem):
        return item.based_on
    return ()


def find_dependency_cycle(items: Iterable[EpistemicItem]) -> tuple[str, ...]:
    """Return one derivation cycle if the reference graph is not acyclic."""

    edges = {item.id: dependency_edges(item) for item in items}
    state: dict[str, int] = {}
    stack: list[str] = []

    def visit(node: str) -> tuple[str, ...]:
        if state.get(node) == 2:
            return ()
        if state.get(node) == 1:
            return tuple(stack[stack.index(node) :]) + (node,)
        state[node] = 1
        stack.append(node)
        for target in edges.get(node, ()):
            if target in edges and (cycle := visit(target)):
                return cycle
        stack.pop()
        state[node] = 2
        return ()

    for node in edges:
        if cycle := visit(node):
            return cycle
    return ()


def parse_epistemic_item(value: object) -> EpistemicItem:
    """Validate untrusted input at the domain boundary."""

    return _EPISTEMIC_ITEM_ADAPTER.validate_python(value)


__all__ = [
    "Confidence",
    "ConfidenceLevel",
    "DerivedClaim",
    "DirectObservationDetails",
    "EpistemicLink",
    "EpistemicItem",
    "EpistemicGroups",
    "Evidence",
    "EvidenceVerification",
    "ExperimentResultDetails",
    "ExploratoryItem",
    "ExploratoryType",
    "LinkKind",
    "MeasurementDetails",
    "Premise",
    "PrimarySourceDetails",
    "Provenance",
    "SourceSpan",
    "dependency_edges",
    "find_dependency_cycle",
    "format_source_span",
    "group_epistemic_items",
    "new_epistemic_item_id",
    "parse_epistemic_item",
]
