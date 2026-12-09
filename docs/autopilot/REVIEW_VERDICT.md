# Latest Antigravity Architect Review Verdict

- **Reviewed At**: `2026-12-10T06:17:36+08:00`
- **Work Package**: `WP-1` — Sanitized first-attempt candidate telemetry & offline A5 evidence-check ablation
- **Verdict**: `READY_FOR_REVIEW`
- **Commit SHA**: `438fe77`

# Architect Review Verdict: `WP-1` (`READY_FOR_REVIEW`)

## 1. Decision Summary
- **Active Work Package**: `WP-1` — *Sanitized first-attempt candidate telemetry & offline A5 evidence-check ablation* (Attempt `1/2`, Codex exit code `0`)
- **Verdict**: **`READY_FOR_REVIEW`** (0 `BLOCK`, 0 `P0`, 0 `P1`; all offline backend, targeted, repro, and frontend checks passed)
- **Next Work Package**: **`WP-2`** — *Complete Plan §6.3 metrics, `expected_conflicts` scoring, and stratified LaTeX/eval tables*

## 2. Verification & Parallel Review Synthesis

| Gate / Reviewer | Status | Observed Evidence |
| --- | --- | --- |
| Offline Full Pytest | **PASS** | `-k "not test_api_starts_reuses_and_reopens_local_mongodb"`: **349 passed, 17 skipped, 1 deselected** |
| WP-1 Targeted Pytest | **PASS** | **78 passed** (`tests/test_evidence_ablation.py`, `test_research_provider.py`, `test_g01_readiness.py`, `test_offline_llm_repro_pack.py`, `test_evaluation_statistics.py`) |
| ACRIN Dev Repro Script | **PASS** | `outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py` exited `0` (43 case families, 549 dev cutoffs, 4,392 paired rows; byte-for-byte SHA-256 preserved) |
| Frontend Check | **PASS** | `npm --prefix frontend run check` exited `0`: `tsc --noEmit` passed, `check-ui-standards.mjs` 0 violations, `vitest` 6 files / 34 tests passed |
| Code & Contract Reviewer | **PASS** (`1` P2) | Verified sanitized attempt-1 capture (`current_attempt == 1` in `finally`), call alignment in `B0`/`_llm_trajectory`, frozen 8-method `METHOD_ORDER` / 33-col `scores.csv`, conditional `B3_vs_A5`, and 4-file `--llm-archive` layout. Non-blocking P2 at [archived_scoring.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/archived_scoring.py#L88) (`(report.get("routing") or {}).get("selected_agents")` defensive handling). |
| Safety Audit Reviewer | **PASS** (`0` findings) | Verified strict `freeze_context` cutoff and `unplaced_records=[]` isolation, intact DICOM `0x0010` stripping, zero free-text/secret/HTTP-body leakage in `candidate_log`, `dev`-only guard on `include_evidence_ablation`, and clean `outputs/experiments/*` + `SHA256SUMS`. |
| Statistical & Thesis Reviewer | **PASS** (`2` P2) | Verified §6.1–§6.4 & G01–G07 alignment, `case_family_id` cluster bootstrap / `repeated_family` McNemar gating on `B3_vs_A5`, and explicit denominator/replay limitation reporting in `provenance["evidence_ablation"]`. Non-blocking P2s: optional extra assertions for `split_filter == "test"` rejection and multi-family `B3_vs_A5` clustering in [test_evidence_ablation.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/tests/test_evidence_ablation.py#L187-L245), and `EXTENDED_METHOD_ORDER` awaiting downstream opt-in consumer. |

## 3. Transition to `WP-2`
Based on [BOARD.json](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/docs/autopilot/BOARD.json) and [毕业设计现状、目标与实施计划.md](file:///Users/echo/真正的代码库/毕业论文/毕业设计现状、目标与实施计划.md) §6.3, `WP-2` is the next `queued` work package. Cross-checking current code revealed three key design constraints incorporated directly into the `WP-2` Codex brief:
1. [outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py#L74-L121) verifies `paired_results.csv` and `summary.json` byte-for-byte, requiring `METHOD_ORDER`, `_build_scores_csv`'s 33 columns, `evaluate_library`'s `"protocol_version": "mdt-library-eval-v3"`, and `evaluate_ablation_matrix`'s `"protocol_version": "mock-matrix-v2"` to stay frozen.
2. [experiments.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/experiments.py#L177) currently drops `"expected_conflicts"` in `ignored_extra`, and [evaluation.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/evaluation.py#L38-L50) omits `expected_conflicts` from `BlindAnnotationInput` (defaulting it to `None` avoids penalizing legacy annotations that never collected conflicts while enabling rigorous P/R/F1 + undirected-pair + empty-set scoring whenever `expected_conflicts` is provided).
3. Mock trajectories in [engine.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/engine.py#L306-L327) and [workflow_designer.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/workflow_designer.py#L486-L505) need parity fields (`cited_evidence_ids`, `initial_conflicts`, `conflict_fact_keys`, `conflict_evidence_pairs`) so `evaluate_library` can score key-evidence recall, conflict detection, and discussion conflict resolution uniformly across both Mock and LLM matrices alongside the remaining §6.3 metrics and stratified evaluation/LaTeX tables.


## Blocking Issues
- None

## Recommendations
- In WP-3 (when archived_scoring.py is in target_files), harden archived_scoring.py:88 from report.get("routing", {}).get("selected_agents") to (report.get("routing") or {}).get("selected_agents") so malformed archives with explicit routing=None return missing_archived_call_context instead of raising AttributeError.
- In a follow-up test pass or WP-3, consider adding explicit assertions in tests/test_evidence_ablation.py for score_llm_archive(..., include_evidence_ablation=True) rejecting split_filter=="test" with ValueError and multi-family B3_vs_A5 cluster bootstrap CI aggregation.
- Keep EXTENDED_METHOD_ORDER in evaluation.py unused by default 8-method METHOD_ORDER until an explicit opt-in extended method summary table is wired without altering frozen 8-method CSV/JSON outputs.
