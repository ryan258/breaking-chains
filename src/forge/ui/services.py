"""Streamlit-facing calls into shared application services."""

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from forge.application.decisions import (
    ChoiceLetter,
    DecisionAttempt,
    DecisionPrompt,
    submit_decision,
)
from forge.application.orchestrator import OrchestrationView
from forge.application.runtime import orchestrator_context
from forge.application.source_ingestion import SourceImportError, import_local_source
from forge.config import ForgeSettings
from forge.domain.investigation import DepthMode
from forge.gateways.model import ModelReceipt
from forge.persistence.metadata import (
    ApprovalBatch,
    ExecutionMode,
    InvestigationRecord,
    LocalSourceReference,
)

_MAX_QUARANTINE_ARTIFACT_BYTES = 1_000_000


def run(awaitable) -> OrchestrationView:
    """Run one bounded application operation for a Streamlit interaction."""

    return asyncio.run(awaitable)


def load_quarantined_model_response(
    *,
    output_dir: Path,
    investigation_id: str,
    receipt: ModelReceipt,
) -> str | None:
    """Read only a rejected assistant response from its private local artifact."""

    artifact_root = (output_dir / "model-calls" / investigation_id).resolve()
    artifact_path = receipt.artifact_path.resolve()
    try:
        artifact_path.relative_to(artifact_root)
    except ValueError:
        return None
    try:
        if (
            not artifact_path.is_file()
            or artifact_path.stat().st_size > _MAX_QUARANTINE_ARTIFACT_BYTES
        ):
            return None
        artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
        choices = artifact["response"]["choices"]
        content = choices[0]["message"]["content"]
    except (OSError, json.JSONDecodeError, KeyError, IndexError, TypeError):
        return None
    return content if isinstance(content, str) and content else None


async def start_investigation(
    settings: ForgeSettings,
    *,
    investigation_id: str,
    seed: str,
    depth: DepthMode,
    source_reference: LocalSourceReference | None,
    prior_investigation_ids: tuple[str, ...],
    preflight_decisions: tuple[DecisionAttempt, ...],
    prompt: DecisionPrompt,
    choice: ChoiceLetter,
    approval_batch: ApprovalBatch | None = None,
) -> OrchestrationView:
    live = choice is ChoiceLetter.A
    async with orchestrator_context(settings, live=live) as orchestrator:
        return await orchestrator.start(
            investigation_id=investigation_id,
            seed=seed,
            depth=depth,
            at=datetime.now(UTC),
            source_reference=source_reference,
            prior_investigation_ids=prior_investigation_ids,
            preflight_decisions=preflight_decisions,
            live_confirmation=submit_decision(prompt, choice),
            approval_batch=approval_batch if live else None,
        )


async def submit_record_decision(
    settings: ForgeSettings,
    record: InvestigationRecord,
    choice: ChoiceLetter,
    custom: str | None = None,
    *,
    prompt_id: str | None = None,
) -> OrchestrationView:
    """Submit an answer against the question the user was actually shown.

    `prompt_id` is the identity the adapter displayed. Passing it lets the
    orchestrator reject a decision made against a superseded revision instead of
    applying it to whichever question happens to be pending now.
    """

    assert record.pending_decision is not None
    # Execution mode is persisted separately from consent: a record continued
    # locally stays local until the user approves a fresh live batch.
    async with orchestrator_context(settings, live=_is_live(record)) as orchestrator:
        return await orchestrator.submit_decision(
            record.id,
            prompt_id=prompt_id or record.pending_decision.id,
            raw_choice=choice,
            custom_answer=custom,
        )


def _is_live(record: InvestigationRecord) -> bool:
    return record.live_execution_approved and record.execution_mode is ExecutionMode.LIVE


async def resume_investigation(
    settings: ForgeSettings,
    record: InvestigationRecord,
) -> OrchestrationView:
    async with orchestrator_context(settings, live=_is_live(record)) as orchestrator:
        return await orchestrator.resume(record.id)


async def resume_deterministically(
    settings: ForgeSettings,
    record: InvestigationRecord,
) -> OrchestrationView:
    """Continue locally with synthetic specialists and no provider gateway.

    The mode is persisted, so the next submitted decision does not silently fall
    back to live execution because consent was granted once.
    """

    async with orchestrator_context(settings, live=False) as orchestrator:
        return await orchestrator.resume(record.id, execution_mode=ExecutionMode.PREVIEW)


async def confirm_and_resume_live(
    settings: ForgeSettings,
    record: InvestigationRecord,
    prompt: DecisionPrompt,
    approval_batch: ApprovalBatch | None = None,
) -> OrchestrationView:
    confirmation = submit_decision(prompt, ChoiceLetter.A)
    async with orchestrator_context(settings, live=True) as orchestrator:
        await orchestrator.record_live_confirmation(
            record.id,
            confirmation,
            approval_batch=approval_batch,
        )
        return await orchestrator.resume(record.id, execution_mode=ExecutionMode.LIVE)


async def record_experiment_result(
    settings: ForgeSettings,
    record: InvestigationRecord,
    *,
    choice: ChoiceLetter,
    observation: str | None = None,
    procedure: str | None = None,
    reproducibility_notes: str | None = None,
    custom_answer: str | None = None,
) -> OrchestrationView:
    """Persist a user-attested experiment outcome through the shared orchestrator."""

    async with orchestrator_context(settings, live=False) as orchestrator:
        return await orchestrator.record_experiment_result(
            record.id,
            raw_choice=choice,
            observation=observation,
            procedure=procedure,
            reproducibility_notes=reproducibility_notes,
            custom_answer=custom_answer,
        )


def cache_uploaded_source(settings: ForgeSettings, uploaded) -> LocalSourceReference | None:
    """Persist an uploaded local source privately so later consent remains resumable."""

    if uploaded is None:
        return None
    suffix = Path(uploaded.name).suffix.lower()
    upload_root = settings.data_dir / "sources"
    upload_root.mkdir(parents=True, exist_ok=True)
    os.chmod(upload_root, 0o700)
    target = upload_root / f"source_{uuid4().hex}{suffix}"
    # Create it private from the first byte rather than widening then narrowing:
    # a chmod after the write leaves a window where the content is readable.
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(uploaded.getvalue())
    try:
        return import_local_source(target).reference
    except SourceImportError:
        target.unlink(missing_ok=True)
        raise


__all__ = [
    "cache_uploaded_source",
    "confirm_and_resume_live",
    "load_quarantined_model_response",
    "record_experiment_result",
    "resume_investigation",
    "resume_deterministically",
    "run",
    "start_investigation",
    "submit_record_decision",
]
