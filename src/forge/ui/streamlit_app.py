"""Thin loopback-only Streamlit adapter over the shared application core."""

from pathlib import Path
from uuid import uuid4

import streamlit as st
import streamlit.components.v1 as components

from forge.application.budgets import ApprovalScope, live_approval_scope
from forge.application.orchestrator import decision_revision
from forge.application.runtime import budget_policy, filter_records, projection, repository
from forge.config import (
    ConfigurationError,
    ForgeSettings,
    load_settings,
    safe_configuration_summary,
)
from forge.domain.decisions import (
    ChoiceLetter,
    DecisionKind,
    DecisionPrompt,
    depth_mode_prompt,
    experiment_result_prompt,
    local_continuation_prompt,
    parse_custom_depth,
    pause_resume_prompt,
    submit_decision,
)
from forge.domain.epistemics import (
    Evidence,
    EvidenceVerification,
    PrimarySourceDetails,
    format_source_span,
)
from forge.domain.investigation import DepthMode, WorkflowStage, WorkflowStatus
from forge.exports import ExportFormat, export_record
from forge.persistence.markdown import progress_summary
from forge.persistence.metadata import ExecutionMode, InvestigationRecord
from forge.source_ingestion import (
    SourceImportError,
    import_local_source,
    render_highlighted_source,
)
from forge.ui.services import (
    cache_uploaded_source,
    confirm_and_resume_live,
    load_quarantined_model_response,
    record_experiment_result,
    resume_deterministically,
    resume_investigation,
    run,
    start_investigation,
    submit_record_decision,
)
from forge.view_models import (
    checkpoint_review,
    completed_stage_labels,
    markdown_heading_text,
    markdown_inline_text,
    review_sections,
)

st.set_page_config(page_title="First-Principles Forge", page_icon="⚒", layout="wide")
st.html(Path(__file__).parent / "assets/style.css")

# One keypress answers the visible A-E question: minimal-motion input for
# hands that find aim-and-click costly. Typing fields keep every letter.
_HOTKEY_SCRIPT = """
<script>
(function () {
    const doc = window.parent.document;
    if (doc.__forgeHotkeys) { return; }
    doc.__forgeHotkeys = true;
    doc.addEventListener("keydown", function (event) {
        if (doc.__forgeHotkeysDisabled) { return; }
        if (event.metaKey || event.ctrlKey || event.altKey) { return; }
        // A held key must not fire the same choice repeatedly, and an IME
        // composing a character is not a shortcut.
        if (event.repeat || event.isComposing || event.keyCode === 229) { return; }
        if (event.key.length !== 1) { return; }
        const key = event.key.toUpperCase();
        if (key < "A" || key > "E") { return; }
        const active = doc.activeElement;
        if (
            active
            && (active.tagName === "INPUT"
                || active.tagName === "TEXTAREA"
                || active.tagName === "SELECT"
                || active.isContentEditable
                || active.closest("[role='dialog'], [role='listbox'], [role='combobox']"))
        ) { return; }
        const prefix = key + " \\u2014";
        const target = Array.from(doc.querySelectorAll("button")).find(
            (button) => button.innerText.trim().startsWith(prefix)
        );
        if (target) {
            event.preventDefault();
            target.click();
        }
    });
})();
</script>
"""

_HOTKEY_TOGGLE_SCRIPT = """
<script>
window.parent.document.__forgeHotkeysDisabled = %s;
</script>
"""


def _displayed_scope(
    session_key: str,
    record: InvestigationRecord,
    *,
    settings: ForgeSettings,
) -> tuple[ApprovalScope, bool]:
    """Return the scope shown for this question, and whether it was just built.

    A click is a rerun. Rebuilding the scope on that rerun reads configuration
    again, so the allowance persisted could be one the user never saw. It is
    built once, retained across reruns, and rebuilt only when the record itself
    moves underneath the question — in which case the displayed numbers no
    longer describe what would happen, and the answer must not be accepted.
    """

    receipts = len(record.model_receipts)
    stored = st.session_state.get(session_key)
    if stored is not None and stored["record_id"] == record.id and stored["receipts"] == receipts:
        return stored["scope"], False
    scope = live_approval_scope(
        investigation_id=record.id,
        depth=record.workflow.depth,
        budget=budget_policy(settings).for_depth(record.workflow.depth),
        source_attached=bool(record.source_references),
        resuming=True,
        receipts_at_start=receipts,
    )
    st.session_state[session_key] = {
        "record_id": record.id,
        "receipts": receipts,
        "scope": scope,
    }
    return scope, True


