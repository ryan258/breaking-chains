"""Typer command adapter over the shared application core."""

import asyncio
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from uuid import uuid4

import typer
from rich.console import Console
from rich.markdown import Markdown

from forge.application.budgets import live_approval_scope
from forge.application.orchestrator import (
    InvestigationOrchestrator,
    OrchestrationView,
    decision_revision,
)
from forge.application.runtime import (
    budget_policy,
    filter_records,
    orchestrator_context,
    projection,
    projection_path,
    repository,
    search_hits,
)
from forge.config import (
    ConfigurationError,
    ForgeSettings,
    load_settings,
    safe_configuration_summary,
)
from forge.domain.decisions import (
    ChoiceLetter,
    DecisionAttempt,
    DecisionKind,
    DecisionPrompt,
    depth_mode_prompt,
    experiment_result_prompt,
    parse_custom_depth,
    pause_resume_prompt,
    submit_decision,
)
from forge.domain.investigation import DepthMode, WorkflowStatus
from forge.exports import ExportFormat, export_record
from forge.persistence.markdown import RecordFormatError, progress_summary, render_record
from forge.persistence.metadata import ApprovalBatch
from forge.persistence.sqlite import rebuild_projection
from forge.source_ingestion import SourceImportError, import_local_source
from forge.view_models import checkpoint_review

app = typer.Typer(add_completion=False, help="First-principles discovery forge.")


def _settings() -> ForgeSettings:
    try:
        return load_settings()
    except ConfigurationError as error:
        typer.echo(str(error))
        raise typer.Exit(1) from None


def _present_review(record) -> None:
    """Print exactly what this checkpoint is asking the user to approve."""

    assert record.pending_decision is not None
    sections = checkpoint_review(record, record.pending_decision.kind)
    if not sections:
        return
    typer.echo("\nUnder review:")
    for section in sections:
        typer.echo(f"\n  {section.title}:")
        for line in section.lines:
            typer.echo(f"    - {line}")


def _present_decision(prompt: DecisionPrompt) -> DecisionAttempt:
    while True:
        typer.echo(f"\n{prompt.question}")
        for option in prompt.options:
            marker = " (recommended)" if option.is_recommended else ""
            typer.echo(f"  {option.letter.value}. {option.label}{marker}")
            typer.echo(f"     {option.description}")
        raw_choice = typer.prompt("Choose A-E")
        custom_answer = None
        if raw_choice.strip().upper() == ChoiceLetter.E:
            custom_answer = typer.prompt("Custom answer")
        attempt = submit_decision(prompt, raw_choice, custom_answer=custom_answer)
        if attempt.error is None:
            return attempt
        typer.echo(attempt.error)


def _present_live_confirmation(
    settings: ForgeSettings,
    prompt: DecisionPrompt,
) -> DecisionAttempt:
    """Keep configuration review inside the live-consent boundary."""

    while True:
        confirmation = _present_decision(prompt)
        assert confirmation.selection is not None
        if confirmation.selection.letter is not ChoiceLetter.C:
            return confirmation
        typer.echo(f"\n{safe_configuration_summary(settings)}")


async def _drive(orchestrator: InvestigationOrchestrator, view: OrchestrationView) -> None:
    """Present each pending A-E question until the investigation stops."""

    while view.prompt is not None:
        if view.error is not None:
            typer.echo(view.error)
        prompt = view.prompt
        _present_review(view.record)
        attempt = _present_decision(prompt)
        assert attempt.selection is not None
        view = await orchestrator.submit_decision(
            view.record.id,
            prompt_id=prompt.id,
            raw_choice=attempt.selection.letter,
            custom_answer=attempt.custom_answer,
        )

    if view.error is not None:
        typer.echo(view.error)

    record = view.record
    typer.echo(f"\n{record.id}: {progress_summary(record)}")
    if record.workflow.status is WorkflowStatus.PAUSED:
        typer.echo(f"Resume later with: forge resume {record.id}")


async def _start_and_drive(
    settings: ForgeSettings,
    *,
    live: bool,
    investigation_id: str,
    seed: str,
    depth: DepthMode,
    source_reference,
    prior_investigation_ids: tuple[str, ...],
    preflight_decisions: tuple[DecisionAttempt, ...],
    live_confirmation: DecisionAttempt,
    approval_batch: ApprovalBatch | None = None,
) -> None:
    async with orchestrator_context(settings, live=live) as orchestrator:
        view = await orchestrator.start(
            investigation_id=investigation_id,
            seed=seed,
            depth=depth,
            at=datetime.now(UTC),
            source_reference=source_reference,
            prior_investigation_ids=prior_investigation_ids,
            preflight_decisions=preflight_decisions,
            live_confirmation=live_confirmation,
            approval_batch=approval_batch,
        )
        await _drive(orchestrator, view)


