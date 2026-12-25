# Roadmap: First-Principles Forge

This document outlines the development status, implemented capabilities, and planned future milestones for First-Principles Forge.

For the authoritative matrix of what the system does today, consult [the capability matrix](docs/capabilities.md).

---

## Current State: Version 1.0 (Delivered & Verified)

All core requirements from the [technical specification](docs/spec.md) and [implementation plan](docs/implementation-plan.md) are complete and validated across 18 automated acceptance gates.

### Core Architecture & Execution
- **Dual Interface Parity:** Uniform domain orchestrator powering both the interactive terminal CLI (`forge investigate`, `forge resume`, `forge record-result`, `forge export`) and the local Streamlit graphical interface, enforced by 7 `import-linter` architectural walls in the acceptance gate.
- **Strict A–E Decision Protocol:** Single-letter decision contract enforced uniformly across mode selection, live run authorization, source consent, checkpoint approvals, pause/resume, and recovery. In Streamlit, open custom-answer editors are isolated so selecting standard A–D options ignores unsubmitted drafts.
- **Deterministic Preview Mode:** Synthetic offline execution mode enabling end-to-end testing, training, and UI verification without API credentials or network access.
- **Dynamic Depth Policies:**
  - **Quick:** 8 calls, 2,400 max output tokens/call, 2 candidates / 1 alternative, 0 revision cycles, no prior-work retrieval.
  - **Standard:** 10 calls, 2,400 max output tokens/call, 3 candidates / 2 alternatives, 1 skeptical revision cycle, prior-work retrieval enabled.
  - **Deep:** 24 calls, 4,800 max output tokens/call, 5 candidates / 3 alternatives, up to 3 skeptical revision cycles, prior-work retrieval enabled.

### Epistemics & Traceability
- **Strict Epistemic Taxonomy:** Distinct, validated models for Premises, Evidence, Derived Claims, and Exploratory Items (Hypotheses, Open Questions).
- **Domain-Owned Evidence Verification:** Evidence verification status (`unverified`, `source_anchored`, `user_attested`) cannot be set or spoofed by model outputs.
- **Acyclic Derivation DAG:** Epistemic dependency validation guaranteeing that derived claims and exploratory items form an acyclic directed graph.
- **Skeptical Revision & Lineage Tracking:** Hypotheses retired by skeptical challenges remain in historical records as superseded items, excluded from future claims and model prompts while retaining explicit revision lineages.
- **Surviving Action Binding:** Empirical action proposals are strictly bound to hypotheses that survived skeptical review; no surviving hypothesis yields an explicit no-test outcome.

### Safety, Privacy & Persistence
- **Scoped Live Budget Batches (`ApprovalBatch`):** Live execution approvals bind to immutable displayed ceilings; unused calls are never banked.
- **Durable Pre-Call Markers & Interruption Recovery:** Live specialist calls record a durable pre-call attempt marker (`PendingModelAttempt`) before crossing provider boundaries. If a hard stop, cancellation, or save failure occurs, recovery halts automatic replay, reports the unconfirmed spend, and requires a fresh bounded approval before retrying live (or explicit local preview continuation).
- **Strict Source Isolation & Safe Ingestion:** Local primary sources require affirmative consent before transmission; per-call input text capped at 40,000 characters; files open with non-blocking flags to immediately reject FIFOs and named pipes without hanging.
- **Zero Secret Leakage:** Complete exclusion of API credentials from logs, SQLite projections, Markdown records, error messages, and trace artifacts.
- **Canonical Markdown & Disposable SQLite:** Markdown files with embedded versioned JSON blocks act as the single source of truth; SQLite acts solely as a disposable, rebuildable search index.
- **Accessible & Safe Reporting:** Shareable HTML and Kids HTML reports scrub local file paths, API receipts, and raw JSON records, featuring embedded print styles.

---

## Milestone 2: Post-v1 Hardening & Deeper Grounding (Near-Term)

Focus: Enhancing empirical precision, local editing workflows, and platform compatibility.

- [x] **Source-Span Anchoring:**
  - Ground evidence items to specific byte, character, and line ranges within ingested `.md`/`.txt` primary sources.
  - Provide visual highlight citations in the Streamlit reader.
- [x] **Empirical Result Ingestion:**
  - Add `forge record-result <inv_id>` command to document real-world experimental results back into the case file.
  - Support updating hypothesis confidence based on observed experimental results.
- [ ] **Interactive Record Correction (`forge repair` / `forge edit`):**
  - Tooling to safely correct premises or typos in canonical Markdown files while re-validating schema, hashes, and DAG acyclicity.
- [ ] **Platform Portability (Windows Support):**
  - Replace Unix-specific `fcntl` process locking with cross-platform file locking (`portalocker` or platform-agnostic file lock strategy).
- [ ] **Structured Data Exports:**
  - Export investigation graphs to structured JSON, JSON-LD, and CSV for downstream scientific tools and graph visualization.

---

## Milestone 3: Advanced Epistemics & Evaluation (Medium-Term)

Focus: Autonomous calibration, model compatibility checks, and quantitative reasoning evaluation.

- [ ] **Live Provider Probing (`forge probe`):**
  - Automated pre-flight check to verify configured model endpoints, JSON-schema mode support, and token limits before launching live investigations.
- [ ] **Token-Aware & Cost-Aware Budgeting:**
  - Track prompt token usage alongside output tokens to provide live estimated dollar costs based on current OpenRouter pricing.
- [ ] **Dynamic Source Mutation Handling:**
  - Detect changes to linked local primary sources and prompt the operator for re-verification and consent rather than failing abruptly on hash mismatch.
- [ ] **Benchmarking & Evaluation Suite:**
  - Systematic benchmarks comparing multi-specialist First-Principles Forge chains against single-prompt foundation models on scientific inference, fallacy detection, and hypothesis calibration.

---

## Milestone 4: Collaboration & Ecosystem (Long-Term / Exploratory)

Focus: Team workflows, multi-case syntheses, and external tool integration.

- [ ] **Multi-Case Synthesis:**
  - Ingest multiple prior investigations as evidence to synthesize cross-domain meta-investigations.
- [ ] **Lab Notebook & Tool Integrations:**
  - Integration with Jupyter notebooks, Obsidian, and standard electronic lab notebooks (ELN).
- [ ] **Self-Hosted Multi-User Architecture (Optional):**
  - Evaluated only if multi-user workflows become an explicit organizational requirement; version 1 remains strictly single-user and local-first.