_STALE_APPROVAL_NOTICE = (
    "This investigation changed while the confirmation was on screen, so that answer was "
    "not applied. The question below shows the allowance that would apply now."
)


def _settings() -> ForgeSettings:
    try:
        return load_settings()
    except ConfigurationError as error:
        st.error(str(error))
        st.stop()


def _render_start(
    settings: ForgeSettings,
    saved_records: tuple[InvestigationRecord, ...],
) -> None:
    with st.container(key="case_start"):
        st.header("Start a case")
        st.caption("Ask a question worth examining. Add evidence and context when needed.")
        prior_labels = {"No prior case file": None}
        prior_labels.update({f"{record.seed} — {record.id}": record for record in saved_records})
        with st.form("start_form"):
            seed = st.text_area(
                "What are you investigating?",
                key="seed",
                help="A short question, observation, or problem worth examining.",
            )
            with st.expander("Add evidence and context"):
                source = st.file_uploader(
                    "Optional local text or Markdown source",
                    type=["txt", "md", "markdown"],
                    help=(
                        "Up to 1 MB. The file remains local unless a later A-E consent question "
                        "is approved."
                    ),
                )
                prior_label = st.selectbox(
                    "Optional prior case file",
                    prior_labels,
                    help="Start a traceable follow-up from a saved canonical record.",
                )
            prepared = st.form_submit_button("Open case", key="prepare_start", type="primary")
    if not prepared:
        return
    if not seed.strip():
        st.error('Enter a question in "What are you investigating?" before continuing.')
        return
    try:
        source_reference = cache_uploaded_source(settings, source)
    except SourceImportError as error:
        st.error(str(error))
        return
    investigation_id = f"inv_{uuid4().hex}"
    prior_record = prior_labels[prior_label]
    st.session_state.pending_start = {
        "id": investigation_id,
        "seed": seed.strip(),
        "prior_investigation_ids": (prior_record.id,) if prior_record is not None else (),
        "depth": None,
        "source_reference": source_reference,
        "prompt": depth_mode_prompt(default_depth=settings.default_depth.value),
    }
    st.rerun()


def _render_review(record: InvestigationRecord) -> None:
    """Put the exact items being approved inside the decision panel."""

    if record.pending_decision is None:
        return
    sections = checkpoint_review(record, record.pending_decision.kind)
    if not sections:
        return
    st.markdown("**Under review**")
    for section in sections:
        with st.expander(f"{section.title} ({len(section.lines)})", expanded=True):
            for line in section.lines:
                st.markdown(f"- {markdown_inline_text(line)}")


def _decision_buttons(
    prompt: DecisionPrompt,
    record: InvestigationRecord | None = None,
) -> tuple[ChoiceLetter | None, str | None]:
    with st.container(key="decision_panel"):
        st.caption("Decision checkpoint")
        st.markdown(markdown_inline_text(prompt.question))
        if record is not None:
            _render_review(record)
        columns = st.columns(5)
        selected = None
        for column, option in zip(columns, prompt.options, strict=True):
            label = f"{option.letter.value} — {option.label}"
            if column.button(
                label,
                key=f"decision_{option.letter.value}",
                help=option.description,
                use_container_width=True,
            ):
                selected = option.letter
        # Rendered after the buttons: an approval needs each option's rationale
        # visible, not hidden in a hover tooltip.
        with st.expander("What each choice does", expanded=True):
            for option in prompt.options:
                recommended = " — recommended" if option.is_recommended else ""
                st.markdown(
                    f"**{option.letter.value}. {markdown_inline_text(option.label)}"
                    f"{recommended}** — {markdown_inline_text(option.description)}"
                )
        if selected is ChoiceLetter.E:
            st.session_state.custom_prompt_id = prompt.id
            st.rerun()
        if selected is not None:
            # An open E editor must not trap A-D or submit its draft with them.
            return selected, None
        custom = None
        if st.session_state.get("custom_prompt_id") == prompt.id:
            custom = st.text_area("Custom answer", key="custom_answer")
            if not st.button("Submit custom answer", key="submit_custom"):
                return None, None
            selected = ChoiceLetter.E
    return selected, custom