async def _resume_and_drive(
    settings: ForgeSettings,
    *,
    live: bool,
    investigation_id: str,
    live_confirmation: DecisionAttempt | None = None,
    approval_batch: ApprovalBatch | None = None,
) -> None:
    async with orchestrator_context(settings, live=live) as orchestrator:
        if live_confirmation is not None:
            await orchestrator.record_live_confirmation(
                investigation_id,
                live_confirmation,
                approval_batch=approval_batch,
            )
        view = await orchestrator.resume(investigation_id)
        await _drive(orchestrator, view)


@app.command()
def investigate(
    seed: Annotated[str, typer.Option("--seed", prompt="Investigation seed")],
    mode: Annotated[DepthMode | None, typer.Option("--mode")] = None,
    source: Annotated[Path | None, typer.Option("--source")] = None,
    prior: Annotated[str | None, typer.Option("--prior")] = None,
) -> None:
    """Start a new investigation from a short seed."""

    settings = _settings()
    prior_ids: tuple[str, ...] = ()
    if prior is not None:
        prior_record = repository(settings).load(prior)
        prior_ids = (prior_record.id,)
        typer.echo(
            f"Prior case {prior_record.id}: its focus, surviving hypotheses, and selected "
            "action are carried forward with references back to that record."
        )
    imported_source = None
    if source is not None:
        try:
            imported_source = import_local_source(source)
        except SourceImportError as error:
            typer.echo(str(error))
            raise typer.Exit(2) from None
        typer.echo(
            f"Local source: {imported_source.reference.path} "
            f"({len(imported_source.content)} characters)."
        )
        typer.echo("Its UTF-8 text will leave this machine only after explicit approval.")
    depth = mode
    mode_attempt = None
    if depth is None:
        mode_attempt = _present_decision(
            depth_mode_prompt(default_depth=settings.default_depth.value)
        )
        assert mode_attempt.selection is not None
        if mode_attempt.selection.letter is ChoiceLetter.D:
            typer.echo("No investigation was started.")
            return
        selected_mode = {
            ChoiceLetter.A: DepthMode.QUICK,
            ChoiceLetter.B: DepthMode.STANDARD,
            ChoiceLetter.C: DepthMode.DEEP,
        }.get(mode_attempt.selection.letter)
        if selected_mode is None:
            requested = parse_custom_depth(mode_attempt.custom_answer)
            if requested is None:
                typer.echo("Custom mode must begin with Quick, Standard, or Deep; nothing started.")
                return
            selected_mode = DepthMode(requested)
        depth = selected_mode
    assert depth is not None
    investigation_id = f"inv_{uuid4().hex}"
    # One budget read builds both the question and the allowance it grants.
    scope = live_approval_scope(
        investigation_id=investigation_id,
        depth=depth,
        budget=budget_policy(settings).for_depth(depth),
        source_attached=imported_source is not None,
    )
    confirmation = _present_live_confirmation(settings, scope.prompt)
    assert confirmation.selection is not None
    if confirmation.selection.letter in {ChoiceLetter.B, ChoiceLetter.C, ChoiceLetter.E}:
        typer.echo("No investigation was started and no provider call was made.")
        return
    live = confirmation.selection.letter is ChoiceLetter.A
    typer.echo(f"Starting {investigation_id} in {depth.value} mode.")
    asyncio.run(
        _start_and_drive(
            settings,
            live=live,
            investigation_id=investigation_id,
            seed=seed,
            depth=depth,
            source_reference=(imported_source.reference if imported_source is not None else None),
            prior_investigation_ids=prior_ids,
            preflight_decisions=(mode_attempt,) if mode_attempt is not None else (),
            live_confirmation=confirmation,
            approval_batch=scope.batch,
        )
    )


