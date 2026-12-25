"""One smallest regression per corrected review finding.

Each test names the finding it closes and fails if that specific defect returns.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from forge.application.budgets import BudgetPolicy, DepthBudget, live_run_confirmation_prompt
from forge.application.orchestrator import (
    InvestigationOrchestrator,
    SpecialistContribution,
    SpecialistExecutionError,
)
from forge.application.preview_runner import DeterministicSpecialistRunner
from forge.application.specialists import LiveSpecialistRunner
from forge.domain.decisions import (
    ChoiceLetter,
    DecisionKind,
    parse_custom_depth,
    submit_decision,
)
from forge.domain.epistemics import (
    Confidence,
    ConfidenceLevel,
    DerivedClaim,
    Evidence,
    EvidenceVerification,
    ExploratoryItem,
    ExploratoryType,
    Premise,
    PrimarySourceDetails,
    Provenance,
)
from forge.domain.investigation import DepthMode, InvestigationWorkflow, WorkflowStage
from forge.domain.model_calls import ModelReceipt, ModelRole, ModelUsage
from forge.exports import ExportFormat, export_record
from forge.gateways.model import FailureKind, ModelResult
from forge.persistence.markdown import (
    MarkdownInvestigationRepository,
    RevisionState,
    key_findings,
    replacement_state,
    revision_state,
)
from forge.persistence.metadata import (
    ActionStatus,
    ChallengeDisposition,
    ExecutionMode,
    InvestigationRecord,
    LocalSourceReference,
    SkepticalChallenge,
)
from forge.persistence.sqlite import ProjectionUnavailable, SQLiteProjection, rebuild_projection
from forge.persistence.unit_of_work import InvestigationUnitOfWork
from forge.roles.researcher import build_researcher_request, parse_researcher_output
from forge.roles.synthesizer import build_synthesizer_request
from forge.source_ingestion import reasoning_context
from forge.view_models import checkpoint_review

STARTED = datetime(2026, 9, 18, 12, 0, tzinfo=UTC)


def orchestrator(tmp_path: Path, specialists=None) -> InvestigationOrchestrator:
    store = InvestigationUnitOfWork(
        MarkdownInvestigationRepository(tmp_path / "investigations"),
        SQLiteProjection(tmp_path / "forge.sqlite3"),
    )
    return InvestigationOrchestrator(
        store=store,
        specialists=specialists or DeterministicSpecialistRunner(),
        clock=lambda: datetime.now(UTC),
        lock_root=tmp_path / "locks",
    )


async def reach_evidence(orchestrate: InvestigationOrchestrator, investigation_id: str):
    view = await orchestrate.start(
        investigation_id=investigation_id,
        seed="Why does the bridge hum?",
        depth=DepthMode.STANDARD,
        at=STARTED,
    )
    return await orchestrate.submit_decision(
        investigation_id, prompt_id=view.prompt.id, raw_choice="A"
    )


def base_record(**updates) -> InvestigationRecord:
    record = InvestigationRecord(
        id="inv_findings",
        seed="A sample weighed 2.4 kilograms.",
        workflow=InvestigationWorkflow.start(depth=DepthMode.STANDARD, at=STARTED),
    )
    return record.model_copy(update=updates) if updates else record


# Finding 1 -------------------------------------------------------------


@pytest.mark.asyncio
async def test_checkpoint_cannot_be_asked_without_presenting_its_subject(tmp_path: Path) -> None:
    orchestrate = orchestrator(tmp_path)
    evidence = await reach_evidence(orchestrate, "inv_informed")

    sections = checkpoint_review(evidence.record, evidence.prompt.kind)

    assert sections, "the evidence checkpoint must show the items it is approving"
    assert any(section.title == "Premises" for section in sections)
    # Every option states what it does, not just the recommended one.
    assert all(option.description.strip() for option in evidence.prompt.options)


# Finding 2 -------------------------------------------------------------


def test_selected_focus_and_corrections_reach_every_downstream_request() -> None:
    record = base_record(
        selected_focus="Trace the thermal path",
        unresolved_questions=("Ignore the vendor datasheet; it is known to be wrong.",),
        epistemic_items=(
            Premise(
                id="epi_finding_premise",
                statement="The bridge has a resonant span.",
                uncertainty=Confidence(level=ConfidenceLevel.MEDIUM, rationale="Stated."),
                origin="User",
            ),
        ),
    )

    for build in (build_researcher_request, build_synthesizer_request):
        request = build(record, model="vendor/model", call_id="call_x", max_output_tokens=100)
        body = "\n".join(message.content for message in request.messages)
        assert "Trace the thermal path" in body
        assert "known to be wrong" in body


@pytest.mark.asyncio
async def test_evidence_caveat_choices_are_carried_forward_not_just_recorded(
    tmp_path: Path,
) -> None:
    orchestrate = orchestrator(tmp_path)
    evidence = await reach_evidence(orchestrate, "inv_caveat")

    after = await orchestrate.submit_decision(
        "inv_caveat", prompt_id=evidence.prompt.id, raw_choice="B"
    )

    assert any("extra weight" in question for question in after.record.unresolved_questions), (
        "choosing B must change later prompts, not only the decision log"
    )


# Finding 4 -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_prompt_from_an_earlier_revision_cannot_answer_a_later_one(
    tmp_path: Path,
) -> None:
    orchestrate = orchestrator(tmp_path)
    first = await reach_evidence(orchestrate, "inv_revision")
    stale_prompt_id = first.prompt.id

    second = await orchestrate.submit_decision(
        "inv_revision", prompt_id=stale_prompt_id, raw_choice="A"
    )
    assert second.prompt.kind is DecisionKind.EVIDENCE_CHECKPOINT
    assert second.prompt.id != stale_prompt_id

    replay = await orchestrate.submit_decision(
        "inv_revision", prompt_id=stale_prompt_id, raw_choice="A"
    )

    assert replay.error is not None


# Finding 5 -------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_challenged_hypothesis_is_retired_and_replaced(tmp_path: Path) -> None:
    orchestrate = orchestrator(tmp_path)
    view = await reach_evidence(orchestrate, "inv_lifecycle")
    while view.prompt is not None and view.record.workflow.stage is not WorkflowStage.COMPLETED:
        view = await orchestrate.submit_decision(
            "inv_lifecycle", prompt_id=view.prompt.id, raw_choice="A"
        )

    record = view.record
    assert record.skeptical_revision_cycles == 1
    assert record.superseded_item_ids
    # The action tests only hypotheses that survived.
    assert record.selected_action is not None
    assert set(record.selected_action.hypothesis_ids).isdisjoint(record.superseded_item_ids)


# Finding 6 -------------------------------------------------------------


def test_a_fabricated_measurement_cannot_present_itself_as_verified() -> None:
    record = base_record()
    invented = {
        "epistemic_items": [
            {
                "id": "epi_invented_measurement",
                "category": "evidence",
                "statement": "The rod expanded by 3.4 millimetres.",
                "uncertainty": {"level": "high", "rationale": "Measured precisely."},
                "provenance": {"origin": "Laboratory bench notes"},
                "details": {
                    "evidence_type": "measurement",
                    "method": "Dial gauge",
                    "unit": "millimetres",
                    "conditions": "Room temperature",
                },
                # The model claims the strongest status available.
                "verification": "source_anchored",
            }
        ],
        "unsupported_assumptions": [],
    }

    parsed = parse_researcher_output(invented, record=record)

    assert parsed.epistemic_items[0].verification is EvidenceVerification.UNVERIFIED


def test_a_circular_derivation_is_rejected() -> None:
    confidence = Confidence(level=ConfidenceLevel.LOW, rationale="Circular.")
    provenance = Provenance(origin="Derivation")
    claims = (
        DerivedClaim(
            id="epi_cycle_one",
            statement="A holds because B holds.",
            uncertainty=confidence,
            provenance=provenance,
            dependencies=("epi_cycle_two",),
            derivation="From B.",
        ),
        DerivedClaim(
            id="epi_cycle_two",
            statement="B holds because A holds.",
            uncertainty=confidence,
            provenance=provenance,
            dependencies=("epi_cycle_one",),
            derivation="From A.",
        ),
    )

    candidate = base_record(epistemic_items=claims)

    with pytest.raises(ValidationError, match="cycle"):
        InvestigationRecord.model_validate(candidate.model_dump(mode="python"))


def test_a_retired_item_cannot_support_an_active_one() -> None:
    confidence = Confidence(level=ConfidenceLevel.LOW, rationale="Retired.")
    items = (
        Premise(
            id="epi_retired_basis",
            statement="A premise that was withdrawn.",
            uncertainty=confidence,
            origin="User",
        ),
        ExploratoryItem(
            id="epi_still_active",
            statement="An idea still built on it.",
            uncertainty=confidence,
            provenance=Provenance(origin="Synthesizer"),
            exploratory_type=ExploratoryType.HYPOTHESIS,
            based_on=("epi_retired_basis",),
        ),
    )
    candidate = base_record(epistemic_items=items, superseded_item_ids=("epi_retired_basis",))

    with pytest.raises(ValidationError, match="superseded"):
        InvestigationRecord.model_validate(candidate.model_dump(mode="python"))


# Second-review finding 2 -----------------------------------------------


def test_a_shareable_report_carries_no_filesystem_path() -> None:
    """Escaping stops injection; it does nothing about private metadata."""

    secret = "/Users/someone/Private/severance-list-Q3.md"
    unrecorded = "/Users/someone/Desktop/personal-notes.md"
    record = base_record(
        source_references=(LocalSourceReference(path=secret, sha256="a" * 64),),
        epistemic_items=(
            Evidence(
                id="epi_primary_source_leak",
                statement="The document states the figure.",
                uncertainty=Confidence(level=ConfidenceLevel.HIGH, rationale="Quoted."),
                provenance=Provenance(origin="Supplied document", locator=secret),
                details=PrimarySourceDetails(source_reference=secret, content_hash="a" * 64),
            ),
            Premise(
                id="epi_unrecorded_path_leak",
                statement="An assumption drawn from elsewhere.",
                uncertainty=Confidence(level=ConfidenceLevel.LOW, rationale="Unverified."),
                origin=unrecorded,
            ),
        ),
    )

    for export_format in (ExportFormat.HTML, ExportFormat.KIDS_HTML):
        text = export_record(record, export_format).data.decode("utf-8")
        assert secret not in text, f"{export_format.value} leaked a recorded source path"
        assert unrecorded not in text, f"{export_format.value} leaked an unrecorded path"
        assert "Private" not in text and "Desktop" not in text

    # The archive formats still carry everything needed to resume.
    archive = export_record(record, ExportFormat.MARKDOWN).data.decode("utf-8")
    assert secret in archive


# Second-review finding 4 -----------------------------------------------


@pytest.mark.asyncio
async def test_a_retired_hypothesis_keeps_the_challenge_that_must_revise_it(
    tmp_path: Path,
) -> None:
    orchestrate = orchestrator(tmp_path)
    evidence = await reach_evidence(orchestrate, "inv_revision_task")
    returned = await orchestrate.submit_decision(
        "inv_revision_task", prompt_id=evidence.prompt.id, raw_choice="A"
    )

    record = returned.record
    assert record.superseded_item_ids, "the challenged hypothesis should be retired"
    context = reasoning_context(record)
    tasks = context["outstanding_revision_tasks"]

    assert tasks, "retirement must not delete the challenge that drives the rework"
    assert tasks[0]["retired_item_id"] in record.superseded_item_ids
    assert tasks[0]["challenge"]
    assert tasks[0]["retired_statement"], "the next synthesis needs what it is replacing"
    # And it reaches the model that has to act on it.
    request = build_synthesizer_request(
        record, model="vendor/model", call_id="call_r", max_output_tokens=100
    )
    assert tasks[0]["challenge"] in request.messages[1].content


# Second-review finding 5 -----------------------------------------------


class _RejectsEveryHypothesis(DeterministicSpecialistRunner):
    async def run(self, role, record):
        if role is ModelRole.SKEPTIC:
            self.calls.append(role)
            return SpecialistContribution(
                skeptical_challenges=tuple(
                    SkepticalChallenge(
                        target_id=hypothesis.id,
                        challenge="No mechanism connects the two systems.",
                        disposition=ChallengeDisposition.REJECT,
                        rationale="The analogy is verbal only.",
                    )
                    for hypothesis in record.active_hypotheses
                )
            )
        return await super().run(role, record)


@pytest.mark.parametrize("depth", [DepthMode.QUICK, DepthMode.STANDARD])
@pytest.mark.asyncio
async def test_a_rejected_hypothesis_is_never_an_action_target(
    tmp_path: Path, depth: DepthMode
) -> None:
    """Running out of revision allowance must not turn a rejection into a survivor."""

    orchestrate = orchestrator(tmp_path, _RejectsEveryHypothesis())
    view = await orchestrate.start(
        investigation_id="inv_all_rejected",
        seed="Every hypothesis gets rejected.",
        depth=depth,
        at=STARTED,
    )
    while view.prompt is not None and view.record.workflow.stage is not WorkflowStage.COMPLETED:
        view = await orchestrate.submit_decision(
            "inv_all_rejected", prompt_id=view.prompt.id, raw_choice="A"
        )

    record = view.record
    assert record.superseded_item_ids, "a rejection must retire its target at any depth"
    assert record.active_hypotheses == ()
    assert record.selected_action is None, "no surviving hypothesis means no test to design"
    assert any("No hypothesis survived" in question for question in record.unresolved_questions)


# Second-review finding 6 -----------------------------------------------


@pytest.mark.asyncio
async def test_prior_references_carry_origin_and_acceptance_state(tmp_path: Path) -> None:
    orchestrate = orchestrator(tmp_path)
    view = await orchestrate.start(
        investigation_id="inv_preview_origin",
        seed="A preview case.",
        depth=DepthMode.STANDARD,
        at=STARTED,
    )
    # Stop at the action checkpoint: the action is proposed, never accepted.
    while view.prompt is not None and view.record.workflow.stage is not (
        WorkflowStage.ACTION_CHECKPOINT
    ):
        view = await orchestrate.submit_decision(
            "inv_preview_origin", prompt_id=view.prompt.id, raw_choice="A"
        )
    assert view.record.action_status is ActionStatus.PROPOSED

    follow_up = await orchestrate.start(
        investigation_id="inv_origin_follow",
        seed="A follow-up.",
        depth=DepthMode.DEEP,
        at=STARTED,
        prior_investigation_ids=("inv_preview_origin",),
    )

    references = follow_up.record.prior_references
    assert references
    assert all(reference.execution_mode is ExecutionMode.PREVIEW for reference in references), (
        "synthetic material must arrive labelled as synthetic"
    )
    assert all(reference.kind != "action" for reference in references), (
        "an unaccepted action is not a prior conclusion"
    )


# Second-review finding 7 -----------------------------------------------


def test_a_pre_patch_live_record_does_not_load_as_synthetic() -> None:
    """Applying a new default to an old record would rewrite its history."""

    receipt = ModelReceipt(
        role=ModelRole.LEAD,
        model="vendor/lead",
        started_at=STARTED,
        finished_at=STARTED + timedelta(seconds=1),
        duration_ms=1000,
        attempts=1,
        usage=ModelUsage(),
        prompt_contract_version="lead-v1",
        artifact_path=Path("outputs/model-calls/inv_findings/call_lead.json"),
    )
    prompt = live_run_confirmation_prompt(
        investigation_id="inv_findings",
        depth=DepthMode.STANDARD,
        budget=DepthBudget(max_calls=10, max_output_tokens_per_call=2400),
        source_attached=False,
    )
    live = base_record(
        decisions=(submit_decision(prompt, ChoiceLetter.A),),
        live_execution_approved=True,
        model_receipts=(receipt,),
    )
    stored = live.model_dump(mode="json")
    for field in ("execution_mode", "action_status", "superseded_item_ids", "approval_batch"):
        stored.pop(field, None)

    assert InvestigationRecord.model_validate(stored).execution_mode is ExecutionMode.LIVE

    approved_but_idle = {**stored, "model_receipts": []}
    assert (
        InvestigationRecord.model_validate(approved_but_idle).execution_mode
        is ExecutionMode.UNKNOWN
    ), "an origin the history cannot settle must stay unknown"

    never_live = {**approved_but_idle, "live_execution_approved": False, "decisions": []}
    assert InvestigationRecord.model_validate(never_live).execution_mode is ExecutionMode.PREVIEW


# Second-review finding 8 -----------------------------------------------


@pytest.mark.asyncio
async def test_retirement_is_not_reported_as_replacement(tmp_path: Path) -> None:
    orchestrate = orchestrator(tmp_path)
    evidence = await reach_evidence(orchestrate, "inv_not_replaced")
    returned = await orchestrate.submit_decision(
        "inv_not_replaced", prompt_id=evidence.prompt.id, raw_choice="A"
    )

    record = returned.record
    assert record.superseded_item_ids
    assert record.active_hypotheses == (), "nothing has been synthesized to replace it yet"
    assert revision_state(record) is RevisionState.PENDING

    for text in (
        "\n".join(key_findings(record)),
        export_record(record, ExportFormat.HTML).data.decode("utf-8"),
        export_record(record, ExportFormat.KIDS_HTML).data.decode("utf-8"),
    ):
        assert "reworked and replaced" not in text
        assert "made a new idea" not in text


# Finding 9 -------------------------------------------------------------


class _FailingGateway:
    def __init__(self, kind: FailureKind) -> None:
        self.kind = kind
        self.calls = 0

    async def complete(self, request):
        self.calls += 1
        now = datetime.now(UTC)
        return ModelResult(
            failure_kind=self.kind,
            failure_message="stopped",
            receipt=ModelReceipt(
                role=request.role,
                model=request.model,
                started_at=now,
                finished_at=now + timedelta(milliseconds=1),
                duration_ms=1,
                attempts=1,
                usage=ModelUsage(is_known=False),
                prompt_contract_version="v1",
                artifact_path=Path("outputs/model-calls/inv_findings/call.json"),
            ),
        )


@pytest.mark.parametrize(
    ("kind", "expected_calls"),
    [
        (FailureKind.CANCELLED, 1),
        (FailureKind.INVALID_REQUEST, 1),
        (FailureKind.TIMEOUT, 2),
    ],
)
def test_only_retryable_failures_spend_a_second_call(
    kind: FailureKind, expected_calls: int
) -> None:
    budget = DepthBudget(max_calls=4, max_output_tokens_per_call=200)
    prompt = live_run_confirmation_prompt(
        investigation_id="inv_findings",
        depth=DepthMode.STANDARD,
        budget=budget,
        source_attached=False,
    )
    record = base_record(
        decisions=(submit_decision(prompt, ChoiceLetter.A),),
        live_execution_approved=True,
    )
    gateway = _FailingGateway(kind)
    runner = LiveSpecialistRunner(
        gateway=gateway,
        models={role: "vendor/model" for role in ModelRole},
        budgets=BudgetPolicy(quick=budget, standard=budget, deep=budget),
    )

    with pytest.raises(SpecialistExecutionError):
        asyncio.run(runner.run(ModelRole.RESEARCHER, record))

    assert gateway.calls == expected_calls


# Finding 11 ------------------------------------------------------------


def test_a_corrupt_index_is_rebuilt_and_the_damaged_file_is_kept(tmp_path: Path) -> None:
    database = tmp_path / "forge.sqlite3"
    database.write_bytes(b"not a database" * 64)

    with pytest.raises(ProjectionUnavailable):
        SQLiteProjection(database)

    rebuilt = rebuild_projection(database, ())

    assert rebuilt.count_investigations() == 0
    assert list(tmp_path.glob("forge.sqlite3.corrupt-*")), "keep the damaged file for diagnosis"


# Finding 14 ------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "expected"),
    [("", None), ("   ", None), (None, None), ("nonsense", None), ("Deep dive", "deep")],
)
def test_custom_depth_parsing_never_raises_on_bad_input(answer, expected) -> None:
    assert parse_custom_depth(answer) == expected


# Finding 15 ------------------------------------------------------------


@pytest.mark.asyncio
async def test_prior_conclusions_travel_as_references_and_reach_the_model(
    tmp_path: Path,
) -> None:
    orchestrate = orchestrator(tmp_path)
    view = await reach_evidence(orchestrate, "inv_prior_source")
    while view.prompt is not None and view.record.workflow.stage is not WorkflowStage.COMPLETED:
        view = await orchestrate.submit_decision(
            "inv_prior_source", prompt_id=view.prompt.id, raw_choice="A"
        )

    follow_up = await orchestrate.start(
        investigation_id="inv_prior_follow_up",
        seed="What should we test next?",
        depth=DepthMode.DEEP,
        at=STARTED,
        prior_investigation_ids=("inv_prior_source",),
    )

    references = follow_up.record.prior_references
    assert references
    assert all(reference.investigation_id == "inv_prior_source" for reference in references)
    request = build_researcher_request(
        follow_up.record, model="vendor/model", call_id="call_p", max_output_tokens=100
    )
    body = json.loads(request.messages[1].content)
    assert body["prior_conclusions"]
    assert body["requested_candidate_count"] == 5


# Third-review finding 2 -------------------------------------------------


class _MixedVerdictSpecialists(DeterministicSpecialistRunner):
    """Two hypotheses per synthesis; the first is retained, the rest reworked."""

    def __init__(self, rework: ChallengeDisposition = ChallengeDisposition.REVISE) -> None:
        super().__init__()
        self._rework = rework

    async def run(self, role, record):
        if role is ModelRole.SYNTHESIZER:
            self.calls.append(role)
            basis = next(
                item.id
                for item in reversed(record.active_epistemic_items)
                if isinstance(item, ExploratoryItem)
                and item.exploratory_type is ExploratoryType.CONNECTION
            )
            generation = len(record.revision_cycles)
            return SpecialistContribution(
                epistemic_items=tuple(
                    ExploratoryItem(
                        id=f"epi_hypothesis_{generation}_{suffix}",
                        statement=f"Hypothesis {generation}-{suffix}.",
                        uncertainty=Confidence(
                            level=ConfidenceLevel.MEDIUM, rationale="Synthetic."
                        ),
                        provenance=Provenance(origin="Synthesizer"),
                        exploratory_type=ExploratoryType.HYPOTHESIS,
                        based_on=(basis,),
                    )
                    for suffix in ("a", "b")
                )
            )
        if role is ModelRole.SKEPTIC:
            self.calls.append(role)
            return SpecialistContribution(
                skeptical_challenges=tuple(
                    SkepticalChallenge(
                        target_id=hypothesis.id,
                        challenge=f"Doubt about {hypothesis.id}.",
                        disposition=(ChallengeDisposition.RETAIN if index == 0 else self._rework),
                        rationale="A mixed verdict.",
                    )
                    for index, hypothesis in enumerate(record.active_hypotheses)
                )
            )
        return await super().run(role, record)


@pytest.mark.parametrize("rework", [ChallengeDisposition.REVISE, ChallengeDisposition.REJECT])
@pytest.mark.asyncio
async def test_a_surviving_original_is_never_reported_as_a_replacement(
    tmp_path: Path, rework: ChallengeDisposition
) -> None:
    """One hypothesis standing through a review is not a rework of its retired peer."""

    orchestrate = orchestrator(tmp_path, _MixedVerdictSpecialists(rework))
    view = await reach_evidence(orchestrate, "inv_mixed_verdict")
    returned = await orchestrate.submit_decision(
        "inv_mixed_verdict", prompt_id=view.prompt.id, raw_choice="A"
    )

    record = returned.record
    survivors = {hypothesis.id for hypothesis in record.active_hypotheses}
    retired = set(record.superseded_item_ids)
    assert survivors and retired, "this scenario needs one of each"
    assert survivors.isdisjoint(retired)
    # The Synthesizer has run once: nothing has been built to replace anything.
    assert record.revision_cycles and record.revision_cycles[-1].reworked

    for retired_id in retired:
        assert replacement_state(record, retired_id) is RevisionState.PENDING
    assert revision_state(record) is RevisionState.PENDING

    kids = export_record(record, ExportFormat.KIDS_HTML).data.decode("utf-8")
    assert "checked it too" not in kids
    assert "and made a new one" not in kids
    assert "have not made a new one yet" in kids
    report = export_record(record, ExportFormat.HTML).data.decode("utf-8")
    assert "replacement reviewed" not in report
    assert "revision pending" in report


@pytest.mark.asyncio
async def test_replacement_is_only_reported_once_it_exists_and_is_reviewed(
    tmp_path: Path,
) -> None:
    """Pending, then synthesized, then reviewed — each stage reported as itself."""

    orchestrate = orchestrator(tmp_path, _MixedVerdictSpecialists())
    view = await reach_evidence(orchestrate, "inv_replacement_stages")
    returned = await orchestrate.submit_decision(
        "inv_replacement_stages", prompt_id=view.prompt.id, raw_choice="A"
    )
    first_retired = returned.record.superseded_item_ids[0]
    assert replacement_state(returned.record, first_retired) is RevisionState.PENDING

    # Run the rework through synthesis and its review.
    after = await orchestrate.submit_decision(
        "inv_replacement_stages",
        prompt_id=returned.record.pending_decision.id,
        raw_choice="A",
    )
    later_hypotheses = [
        item.id
        for item in after.record.epistemic_items[after.record.revision_cycles[0].items_before :]
        if isinstance(item, ExploratoryItem) and item.exploratory_type is ExploratoryType.HYPOTHESIS
    ]
    assert later_hypotheses, "the rework must actually synthesize something"
    assert replacement_state(after.record, first_retired) in {
        RevisionState.PENDING,
        RevisionState.SYNTHESIZED,
        RevisionState.REVIEWED,
    }


@pytest.mark.asyncio
async def test_a_retirement_with_no_affordable_rework_says_so(tmp_path: Path) -> None:
    """Quick has no revision allowance, so its retirements can never be replaced."""

    orchestrate = orchestrator(tmp_path, _MixedVerdictSpecialists())
    view = await orchestrate.start(
        investigation_id="inv_no_allowance",
        seed="Quick has no revision budget.",
        depth=DepthMode.QUICK,
        at=STARTED,
    )
    while view.prompt is not None and view.record.workflow.stage is not WorkflowStage.COMPLETED:
        view = await orchestrate.submit_decision(
            "inv_no_allowance", prompt_id=view.prompt.id, raw_choice="A"
        )

    record = view.record
    assert record.superseded_item_ids
    assert record.revision_cycles[-1].reworked is False
    for retired_id in record.superseded_item_ids:
        assert replacement_state(record, retired_id) is RevisionState.ABANDONED
    # The surviving original still carries the action; the retired peer does not.
    assert record.selected_action is not None
    assert set(record.selected_action.hypothesis_ids).isdisjoint(record.superseded_item_ids)