def _handle_pending_start(settings: ForgeSettings) -> None:
    pending = st.session_state.pending_start
    prompt = pending["prompt"]
    choice, custom = _decision_buttons(prompt)
    if choice is None:
        return
    if prompt.kind is DecisionKind.MODE:
        selected_depth = {
            ChoiceLetter.A: DepthMode.QUICK,
            ChoiceLetter.B: DepthMode.STANDARD,
            ChoiceLetter.C: DepthMode.DEEP,
        }.get(choice)
        if choice is ChoiceLetter.E:
            requested = parse_custom_depth(custom)
            if requested is None:
                st.session_state.notice = (
                    "Custom mode must begin with Quick, Standard, or Deep; nothing started."
                )
            else:
                selected_depth = DepthMode(requested)
        if selected_depth is None:
            st.session_state.setdefault("notice", "No investigation was started.")
            del st.session_state.pending_start
            st.session_state.pop("custom_prompt_id", None)
            st.rerun()
        pending["depth"] = selected_depth
        pending["mode_attempt"] = submit_decision(prompt, choice, custom_answer=custom)
        # The scope is frozen here, with the question. Rebuilding it at
        # submission time would let changed configuration persist an allowance
        # the user was never shown.
        scope = live_approval_scope(
            investigation_id=pending["id"],
            depth=selected_depth,
            budget=budget_policy(settings).for_depth(selected_depth),
            source_attached=pending["source_reference"] is not None,
        )
        pending["prompt"] = scope.prompt
        pending["approval_batch"] = scope.batch
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if prompt.kind is DecisionKind.LIVE_CONFIRMATION and choice is ChoiceLetter.C:
        st.session_state.notice = safe_configuration_summary(settings)
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if choice in {ChoiceLetter.B, ChoiceLetter.E}:
        message = custom or "No investigation was started and no provider call was made."
        st.session_state.notice = message
        del st.session_state.pending_start
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    view = run(
        start_investigation(
            settings,
            investigation_id=pending["id"],
            seed=pending["seed"],
            depth=pending["depth"],
            source_reference=pending["source_reference"],
            prior_investigation_ids=pending["prior_investigation_ids"],
            preflight_decisions=(pending["mode_attempt"],),
            prompt=prompt,
            choice=choice,
            approval_batch=pending["approval_batch"],
        )
    )
    st.session_state.active_investigation_id = view.record.id
    if choice is ChoiceLetter.A:
        st.session_state.live_run_approved_id = view.record.id
    del st.session_state.pending_start
    st.session_state.pop("custom_prompt_id", None)
    st.rerun()


def _render_saved_records(
    settings: ForgeSettings,
    records: tuple[InvestigationRecord, ...],
) -> None:
    with st.container(key="case_archive"):
        st.header("Case archive")
        if not records:
            st.caption("No case files yet. Open your first case to begin the archive.")
            return
        query = st.text_input(
            "Search case files",
            key="record_filter",
            help="Matches case title, recorded focus, and indexed statement content.",
        )
        if query.strip():
            if projection(settings) is None:
                st.warning(
                    "Search is degraded: the disposable index is unavailable, so only case "
                    "titles and recorded focus are matched. Repair it with: forge rebuild-index"
                )
            records = filter_records(settings, records, query)
            if not records:
                st.caption("No case files match this search.")
                return
        labels = {f"{record.seed} — {record.id}": record for record in records}
        selected_label = st.selectbox("Case file", labels, key="saved_record")
        if st.button("Open selected case", key="resume_saved", use_container_width=True):
            record = labels[selected_label]
            st.session_state.pending_resume_id = record.id
            st.rerun()


