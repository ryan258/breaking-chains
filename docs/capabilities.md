# Capability matrix

Current as of 2026-12-24, against the source in this repository. This is the one
place that states what Forge does today. Where another document promises more
than a row here, this file wins.

Everything below is verified against code, not against a prior document's claim.
Rows marked **not verified** name behaviour that exists in the implementation but
that no test or measured run currently demonstrates.

## Workflow

| Capability | State |
| --- | --- |
| Local single-user investigation, CLI and Streamlit | Implemented |
| A–E decision contract at every checkpoint | Implemented |
| Checkpoint shows the exact items being approved, in both adapters | Implemented |
| Depth modes change call budget, revision allowance, and requested candidate counts | Implemented |
| Pause and resume from any checkpoint, question preserved | Implemented |
| Selected focus, evidence caveats, and corrections reach every downstream request | Implemented |
| Skeptical revise or reject retires the target at every depth | Implemented |
| A retired hypothesis's challenge is carried into the replacement synthesis | Implemented |
| Action is bound to the hypotheses that survived review | Implemented |
| No surviving hypothesis produces an explicit no-test outcome, never a bound action | Implemented |
| Prior case files carry focus, surviving hypotheses, and the *accepted* action by reference | Implemented |
| Prior references carry origin, confidence, and review disposition | Implemented |
| Live work inheriting preview material records an explicit warning | Implemented |
| Reports distinguish retirement, synthesized replacement, and reviewed replacement | Implemented, per retired item, from recorded revision lineage |
| A hypothesis that merely survived the same review is never counted as a replacement | Implemented |
| A retirement with no affordable rework is reported as retired without rework | Implemented |
| Custom answer (E) in Streamlit | An open custom answer input does not trap standard A–D options or submit uncommitted custom text with them | Implemented |
| Structured result ingestion (recording a real experiment outcome) | Implemented (`forge record-result` and Streamlit A–E result recorder append `user_attested` `experiment_result` evidence, link it to tested hypotheses, update hypothesis confidence, and carry empirical outcomes into `--prior` follow-up cases) |
| Collaboration, authentication, hosted deployment | Not implemented, out of scope for v1 |

## Evidence and epistemics

| Capability | State |
| --- | --- |
| Premises, evidence, derived claims, and exploratory items kept distinct | Implemented |
| Evidence carries a verification status the model cannot set | Implemented |
| Evidence is `source_anchored` only when its path and content hash match a supplied source | Implemented |
| Derivation graph is validated acyclic | Implemented |
| Cross-record links are rendered as external and unresolved, never as support | Implemented |
| Non-regular source files (FIFOs, named pipes, device nodes) | Rejected immediately via non-blocking open without waiting for a writer | Implemented |
| Source-span-level anchoring (quote offsets inside a document) | Implemented (`SourceSpan` verifies exact UTF-8 character, byte, and 1-based line ranges against the local source file, rejects fabricated quotes, and renders highlighted source citations in Streamlit) |
| Automatic fact-checking of a model claim against the world | Not implemented and not planned |

## Spend and safety

| Capability | State |
| --- | --- |
| Live execution requires an explicit A approval that names its limits | Implemented |
| The allowance persisted is the one displayed, even if configuration changes meanwhile | Implemented on all three approval paths: new start, saved-case resume, live continuation |
| An approval question whose record moved underneath it is re-asked, not honoured | Implemented |
| Each approval is an immutable batch; unused calls are never banked | Implemented |
| A decision made against a superseded revision is rejected, in the browser too | Implemented |
| Every external HTTP attempt is reserved against the approved ceiling | Implemented |
| Cancellation and invalid requests never trigger another provider call | Implemented |
| Per-call input ceiling on transmitted source text (40,000 characters) | Implemented |
| Dollar-cost estimates and input-token budgeting | Not implemented; only call count and output tokens are bounded |
| Hard stop or result-save failure during a live stage | A durable pre-call marker stops automatic replay. Recovery preserves the uncertainty, recommends pause, and requires a fresh bounded approval before a live retry; local preview continuation remains explicit. Verified with synthetic interruption/restart fixtures on 2026-10-26. |
| Reconciling a paid call that completed after a process crash but before the save | Not implemented — the unknown result/receipt is reported, never invented. Provider reconciliation and exactly-once billing are not guaranteed. |

## Storage and recovery

| Capability | State |
| --- | --- |
| Canonical Markdown with an embedded versioned JSON record | Implemented |
| Records written before a field existed infer it from their own history | Implemented |
| An origin the history cannot settle loads as `unknown`, never guessed | Implemented |
| Only the JSON block is read back; edits to the prose above it are ignored | Implemented and stated in the record and UI |
| SQLite is a disposable projection, rebuilt from canonical records | Implemented |
| A corrupt index is rebuilt beside the old one and the damaged file is kept | Implemented |
| A corrupt or missing index degrades search instead of blocking work | Implemented |
| One unreadable record file is skipped and reported, not fatal | Implemented |
| A supported command to correct a saved record by hand | Not implemented |
| Source repair or re-consent when a supplied file changes | Not implemented — the stage fails with an integrity error |

## Exports

| Capability | State |
| --- | --- |
| Markdown and plain text: full portable archive, includes local paths and history | Implemented (CLI `forge export` and Streamlit) |
| HTML and children's HTML: shareable report, no local paths, receipts, or raw record | Implemented (CLI `forge export` and Streamlit) |
| A supplied source appears in shareable reports as a numbered label, never a path | Implemented |
| Path-shaped provenance, locator, and source-reference values are withheld from shareable reports | Implemented |
| HTML report includes the complete action and every provenance field | Implemented |
| Claim, source, and challenge links are navigable within the HTML report | Implemented |
| PDF export | Not implemented. The HTML report has print CSS; no PDF is produced |
| Structured JSON or CSV export for other tools | Not implemented |
| Importing an exported file back into Forge | Not implemented in any format |

## Platform

| Capability | State |
| --- | --- |
| macOS and Linux | Supported; CI runs Linux |
| Windows | Not supported. Cross-process locking uses `fcntl` |
| Offline configuration check (`forge config-check`) | Implemented; checks structure only |
| Live provider compatibility check | Not implemented; needs a real call |

## Evaluation

No benchmark of reasoning quality, calibration, or usefulness against a
single-model baseline has been run. Claims about Forge producing better
reasoning than a plain model call are unsupported until one exists.