@app.command()
def resume(investigation_id: str) -> None:
    """Resume a paused investigation from its last saved state."""

    settings = _settings()
    record = repository(settings).load(investigation_id)
    confirmation = None
    scope = None
    if record.live_execution_approved:
        scope = live_approval_scope(
            investigation_id=record.id,
            depth=record.workflow.depth,
            budget=budget_policy(settings).for_depth(record.workflow.depth),
            source_attached=bool(record.source_references),
            resuming=True,
            receipts_at_start=len(record.model_receipts),
        )
        confirmation = _present_live_confirmation(settings, scope.prompt)
        assert confirmation.selection is not None
        if confirmation.selection.letter is not ChoiceLetter.A:
            typer.echo("The investigation remains saved and no provider call was made.")
            return
    else:
        resume_attempt = _present_decision(pause_resume_prompt(investigation_id=record.id))
        assert resume_attempt.selection is not None
        if resume_attempt.selection.letter is not ChoiceLetter.A:
            typer.echo("The investigation remains saved.")
            return
    asyncio.run(
        _resume_and_drive(
            settings,
            live=record.live_execution_approved,
            investigation_id=investigation_id,
            live_confirmation=confirmation,
            approval_batch=scope.batch if scope is not None else None,
        )
    )


@app.command("record-result")
def record_result(
    investigation_id: str,
    observation: Annotated[
        str | None,
        typer.Option("--observation", "-o", help="Observed empirical outcome statement."),
    ] = None,
    procedure: Annotated[
        str | None,
        typer.Option("--procedure", "-p", help="Procedure executed during the test."),
    ] = None,
    reproducibility: Annotated[
        str | None,
        typer.Option("--reproducibility", "-r", help="Reproducibility conditions and notes."),
    ] = None,
    choice: Annotated[
        str | None,
        typer.Option("--choice", "-c", help="Single-letter A-E outcome disposition."),
    ] = None,
    custom: Annotated[
        str | None,
        typer.Option("--custom", help="Custom answer when choosing E."),
    ] = None,
) -> None:
    """Record a real-world experiment outcome and update hypothesis confidence."""

    settings = _settings()
    try:
        record = repository(settings).load(investigation_id)
    except (FileNotFoundError, RecordFormatError):
        typer.echo(f"No saved investigation named {investigation_id}.")
        raise typer.Exit(1) from None

    if not record.active_hypotheses and (
        record.selected_action is None or not record.selected_action.hypothesis_ids
    ):
        typer.echo("This investigation has no hypotheses to evaluate with an experiment result.")
        raise typer.Exit(1)

    if record.selected_action is not None:
        typer.echo(f"Action under test: {record.selected_action.statement}")
        typer.echo(f"  Expected signal: {record.selected_action.expected_observation}")
        typer.echo(f"  Disconfirming signal: {record.selected_action.disconfirming_observation}")
    for hypothesis in record.active_hypotheses:
        typer.echo(
            f"Hypothesis {hypothesis.id} ({hypothesis.uncertainty.level.value} confidence): "
            f"{hypothesis.statement}"
        )

    prompt = experiment_result_prompt(
        investigation_id=record.id,
        revision=decision_revision(record, DecisionKind.EXPERIMENT_RESULT),
    )
    if choice is not None:
        attempt = submit_decision(prompt, choice, custom_answer=custom)
        if attempt.error is not None:
            typer.echo(attempt.error)
            raise typer.Exit(2)
    else:
        attempt = _present_decision(prompt)
    assert attempt.selection is not None
    if attempt.selection.letter is ChoiceLetter.D:
        typer.echo("No experiment result was recorded.")
        return

    async def _record() -> OrchestrationView:
        async with orchestrator_context(settings, live=False) as orchestrator:
            return await orchestrator.record_experiment_result(
                record.id,
                raw_choice=attempt.selection.letter,
                observation=observation,
                procedure=procedure,
                reproducibility_notes=reproducibility,
                custom_answer=attempt.custom_answer,
            )

    view = asyncio.run(_record())
    if view.error is not None:
        typer.echo(view.error)
        raise typer.Exit(1)
    latest_evidence = view.record.epistemic_items[-1]
    typer.echo(f"\nRecorded {latest_evidence.id}: {latest_evidence.statement}")
    for hypothesis in view.record.active_hypotheses:
        typer.echo(
            f"Updated {hypothesis.id}: {hypothesis.uncertainty.level.value} confidence — "
            f"{hypothesis.uncertainty.rationale}"
        )


@app.command("list")
def list_investigations(
    status: Annotated[WorkflowStatus | None, typer.Option("--status")] = None,
) -> None:
    """List saved investigations from the canonical Markdown records."""

    settings = _settings()
    records, unreadable = repository(settings).list_records_with_failures()
    if unreadable:
        typer.echo(f"Unreadable record file(s) skipped: {', '.join(unreadable)}")
    shown = 0
    for record in records:
        workflow = record.workflow
        if status is not None and workflow.status is not status:
            continue
        shown += 1
        typer.echo(
            f"{record.id}  {workflow.depth.value}  {workflow.stage.value}  "
            f"{workflow.status.value}  {record.seed[:60]}"
        )
    if shown == 0:
        typer.echo("No investigations found.")