def _render_recent_case_files(records: tuple[InvestigationRecord, ...]) -> None:
    records = tuple(
        sorted(
            records,
            key=lambda record: record.workflow.updated_at,
            reverse=True,
        )[:3]
    )
    if not records:
        return
    with st.container(key="recent_cases"):
        st.subheader("Your case files")
        columns = st.columns(len(records))
        for column, record in zip(columns, records, strict=True):
            with column, st.container(key=f"case_card_{record.id}"):
                status = (
                    "Closed case"
                    if record.workflow.stage is WorkflowStage.COMPLETED
                    else "Active case"
                )
                st.caption(status)
                st.markdown(f"### {markdown_heading_text(record.seed)}")
                st.caption(f"Updated {record.workflow.updated_at:%b %d, %Y}")
                st.markdown(
                    f"{len(record.source_references)} sources · "
                    f"{len(record.epistemic_items)} reasoning items"
                )
                if st.button(
                    "View case file",
                    key=f"open_case_card_{record.id}",
                    use_container_width=True,
                ):
                    st.session_state.pending_resume_id = record.id
                    st.rerun()


def _handle_pending_resume(settings: ForgeSettings) -> None:
    record = repository(settings).load(st.session_state.pending_resume_id)
    budget = budget_policy(settings).for_depth(record.workflow.depth)
    # Opening a case file is reading it. Only unfinished work with something
    # left to do asks whether to continue.
    if record.workflow.stage is WorkflowStage.COMPLETED or (
        record.live_execution_approved
        and record.workflow.status is WorkflowStatus.PAUSED
        and record.pending_decision is None
        and len(record.model_receipts) >= budget.max_calls
    ):
        st.session_state.active_investigation_id = record.id
        del st.session_state.pending_resume_id
        st.rerun()
    scope: ApprovalScope | None = None
    rebuilt = False
    if record.live_execution_approved:
        scope, rebuilt = _displayed_scope("resume_scope", record, settings=settings)
    prompt = scope.prompt if scope is not None else pause_resume_prompt(investigation_id=record.id)
    choice, custom = _decision_buttons(prompt)
    if choice is None:
        return
    if rebuilt and scope is not None:
        # The question the click was made against is gone; do not grant its
        # allowance against a scope the user has not seen.
        st.session_state.notice = _STALE_APPROVAL_NOTICE
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if prompt.kind is DecisionKind.LIVE_CONFIRMATION and choice is ChoiceLetter.C:
        st.session_state.notice = safe_configuration_summary(settings)
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if choice is not ChoiceLetter.A:
        st.session_state.notice = (
            custom or "The investigation remains saved and no provider call was made."
        )
        del st.session_state.pending_resume_id
        st.session_state.pop("resume_scope", None)
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    view = run(
        confirm_and_resume_live(settings, record, prompt, approval_batch=scope.batch)
        if scope is not None
        else resume_investigation(settings, record)
    )
    st.session_state.active_investigation_id = view.record.id
    st.session_state.live_run_approved_id = view.record.id
    del st.session_state.pending_resume_id
    st.session_state.pop("resume_scope", None)
    st.session_state.pop("custom_prompt_id", None)
    st.rerun()


def _handle_live_continuation(settings: ForgeSettings) -> None:
    record = repository(settings).load(st.session_state.pending_live_continuation_id)
    scope, rebuilt = _displayed_scope("continuation_scope", record, settings=settings)
    prompt = scope.prompt
    choice, custom = _decision_buttons(prompt)
    if choice is None:
        return
    if rebuilt:
        st.session_state.notice = _STALE_APPROVAL_NOTICE
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if choice is ChoiceLetter.C:
        st.session_state.notice = safe_configuration_summary(settings)
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    if choice is not ChoiceLetter.A:
        st.session_state.notice = custom or "The investigation remains paused."
        st.session_state.active_investigation_id = record.id
        del st.session_state.pending_live_continuation_id
        st.session_state.pop("continuation_scope", None)
        st.session_state.pop("custom_prompt_id", None)
        st.rerun()
    view = run(confirm_and_resume_live(settings, record, prompt, approval_batch=scope.batch))
    st.session_state.active_investigation_id = view.record.id
    del st.session_state.pending_live_continuation_id
    st.session_state.pop("continuation_scope", None)
    st.session_state.pop("custom_prompt_id", None)
    if view.error:
        st.session_state.notice = view.error
    st.rerun()


