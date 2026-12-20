"""Shared local runtime assembly for the CLI and Streamlit adapters."""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from forge.application.budgets import BudgetPolicy, DepthBudget
from forge.application.orchestrator import InvestigationOrchestrator
from forge.application.preview_runner import DeterministicSpecialistRunner
from forge.application.specialists import LiveSpecialistRunner
from forge.config import ForgeSettings
from forge.domain.model_calls import ModelRole
from forge.gateways.openrouter import OpenRouterGateway
from forge.observability.trace import TraceWriter
from forge.persistence.markdown import MarkdownInvestigationRepository
from forge.persistence.metadata import InvestigationRecord
from forge.persistence.sqlite import ProjectionUnavailable, SQLiteProjection
from forge.persistence.unit_of_work import InvestigationUnitOfWork

# ponytail: a flat cap instead of true streaming. Raise it if an archive ever
# exceeds this many matching items for one query.
_MAX_CONTENT_SEARCH_HITS = 2000


def repository(settings: ForgeSettings) -> MarkdownInvestigationRepository:
    """Return the canonical record repository used by every local adapter."""

    return MarkdownInvestigationRepository(settings.output_dir / "investigations")


def projection_path(settings: ForgeSettings) -> Path:
    """Return where the disposable search projection lives."""

    return settings.data_dir / "forge.sqlite3"


def projection(settings: ForgeSettings) -> SQLiteProjection | None:
    """Return the search projection, or None when the index is unusable.

    A damaged disposable index degrades search; it must never block reading or
    continuing canonical work.
    """

    try:
        return SQLiteProjection(projection_path(settings))
    except (ProjectionUnavailable, ValueError):
        return None


def search_hits(
    settings: ForgeSettings,
    query: str,
    *,
    category: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> tuple[tuple[object, ...], int | None]:
    """Return one page of indexed hits plus the offset of the next page."""

    index = projection(settings)
    if index is None:
        return (), None
    try:
        hits = index.search(query, category=category, limit=limit, offset=offset)
    except sqlite3.DatabaseError:
        return (), None
    return hits, (offset + limit if len(hits) == limit else None)


def filter_records(
    settings: ForgeSettings,
    records: tuple[InvestigationRecord, ...],
    query: str,
) -> tuple[InvestigationRecord, ...]:
    """Match canonical records by seed, focus, or indexed statement text."""

    needle = query.strip().casefold()
    if not needle:
        return records
    index = projection(settings)
    content_matches: set[str] = set()
    try:
        if index is not None:
            # Page through every hit: an early record with many matching items
            # used to hide every later matching case behind a fixed 50-row cap.
            offset = 0
            while offset < _MAX_CONTENT_SEARCH_HITS:
                page = index.search(query.strip(), limit=100, offset=offset)
                content_matches.update(hit.investigation_id for hit in page)
                if len(page) < 100:
                    break
                offset += 100
    except (ValueError, sqlite3.DatabaseError):
        # A stale or missing projection only narrows content search; the
        # canonical seed and focus matches below still apply.
        content_matches = set()
    return tuple(
        record
        for record in records
        if record.id in content_matches
        or needle in record.seed.casefold()
        or needle in (record.selected_focus or "").casefold()
    )


def budget_policy(settings: ForgeSettings) -> BudgetPolicy:
    """Build immutable depth budgets from validated configuration."""

    return BudgetPolicy(
        quick=DepthBudget(
            max_calls=settings.quick_max_calls,
            max_output_tokens_per_call=settings.quick_max_output_tokens_per_call,
        ),
        standard=DepthBudget(
            max_calls=settings.standard_max_calls,
            max_output_tokens_per_call=settings.standard_max_output_tokens_per_call,
        ),
        deep=DepthBudget(
            max_calls=settings.deep_max_calls,
            max_output_tokens_per_call=settings.deep_max_output_tokens_per_call,
        ),
    )


def _models(settings: ForgeSettings) -> dict[ModelRole, str]:
    return {
        ModelRole.LEAD: settings.model_lead,
        ModelRole.RESEARCHER: settings.model_researcher,
        ModelRole.CONNECTION_FINDER: settings.model_connection_finder,
        ModelRole.SYNTHESIZER: settings.model_synthesizer,
        ModelRole.SKEPTIC: settings.model_skeptic,
        ModelRole.EXPERIMENT_DESIGNER: settings.model_experiment_designer,
    }


def _orchestrator(settings: ForgeSettings, specialists) -> InvestigationOrchestrator:
    unit_of_work = InvestigationUnitOfWork(repository(settings), projection(settings))
    return InvestigationOrchestrator(
        store=unit_of_work,
        specialists=specialists,
        clock=lambda: datetime.now(UTC),
        lock_root=settings.data_dir / "locks",
    )


@asynccontextmanager
async def orchestrator_context(
    settings: ForgeSettings,
    *,
    live: bool,
) -> AsyncIterator[InvestigationOrchestrator]:
    """Open the shared deterministic or live local application runtime."""

    if not live:
        yield _orchestrator(settings, DeterministicSpecialistRunner())
        return
    trace = TraceWriter(
        log_root=settings.log_dir,
        output_root=settings.output_dir,
        secret_values=(settings.openrouter_api_key.get_secret_value(),),
    )
    async with OpenRouterGateway(
        api_key=settings.openrouter_api_key.get_secret_value(),
        base_url=str(settings.openrouter_base_url),
        trace=trace,
        # Retry policy lives in one place. A hidden second HTTP attempt inside
        # the gateway is spend the approved call ceiling never reserved, so the
        # runner owns every attempt and budgets each one.
        max_retries=0,
    ) as gateway:
        specialists = LiveSpecialistRunner(
            gateway=gateway,
            models=_models(settings),
            budgets=budget_policy(settings),
        )
        yield _orchestrator(settings, specialists)


__all__ = [
    "budget_policy",
    "filter_records",
    "orchestrator_context",
    "projection",
    "projection_path",
    "repository",
    "search_hits",
]