@app.command()
def search(
    query: str,
    category: Annotated[str | None, typer.Option("--category")] = None,
    limit: Annotated[int, typer.Option("--limit", min=1, max=100)] = 50,
    offset: Annotated[int, typer.Option("--offset", min=0)] = 0,
) -> None:
    """Find saved investigations by seed, focus, or indexed statement text."""

    settings = _settings()
    if not query.strip():
        typer.echo("Enter a search phrase.")
        raise typer.Exit(2)
    if projection(settings) is None:
        typer.echo(
            "Search is degraded: the disposable index is unavailable, so only case titles "
            "and recorded focus are matched. Repair it with: forge rebuild-index"
        )
    records, unreadable = repository(settings).list_records_with_failures()
    if unreadable:
        typer.echo(f"Unreadable record file(s) skipped: {', '.join(unreadable)}")
    records = filter_records(settings, records, query)
    for record in records:
        workflow = record.workflow
        typer.echo(
            f"{record.id}  {workflow.depth.value}  {workflow.stage.value}  "
            f"{workflow.status.value}  {record.seed[:60]}"
        )
    try:
        hits, next_offset = search_hits(
            settings, query.strip(), category=category, limit=limit, offset=offset
        )
    except ValueError as error:
        typer.echo(str(error))
        raise typer.Exit(2) from None
    for hit in hits:
        subtype = f"/{hit.subtype}" if hit.subtype else ""
        typer.echo(f"{hit.investigation_id}  {hit.category}{subtype}  {hit.statement[:70]}")
    typer.echo(f"{len(records)} case file(s), {len(hits)} statement hit(s) shown.")
    if next_offset is not None:
        typer.echo(f"More statement hits: forge search '{query}' --offset {next_offset}")
    if not records and not hits:
        typer.echo("No matches. If indexed content seems missing, run: forge rebuild-index")


@app.command()
def show(investigation_id: str) -> None:
    """Render a saved investigation's report in the terminal."""

    settings = _settings()
    try:
        record = repository(settings).load(investigation_id)
    except (FileNotFoundError, RecordFormatError):
        typer.echo(f"No saved investigation named {investigation_id}.")
        raise typer.Exit(1) from None
    text = render_record(record)
    report = text[: text.index("## Machine-readable record")].rstrip()
    Console().print(Markdown(report))


@app.command()
def export(
    investigation_id: str,
    export_format: Annotated[
        ExportFormat,
        typer.Option("--format", "-f", help="Export format: html, kids_html, text, or markdown."),
    ] = ExportFormat.HTML,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Destination file path (defaults to artifact name)."),
    ] = None,
) -> None:
    """Export a saved investigation as shareable HTML, kids HTML, text, or Markdown."""

    settings = _settings()
    try:
        record = repository(settings).load(investigation_id)
    except (FileNotFoundError, RecordFormatError):
        typer.echo(f"No saved investigation named {investigation_id}.")
        raise typer.Exit(1) from None
    artifact = export_record(record, export_format)
    destination = output if output is not None else Path(artifact.file_name)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(artifact.data)
    typer.echo(f"Exported {export_format.label} to {destination}")


@app.command("rebuild-index")
def rebuild_index() -> None:
    """Rebuild the disposable SQLite projection from canonical Markdown."""

    settings = _settings()
    records, unreadable = repository(settings).list_records_with_failures()
    if unreadable:
        typer.echo(f"Unreadable record file(s) skipped: {', '.join(unreadable)}")
    try:
        # Build beside the old file and swap it in, so a database too damaged to
        # open is still repairable and is kept for diagnosis.
        rebuild_projection(projection_path(settings), records)
    except (sqlite3.DatabaseError, OSError, RuntimeError, ValueError) as error:
        typer.echo(f"Could not rebuild the index: {error}")
        raise typer.Exit(1) from None
    typer.echo(f"Rebuilt the SQLite index from {len(records)} canonical record(s).")
    quarantined = sorted(projection_path(settings).parent.glob("forge.sqlite3.corrupt-*"))
    if quarantined:
        typer.echo(f"The previous index was kept for diagnosis at {quarantined[-1]}.")


@app.command("config-check")
def config_check() -> None:
    """Check offline readiness only; no provider call is made."""

    _settings()
    typer.echo("Configuration is structurally valid and every required value is present.")
    typer.echo(
        "Not checked: whether the API key is accepted, whether each configured model "
        "exists, and whether it supports structured output. Those need a live call."
    )


if __name__ == "__main__":
    app()