def _render_record(settings: ForgeSettings, record: InvestigationRecord) -> None:
    with st.container(key="case_file_header"):
        st.caption("Canonical local record")
        st.header("Case file")
        st.markdown(f"### {markdown_heading_text(record.seed)}")
        st.markdown(
            f"**Progress:** {progress_summary(record)} · **Depth:** "
            f"`{record.workflow.depth.value}` · **Execution:** "
            f"`{record.execution_mode.value}`"
        )
        completed = completed_stage_labels(record)
        st.caption("Completed stages: " + (" → ".join(completed) or "None yet"))
        finished = record.workflow.stage is WorkflowStage.COMPLETED
        running = (
            not finished
            and record.workflow.status is WorkflowStatus.ACTIVE
            and record.pending_decision is None
        )
        with st.status(
            progress_summary(record),
            state="complete" if finished else ("running" if running else "error"),
        ):
            st.write(
                f"{len(record.model_receipts)} model call(s) recorded. Every finished stage "
                "is stored in the canonical Markdown record."
            )
        if record.execution_mode is ExecutionMode.PREVIEW:
            st.warning(
                "Preview mode: the reasoning below was produced by local synthetic "
                "specialists, not by a model. It is not a finding."
            )

    for section in review_sections(record):
        with st.expander(f"{section.title} ({len(section.lines)})"):
            if section.lines:
                for line in section.lines:
                    st.markdown(f"- {markdown_inline_text(line)}")
            else:
                st.caption("Nothing recorded yet.")

    _render_source_citations(record)

    record_path = repository(settings).root / f"{record.id}.md"
    if record_path.is_file():
        with st.expander("View saved Markdown record"):
            st.caption(
                "Only the final machine-readable block is read back. Editing the prose "
                "above it changes nothing and is overwritten on the next save."
            )
            st.code(record_path.read_text(encoding="utf-8"), language="markdown")
        export_formats = tuple(ExportFormat)
        selected_export_label = st.selectbox(
            "Export format",
            [export_format.label for export_format in export_formats],
            key="export_format",
            help=(
                "Markdown and plain text are full portable archives: they include local "
                "file paths, decision history, and receipt paths. The HTML reports are "
                "shareable and leave those out."
            ),
        )
        selected_export_format = next(
            export_format
            for export_format in export_formats
            if export_format.label == selected_export_label
        )
        st.caption(
            "Full archive — includes local paths and decision history."
            if selected_export_format.includes_local_metadata
            else "Shareable report — no local paths, receipts, or raw canonical record."
        )
        artifact = export_record(record, selected_export_format)
        st.download_button(
            f"Download {selected_export_format.label} record",
            data=artifact.data,
            file_name=artifact.file_name,
            mime=artifact.mime_type,
            key="download_record",
        )

    paused_unfinished = (
        record.workflow.status is WorkflowStatus.PAUSED
        and record.workflow.stage is not WorkflowStage.COMPLETED
    )
    if paused_unfinished or record.pending_decision is None:
        # A paused record cannot answer its own saved question until it resumes,
        # so offer resuming rather than showing a dead set of buttons.
        if paused_unfinished:
            configured_models = (
                settings.model_lead,
                settings.model_researcher,
                settings.model_connection_finder,
                settings.model_synthesizer,
                settings.model_skeptic,
                settings.model_experiment_designer,
            )
            cost_note = (
                "All configured role models are marked `:free`; provider availability and "
                "rate limits can still apply."
                if all(model.endswith(":free") for model in configured_models)
                else "Configured models may report a cost; inspect the fresh confirmation first."
            )
            waiting = (
                "Resuming re-asks the saved "
                f"{record.pending_decision.kind.value.replace('_', ' ')} question first. "
                if record.pending_decision is not None
                else ""
            )
            st.warning(
                "This investigation is paused before completion. "
                f"{waiting}"
                "Option A requests a fresh bounded live batch. Option B continues with "
                f"local deterministic specialists and makes no provider calls. {cost_note}"
            )
            prompt = local_continuation_prompt(investigation_id=record.id)
            choice, custom = _decision_buttons(prompt)
            if choice is ChoiceLetter.A:
                st.session_state.pending_live_continuation_id = record.id
                st.session_state.pop("custom_prompt_id", None)
                st.rerun()
            if choice is ChoiceLetter.B:
                view = run(resume_deterministically(settings, record))
                st.session_state.active_investigation_id = view.record.id
                if view.error:
                    st.session_state.notice = view.error
                st.session_state.pop("custom_prompt_id", None)
                st.rerun()
            if choice is ChoiceLetter.D:
                st.session_state.pop("active_investigation_id", None)
                st.session_state.pop("custom_prompt_id", None)
                st.rerun()
            if choice is not None:
                st.session_state.notice = custom or "The investigation remains paused."
                st.session_state.pop("custom_prompt_id", None)
                st.rerun()
        else:
            _render_result_recorder(settings, record)
        return
    if (
        record.pending_decision.kind is DecisionKind.RECOVERY
        and record.model_receipts
        and (
            quarantined := load_quarantined_model_response(
                output_dir=settings.output_dir,
                investigation_id=record.id,
                receipt=record.model_receipts[-1],
            )
        )
    ):
        st.subheader("Quarantined model response")
        st.markdown(
            "This is exactly what the model returned. Forge did **not** add it to the "
            "canonical record because it failed the role contract. It remains visible here "
            "so you can inspect it and decide what to do."
        )
        st.code(quarantined, language="json", wrap_lines=True)
    # Which question this browser was actually looking at when the button was
    # drawn. A rerun reloads the record, so submitting whatever is pending now
    # would apply a click made against older content to a newer revision.
    shown = st.session_state.get("rendered_prompt")
    displayed_prompt_id = shown[1] if shown and shown[0] == record.id else None
    choice, custom = _decision_buttons(record.pending_decision, record)
    st.session_state.rendered_prompt = (record.id, record.pending_decision.id)
    if choice is None:
        return
    view = run(
        submit_record_decision(
            settings,
            record,
            choice,
            custom,
            prompt_id=displayed_prompt_id or record.pending_decision.id,
        )
    )
    if view.error:
        st.session_state.notice = view.error
    st.session_state.pop("custom_prompt_id", None)
    st.rerun()


