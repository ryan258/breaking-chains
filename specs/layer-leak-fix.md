# Feature: Infrastructure never imports the application layer

## Goal
Make `gateways/` and `persistence/` depend only on `domain/`, so any agent can swap a gateway or the store without touching the orchestrator, and let a wall prove it.

## Who uses it, when
Ryan or an agent, any time they change a gateway, the store, or the orchestrator.

## Constraints
- Structure only. Nothing a user sees changes. `docs/spec.md` stays as it is.
- Move code, don't rewrite it. Each type keeps its name and fields.
- One import path per type. No re-export shims.
- Follow this repo's CLAUDE.md: run GitNexus `impact` on each moved symbol first. Do requirement 4 with GitNexus `rename`, not find-and-replace.
- Allow-list: `domain/decisions.py` and `domain/model_calls.py` (new), `application/preview_runner.py` (moved), the 3 source files, and the import lines in the ~44 files that use them.

## Requirements
1. Move `application/decisions.py` to `domain/decisions.py` (it imports only `domain` and pydantic).
2. Move `ModelRole`, `ModelUsage` and `ModelReceipt` out of `gateways/model.py` into `domain/model_calls.py`. `ModelRequest`, `ModelResult` and the `ModelGateway` port stay where they are.
3. Move `gateways/fake.py` to `application/preview_runner.py`. It is a `SpecialistRunner`, not a model gateway.
4. Rename `_decision_prompt` to `checkpoint_decision_prompt`, so nothing imports a private function.
5. Add two walls to `pyproject.toml`: a `forbidden` contract (`forge.gateways` and `forge.persistence` may not import `forge.application` or `forge.roles`) and an `independence` contract (gateways and persistence stay apart).

## Acceptance Criteria
- WHEN `uv run lint-imports` runs, the system SHALL report all 5 contracts KEPT (3 existing, 2 new). Baseline: the 2 new contracts break today only through `gateways/fake.py` and `persistence/metadata.py` lines 15 and 28.
- WHEN the test suite runs without the browser tests, the system SHALL pass 258 tests (baseline 2026-12-20).
- WHEN the full suite runs, the system SHALL pass 300 tests. The 5 browser-test errors are allowed only while Playwright's Chromium is not installed.
- WHEN `src/`, `tests/` and `scripts/` are searched for `gateways.fake`, `application.decisions` or `_decision_prompt`, the system SHALL find no matches. (`docs/FABLE-REVIEW.md` and `docs/implementation-plan.md` keep their historical mentions.)
- IF the new wall is temporarily pointed at `forge.application` importing `forge.gateways`, THEN `lint-imports` SHALL report BROKEN (red check, then revert).

## Out of Scope
- Splitting the `roles/` ↔ `application/` cycle (`roles/*` imports `application.source_ingestion`; `application/specialists.py` imports `roles`). Park it as a spark.
- Moving `InvestigationRecord` and other record models out of `persistence/metadata.py`.
- Shrinking `orchestrator.py` (1,300+ lines).
- Installing Playwright browsers, and any change to behavior, prompts or saved-record format.

## Finish line
v1 = all 5 acceptance criteria pass. No date.
