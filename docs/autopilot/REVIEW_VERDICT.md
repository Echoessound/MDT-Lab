# Latest Antigravity Architect Review Verdict

- **Reviewed At**: `2026-12-16T00:11:23+08:00`
- **Work Package**: `WP-2` — Complete Plan §6.3 metrics, expected_conflicts scoring, and stratified LaTeX/eval tables
- **Verdict**: `READY_FOR_REVIEW`
- **Commit SHA**: `81de59e`

# Architect Review Verdict: `WP-2` (`READY_FOR_REVIEW`)

## 1. Decision Summary
- **Active Work Package**: `WP-2` — *Complete Plan §6.3 metrics, `expected_conflicts` scoring, and stratified LaTeX/eval tables* (Attempt `1/2`, Codex exit code `0`)
- **Verdict**: **`READY_FOR_REVIEW`** (0 `BLOCK`, 0 `P0`, 0 `P1`; all offline backend, targeted, repro, and frontend checks passed)
- **Next Work Package**: **`WP-3`** — *Multi-archive batch merging, full 9-file §6.4 pack, interleaving, rule-hints ablation & role config*

## 2. Verification & Parallel Review Synthesis

| Gate / Reviewer | Status | Observed Evidence |
| --- | --- | --- |
| Offline Full Pytest | **PASS** | `-k 'not test_api_starts_reuses_and_reopens_local_mongodb'`: **361 passed, 17 skipped, 1 deselected** in 22.30s |
| WP-2 Targeted Pytest | **PASS** | `test_evaluation_statistics.py`, `test_llm_archive_evaluation.py`, `test_offline_llm_repro_pack.py`: **25 passed** in 1.60s |
| ACRIN Dev Repro Script | **PASS** | `outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py` exited `0` (43 families, 549 dev cutoffs, 4,392 paired rows; SHA-256 verified for `paired_results.csv` and `summary.json`) |
| Frontend Check | **PASS** | `npm --prefix /Users/echo/真正的代码库/毕业论文/mdt-demo/frontend run check` exited `0`: `tsc --noEmit` passed, `check-ui-standards.mjs` 0 violations, `vitest` 6 files / 34 tests passed |
| Code & Contract Reviewer | **PASS** (`0` findings) | Verified `BlindAnnotationInput.expected_conflicts` backward compatibility (`None` default vs explicit `[]`), immutable 8-method `METHOD_ORDER`, 33-col `_build_scores_csv`, 13-col `_build_error_analysis_csv`, `protocol_version` (`"mdt-library-eval-v3"` / `"mock-matrix-v2"`), 4-file `export_paper_artifacts` / `--llm-archive` compatibility, shared helper extraction (`conflict_fact_keys`, `conflict_evidence_pairs`, `_SetEvalCounts`, `_EvaluationBucket`, `_ConflictReadout`), and UI guardrails (74 targeted tests). |
| Temporal & Clinical Safety Auditor | **PASS** (`0` findings) | Verified strict `freeze_context` cutoff and `unplaced_records=[]` isolation, intact DICOM `0x0010` PII stripping in `media_store.py`, zero free-text/secret leakage in `validation_telemetry` / summaries / CSVs / LaTeX tables, zero `test` holdout evaluation (`test_scenarios_evaluated: 0`), and all 9 `SHA256SUMS` manifests intact (103 safety/eval tests passed). |
| Statistical & Thesis Reviewer | **PASS** (`2` P2) | Verified Plan §6.1–§6.4 & G01–G07 rigor: `case_family_id` cluster bootstrap CIs & McNemar guards, planned vs evaluable denominators (`NO_OUTPUT`, `failure_rate`, `no_output_rate`), unknown usage rates, temporal coverage/leak rates, `expected_conflicts` empty-set (`None` on `0/0` + `exact_match_rate`) and Chinese/biomarker/undirected-pair normalization, and stratified tables. Non-blocking P2s: (1) [evaluation.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/evaluation.py#L400-L401) `_ConflictReadout.mismatch` vs `_summarize_reference_sets` on unexpected pairs when `expected_conflicts=[]`; (2) [llm_benchmark.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/llm_benchmark.py#L216-L342) omitting top-level `initial_conflicts` / `conflict_evidence_pairs` (covered via `report` fallback). |

## 3. Transition to `WP-3`
Per [BOARD.json](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/docs/autopilot/BOARD.json) and [毕业设计现状、目标与实施计划.md](file:///Users/echo/真正的代码库/毕业论文/毕业设计现状、目标与实施计划.md) (§1 line 49, §5 `S6`, §6.2, §6.4), `WP-3` is the next `queued` work package. Code inspection of the `WP-3` target files highlighted five critical invariants built into the `WP-3` brief:
1. Existing tests in [test_offline_llm_repro_pack.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/tests/test_offline_llm_repro_pack.py#L61) and [test_evidence_ablation.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/tests/test_evidence_ablation.py#L206) require `--llm-archive` to keep emitting the 4-file layout by default, so the full 9-file §6.4 pack must be gated behind an explicit `--full-repro-pack` / `full_repro_pack=True` opt-in.
2. Multi-archive merging in [archived_scoring.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/archived_scoring.py) must allow compatible split batches like `acrin_unseen_dev_deepseek_pilot_v1` + `acrin_unseen_dev_deepseek_calibration_v1` (which match on `execution_source`, `split_filter`, `model`, `prompt_version`, `response_format_mode`, `thinking_mode`, `temperature`, `max_output_tokens_per_request`, `repeat_index`) while strictly rejecting duplicate `scenario_id`s, mixed `dev`/`test` splits, mismatched models/settings, or `test` holdouts under `--include-evidence-ablation`.
3. Method interleaving (`--interleave`) must use a deterministic `hashlib.sha256`-seeded order per `(seed, repeat_index, scenario_id)` rather than Python's randomized `hash()`, preserving `llm_checkpoint.py` resume compatibility and canonical `methods` ordering.
4. Rule-hints ablation (`--rule-hints off`) belongs in [llm_benchmark.py](file:///Users/echo/真正的代码库/毕业论文/mdt-demo/src/mdt_demo/research/llm_benchmark.py) (withholding `required_fields`, `required_evidence_ids`, `missing_information` from the model prompt payload and `model_calls[*]["input"]`) so `engine.py`'s safety gate and existing callers stay untouched.
5. Heterogeneous role overrides (`--role-config`) must forbid raw `api_key` values in config JSON (reading keys via `api_key_env`), validate every role with `LLMConfigInput`, and share unified `attempt_log`/`candidate_log` and trajectory-wide checkpoint meter updates via a `RoleLLMDispatcher` wrapper.

## Blocking Issues
- None

## Recommendations
- In WP-3 (`llm_benchmark.py`), emit `initial_conflicts`, `initial_conflict_fact_keys`, `conflict_evidence_pairs`, and `initial_conflict_evidence_pairs` at the top level of `_single_llm_b0` and `_llm_trajectory` to achieve full trajectory parity with `engine.py` and `workflow_designer.py` (resolving the Statistical Reviewer's P2 note).
- In WP-3 (`archived_scoring.py:88`), harden `report.get("routing", {}).get("selected_agents")` to `(report.get("routing") or {}).get("selected_agents")` and add test assertions for `split_filter == "test"` rejection and multi-family `B3_vs_A5` cluster bootstrap CIs.
- In a future cleanup pass on `src/mdt_demo/research/evaluation.py:400-401`, align `_ConflictReadout.mismatch` pair comparison with `_summarize_reference_sets` (`bool(self.reference_pairs) or not self.reference_facts`) so archives emitting unexpected `conflict_evidence_pairs` on explicit `expected_conflicts=[]` also flag `conflict_mismatch`.