def _render_source_citations(record: InvestigationRecord) -> None:
    """Display local primary sources with visual highlight badges for verified spans."""

    if not record.source_references:
        return
    with st.expander("Source citation highlights"):
        for source in record.source_references:
            source_name = Path(source.path).name
            try:
                imported = import_local_source(Path(source.path))
            except SourceImportError:
                st.caption(f"{source_name}: local source file is currently unavailable.")
                continue
            if imported.reference.sha256 != source.sha256:
                st.warning(f"{source_name}: local source changed since its SHA-256 was recorded.")
                continue
            anchored = [
                item
                for item in record.epistemic_items
                if isinstance(item, Evidence)
                and item.verification is EvidenceVerification.SOURCE_ANCHORED
                and isinstance(item.details, PrimarySourceDetails)
                and item.details.source_reference == source.path
                and item.details.content_hash == source.sha256
                and item.details.span is not None
            ]
            st.caption(f"Source: {source_name} · {len(anchored)} span-anchored citation(s)")
            for item in anchored:
                assert isinstance(item.details, PrimarySourceDetails)
                assert item.details.span is not None
                st.markdown(
                    f"- **{markdown_inline_text(item.id)}** "
                    f"({markdown_inline_text(format_source_span(item.details.span))}): "
                    f'"{markdown_inline_text(item.details.quote or item.statement)}"'
                )
            st.html(
                render_highlighted_source(
                    imported.content,
                    record.epistemic_items,
                    source_path=source.path,
                    source_sha256=source.sha256,
                )
            )


def _render_result_recorder(settings: ForgeSettings, record: InvestigationRecord) -> None:
    """Allow recording a real-world experiment outcome with A-E choices."""

    has_hypotheses = bool(record.active_hypotheses) or bool(
        record.selected_action and record.selected_action.hypothesis_ids
    )
    if not has_hypotheses:
        return
    if st.session_state.get("recording_result_id") != record.id:
        if st.button("Record experiment result", key="open_record_result"):
            st.session_state.recording_result_id = record.id
            st.rerun()
        return

    observation = st.text_input(
        "Observed outcome (optional — defaults to the chosen A–C signal)",
        key="result_observation",
    )
    procedure = st.text_input(
        "Procedure notes (optional)",
        key="result_procedure",
    )
    reproducibility = st.text_input(
        "Reproducibility notes (optional)",
        key="result_reproducibility",
    )
    prompt = experiment_result_prompt(
        investigation_id=record.id,
        revision=decision_revision(record, DecisionKind.EXPERIMENT_RESULT),
    )
    choice, custom = _decision_buttons(prompt)
    if choice is None:
        return
    if choice is ChoiceLetter.D:
        st.session_state.pop("recording_result_id", None)
        st.session_state.pop("custom_prompt_id", None)
        st.session_state.notice = "No experiment result was recorded."
        st.rerun()
    view = run(
        record_experiment_result(
            settings,
            record,
            choice=choice,
            observation=observation,
            procedure=procedure,
            reproducibility_notes=reproducibility,
            custom_answer=custom,
        )
    )
    st.session_state.pop("recording_result_id", None)
    st.session_state.pop("custom_prompt_id", None)
    if view.error:
        st.session_state.notice = view.error
    else:
        latest = view.record.epistemic_items[-1]
        st.session_state.notice = f"Recorded {latest.id} and updated tested hypothesis confidence."
    st.rerun()


def main() -> None:
    if "export_format" not in st.session_state:
        st.session_state.export_format = ExportFormat.MARKDOWN.label
    settings = _settings()
    components.html(_HOTKEY_SCRIPT, height=0)
    shortcuts_on = st.sidebar.toggle(
        "A–E keyboard shortcuts",
        value=True,
        key="hotkeys_enabled",
        help="Turn off if a single letter key should never answer the visible question.",
    )
    components.html(_HOTKEY_TOGGLE_SCRIPT % ("false" if shortcuts_on else "true"), height=0)
    st.html(
        '<div class="forge-masthead" aria-label="Workspace information">'
        "<span>Casework / local only</span>"
        f"<span>A–E keyboard shortcuts {'on' if shortcuts_on else 'off'}</span></div>"
    )
    st.title("First-Principles Forge")
    st.caption(
        "A local, traceable workspace for questions that deserve careful reasoning. "
        "Answer any visible A-E question by pressing that letter key."
    )
    if notice := st.session_state.pop("notice", None):
        st.info(notice)

    if "pending_start" in st.session_state:
        _handle_pending_start(settings)
        return
    if "pending_resume_id" in st.session_state:
        _handle_pending_resume(settings)
        return
    if "pending_live_continuation_id" in st.session_state:
        _handle_live_continuation(settings)
        return

    active_id = st.session_state.get("active_investigation_id")
    if active_id and repository(settings).exists(active_id):
        _render_record(settings, repository(settings).load(active_id))
        if st.button("Return to case archive", key="return_home"):
            st.session_state.pop("active_investigation_id", None)
            st.rerun()
        return

    records, unreadable = repository(settings).list_records_with_failures()
    if unreadable:
        st.warning(
            f"{len(unreadable)} record file(s) could not be read and are not listed: "
            + ", ".join(unreadable)
        )
    left, right = st.columns([3, 2])
    with left:
        _render_start(settings, records)
    with right:
        _render_saved_records(settings, records)
    _render_recent_case_files(records)


main()
