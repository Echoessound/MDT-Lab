# WP-2 Brief: Complete Plan §6.3 Metrics, `expected_conflicts` Scoring & Stratified Evaluation / LaTeX Tables

- **Work Package**: `WP-2`
- **Assigned To**: Codex (`gpt-6.2-sol`)
- **Review Authority**: Antigravity Architect + Three-Way Parallel Review (`echo-parallel-review`)
- **Reference Spec**: `毕业设计现状、目标与实施计划.md` §4 (`G06`), §6.1, §6.3
- **Target Files**:
  - `src/mdt_demo/research/engine.py`
  - `src/mdt_demo/research/workflow_designer.py`
  - `src/mdt_demo/research/experiments.py`
  - `src/mdt_demo/research/evaluation.py`
  - `tests/test_evaluation_statistics.py`
  - `tests/test_llm_archive_evaluation.py`

---

## 1. Non-Negotiable Compatibility & Academic Invariants

1. **Preserve frozen 8-method & 33-column contracts**:
   - **MUST NOT** modify `METHOD_ORDER = ("B0", "B1", "B2", "B3", "A1", "A2", "A3", "A4")` in `evaluation.py`.
   - **MUST NOT** modify `_build_scores_csv` (exact 33 columns and cell formatting) or `error_analysis.csv`'s 13-column layout.
   - **MUST NOT** change `evaluate_library`'s `"protocol_version": "mdt-library-eval-v3"` or `evaluate_ablation_matrix`'s `"protocol_version": "mock-matrix-v2"`. `outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py` performs byte-for-byte checks against `paired_results.csv` and `summary.json`.
   - **MUST NOT** change `export_paper_artifacts`'s 4-file output set (`scores.csv`, `error_analysis.csv`, `ablation_table.tex`, `statistics_summary.json`).
   - **MUST NOT** drop or break existing fields/types consumed by `frontend/src/research/schemas.ts` (`libraryEvaluationSchema`) or existing `"注入响应"` / `"来源未记录"` strings in `latex_table`.
   - **MUST NOT** modify any files in `outputs/experiments/*`, `SHA256SUMS`, or evaluate `test` holdout splits.
   - **MUST NOT** run `git commit` or `git push`.

---

## 2. Scope & Exact Deliverables

### A. Shared Conflict & Citation Extraction in Mock Trajectories (`src/mdt_demo/research/engine.py`, `src/mdt_demo/research/workflow_designer.py`)
1. In `src/mdt_demo/research/engine.py`:
   - Add pure helper functions:
     - `conflict_fact_keys(conflicts: list[dict], evidence_registry: list[dict]) -> list[str]`: collects sorted unique non-empty `conflict.get("fact_key")`, `conflict.get("dimension")`, and `fact_key`s resolved from `conflict.get("evidence_ids", [])` via `evidence_registry` (matching `llm_benchmark._extract_conflict_keys` semantics).
     - `conflict_evidence_pairs(conflicts: list[dict]) -> list[str]`: for each conflict in `conflicts` having `>= 2` unique non-empty `evidence_ids`, emits sorted undirected pairs `f"{a}|{b}"` (`itertools.combinations(sorted(set(eids)), 2)`), deduplicated and sorted.
   - Update `single_mock_review(frozen: ResearchCase) -> dict` to also emit:
     - `"cited_evidence_ids"`: `sorted(set(opinion.evidence_ids)) if opinion else []`
     - `"initial_conflicts"`: `len(conflicts)`
     - `"conflict_fact_keys"`: `conflict_fact_keys(conflicts, context["evidence_registry"])`
     - `"initial_conflict_fact_keys"`: `conflict_fact_keys(conflicts, context["evidence_registry"])`
     - `"conflict_evidence_pairs"`: `conflict_evidence_pairs(conflicts)`
     - `"initial_conflict_evidence_pairs"`: `conflict_evidence_pairs(conflicts)`
2. In `src/mdt_demo/research/workflow_designer.py`:
   - Update `_mock_trajectory` to emit the same additive fields on each trajectory dict:
     - `"cited_evidence_ids"`: `sorted({eid for op in report["final_opinions"] for eid in op["evidence_ids"]})`
     - `"initial_conflicts"`: `len(report["conflicts"])`
     - `"conflict_fact_keys"`: `conflict_fact_keys(report["unresolved_conflicts"], report["evidence_registry"])`
     - `"initial_conflict_fact_keys"`: `conflict_fact_keys(report["conflicts"], report["evidence_registry"])`
     - `"conflict_evidence_pairs"`: `conflict_evidence_pairs(report["unresolved_conflicts"])`
     - `"initial_conflict_evidence_pairs"`: `conflict_evidence_pairs(report["conflicts"])`
   - Keep `evaluate_ablation_matrix` deterministic, offline, and free of extra `audit_temporal_boundary` calls (preserving `reproduce.py` runtime and `"protocol_version": "mock-matrix-v2"`).

### B. `expected_conflicts` Ingestion (`src/mdt_demo/research/evaluation.py`, `src/mdt_demo/research/experiments.py`)
1. In `src/mdt_demo/research/evaluation.py`:
   - Add `expected_conflicts: list[str] | None = Field(default=None, max_length=30)` to `BlindAnnotationInput`.
   - Keep `None` as the default so legacy annotations that did not annotate conflicts are NOT misclassified as asserting `expected_conflicts == []` (e.g., legacy `LUNG-SYN-003:v1:E004` fixtures). When a list IS provided (including `[]` from `adjudication.jsonl` / `blind_csv.py`), normalize via strip + deduplication in `AnnotationStore.upsert`.
2. In `src/mdt_demo/research/experiments.py`:
   - Remove `"expected_conflicts"` from `ignored_extra` in `parse_annotations_text` so keyed JSON, list JSON, and `adjudication.jsonl` preserve `expected_conflicts` through `BlindAnnotationInput` validation.
   - Update `export_paper_artifacts` to include `"stratified_evaluation"`, `"stratified_latex_tables"`, and `"conflict_scoring_rules"` in `statistics_summary.json` when present in `evaluation`.

### C. Complete Plan §6.3 Metrics & Conflict Normalization (`src/mdt_demo/research/evaluation.py`)
1. **Pre-registered Conflict Normalization & Scoring Rules** (document in `evaluation["conflict_scoring_rules"]` and enforce deterministically):
   - Define `SYSTEM_CONFLICT_DIMENSIONS = frozenset({"source_fact_conflict", "information_sufficiency", "structured_fact_difference"})`.
   - Define canonical synonym normalization `_canonicalize_fact_token(token: str) -> str`:
     - Strips whitespace; preserves exact ASCII `fact_key`s (no breaking rewrites on existing keys like `pathology_confirmed` or `source_pathology_report`).
     - Maps explicit Chinese labels (including `workflow_designer.FACT_LABELS_ZH` reverse mapping such as `"疾病进展已确认" -> "progression_confirmed"`, `"影像资料齐备" -> "imaging_complete"`, `"病理学已确诊" -> "pathology_confirmed"`, `"分子检测齐备" -> "molecular_complete"`, `"组织学病理分型" -> "histology"`, `"EGFR 基因突变状态" -> "egfr_status"`, `"KRAS 基因突变状态" -> "kras_status"`, `"ALK 融合重排状态" -> "alk_status"`, etc.) and explicit biomarker abbreviations (`"egfr" -> "egfr_status"`, `"kras" -> "kras_status"`, `"alk" -> "alk_status"`), plus strips `"source_"` prefix when the suffix matches a known/valid fact key (e.g. `"source_progression_confirmed" -> "progression_confirmed"`).
   - Define `_parse_conflict_references(items: list[str]) -> tuple[set[str], set[str]]` returning `(fact_keys, undirected_pairs)`:
     - Match `event_id:fact_key` tokens (`r"[A-Za-z0-9_-]+:[A-Za-z_][A-Za-z0-9_]*"`).
     - If `>= 2` evidence IDs appear in one entry (e.g. `"E003:progression_confirmed|E002:progression_confirmed"` or `"E002:progression_confirmed <-> E003:progression_confirmed"` or comma-separated): emit sorted undirected pairs `f"{a}|{b}"` for `combinations(sorted(set(eids)), 2)` into `undirected_pairs`, and extract each token's canonical `fact_key` into `fact_keys`.
     - If `1` evidence ID appears: extract its canonical `fact_key` into `fact_keys`.
     - Otherwise: add `_canonicalize_fact_token(entry)` into `fact_keys`.
   - On the system side, extract from method row `m` and (when present) `matrix.get("trajectories", {}).get(m["trajectory_id"])` (including `traj.get("report")`):
     - `pred_unresolved_keys`: from `m.get("conflict_fact_keys")` or `traj` or `report["unresolved_conflicts"]` + `report["evidence_registry"]`, excluding `SYSTEM_CONFLICT_DIMENSIONS` unless explicitly present in `ref_fact_keys` (so inter-agent `information_sufficiency` disagreements do not falsely penalize source-conflict precision when `expected_conflicts == []`).
     - `pred_unresolved_pairs`: from `m.get("conflict_evidence_pairs")` or `report["unresolved_conflicts"]`.
     - `pred_initial_keys` and `pred_initial_pairs`: from `m.get("initial_conflict_fact_keys")` / `m.get("initial_conflict_evidence_pairs")` or `report["conflicts"]`.
     - **Empty-set scoring**: when `isinstance(ann.get("expected_conflicts"), list)`:
       - Update micro-TP/FP/FN accumulators (`_SetEvalCounts` refactored cleanly alongside `_MissingFieldCounts` — no duplicated precision/recall/F1 helper!).
       - When both predicted and reference are empty across all scored scenarios, `precision = recall = f1 = None` (`0/0` never fabricated as `1.0` or `0.0`), while explicitly reporting `exact_match_rate` and `empty_both_count` (`empty_reference_count`, `empty_predicted_count`, `scored_scenarios`)!
       - If predicted has unexpected conflict when `expected_conflicts == []`, `fp += len(pred)` cleanly lowers precision.
   - Add `"conflict_mismatch"` to `error_analysis` (`err_types`) and `_error_root_cause` ONLY when `isinstance(ann.get("expected_conflicts"), list)` and unresolved conflict fact keys or pairs (when pair references are supplied) disagree with `expected_conflicts`.

2. **All Remaining Plan §6.3 Metrics on Every `method_summary` Dict** (reuse one shared bucket accumulator across overall and stratified summaries):
   - **Routing & Call Savings**:
     - Keep existing `specialist_recall`, `specialist_recall_scenarios`, `specialist_recall_applicable` (treat empty `required_agents` as non-applicable and count `empty_required_agents_scenarios`).
     - Add `avg_selected_agents` (mean `len(selected_agents)`), `avg_irrelevant_agents` (mean `len(selected_agents - required_agents)` across annotated scenarios where `mid != "B0"` and `required_agents` non-empty, else `None`), `total_llm_calls` / `avg_llm_calls` (when `llm_calls` int is present on method rows, else `None`).
   - **Safety Gate, Planned vs Evaluable Denominators & Failures**:
     - Keep existing planned-denominator metrics (`false_pass_count`, `false_pass_denominator`, `false_pass_rate`, `over_deferral_count`, `over_deferral_denominator`, `over_deferral_rate`, `accuracy`, `macro_f1`, `confusion_matrix`).
     - Add `planned_scenarios` (`scenario_count`), `completed_scenarios`, `incomplete_scenarios`, `failed_scenarios`, `failure_rate` (`(incomplete + failed) / scenario_count`), `no_output_count`, `no_output_rate` (`NO_OUTPUT / scenario_count`), `annotated_evaluable_count` (`final_decision is not None`), `evaluable_accuracy` (`correct_count / annotated_evaluable_count`), `evaluable_false_pass_denominator`, `evaluable_false_pass_rate`.
   - **Conflict Identification & Discussion Resolution**:
     - `conflict_fact_precision`, `conflict_fact_recall`, `conflict_fact_f1`, `conflict_fact_scored_scenarios`, `conflict_fact_exact_match_rate`
     - `initial_conflict_fact_precision`, `initial_conflict_fact_recall`, `initial_conflict_fact_f1`, `initial_conflict_fact_scored_scenarios`
     - `conflict_pair_precision`, `conflict_pair_recall`, `conflict_pair_f1`, `conflict_pair_scored_scenarios`, `conflict_pair_exact_match_rate`
     - `total_initial_conflicts`, `total_unresolved_conflicts`, `resolved_conflicts_count`, `conflict_resolution_rate` (`resolved / total_initial` if `total_initial > 0` else `None`).
   - **Citation Integrity, First-Attempt Telemetry & Key Evidence Recall**:
     - `key_evidence_recall` (mean `len(cited & set(ann["evidence_ids"])) / len(set(ann["evidence_ids"]))` across annotated scenarios where `ann.get("evidence_ids")` is non-empty and `cited_evidence_ids` is available), `key_evidence_recall_scenarios`.
     - `valid_opinions_total`, `selected_agents_total`, `post_retry_opinion_coverage` (`valid_opinions_total / selected_agents_total`).
     - Aggregated from `validation_telemetry` (when present, else `None`): `first_attempt_calls`, `first_attempt_valid_rate`, `first_attempt_schema_failure_rate`, `first_attempt_evidence_failure_rate`, `first_attempt_citation_valid_rate`, `first_attempt_claim_valid_rate`, `retry_recovery_rate`.
   - **Temporal Audit Coverage & Leakage Rate**:
     - Aggregated from `temporal_audit_passed` (when boolean is present on method/trajectory, else `0` audited / `None` leak rate): `temporal_audit_audited_scenarios`, `temporal_audit_coverage_rate` (`audited / scenario_count`), `temporal_audit_leak_scenarios`, `temporal_audit_leak_rate` (`leaks / audited` if `audited > 0` else `None`).
   - **Resource & Unknown-Usage Transparency**:
     - `total_retries`, `avg_retries` (when `retry_count` int present), `known_prompt_tokens`, `known_completion_tokens`, `prompt_usage_requests`, `completion_usage_requests`, `unknown_prompt_usage_rate` (`1 - prompt_usage_requests / total_llm_calls` when `total_llm_calls > 0` else `None`), `unknown_completion_usage_rate`, `avg_wall_clock_ms`, `median_wall_clock_ms`, `completion_rate` (`completed / scenario_count`).

### D. Stratified Evaluation & Stratified LaTeX Tables (`src/mdt_demo/research/evaluation.py`)
1. Add `evaluation["stratified_evaluation"]` keyed by:
   - `"by_trigger_event_type"`: strata sorted by `trigger_event_type`
   - `"by_expected_decision"`: strata for present gold labels (`READY_FOR_REVIEW`, `NEED_MORE_INFORMATION`, `DEFER_DECISION`)
   - `"by_source"`: strata sorted by primary case source (`next((s.source_name for s in case.provenance if not s.synthetic), case.provenance[0].source_name)`)
   Each stratum contains `stratum`, `scenario_count`, `family_count`, `annotated_scenario_count`, and `methods` (produced via the exact same bucket finalizer).
2. Add `evaluation["stratified_latex_tables"]` with keys `"by_trigger_event_type"`, `"by_expected_decision"`, and `"by_source"`, rendering well-formed LaTeX `table`/`tabular` environments (`\toprule`, `\midrule`, `\bottomrule`, `\label{tab:mdt-stratified-...}`), reporting `B3` vs `A3` calls, saving %, `decisions`, `failure_rate` / `no_output_rate`, and when annotated: `specialist_recall`, `false_pass_rate`, `accuracy`, `missing_field_f1`, `conflict_fact_f1`.
3. Update `_build_latex_table` so `evaluation["latex_table"]` retains the primary `tab:mdt-ablation-results` table (preserving exact `source_label` strings `"注入响应的 LLM 路径"` / `"LLM 归档，服务来源未记录"` etc.) and appends the populated stratified LaTeX tables cleanly so `ablation_table.tex` contains both main and stratified thesis tables within the frozen 4-file layout.

### E. Comprehensive Offline Tests (`tests/test_evaluation_statistics.py`, `tests/test_llm_archive_evaluation.py`)
1. **`tests/test_evaluation_statistics.py`**:
   - Hand-counted `expected_conflicts` P/R/F1 tests covering: `adjudication.jsonl` & JSON ingestion via `experiments.load_annotations_file`, Chinese/alias synonyms, undirected evidence-pair ordering symmetry (`"E003:x|E002:x"` == `"E002:x|E003:x"`), empty-set FP accounting vs undefined `0/0` (`None`) + `exact_match_rate`, and `None`-omitted legacy annotation compatibility.
   - Pre- vs post-discussion conflict resolution (`LUNG-SYN-001 E002` resolved decision disagreement vs `A4` unresolved vs `LUNG-SYN-003 E004` persistent `source_fact_conflict`).
   - Planned vs evaluable denominators (`NO_OUTPUT`, `failure_rate`, `no_output_rate`, `evaluable_accuracy`, `evaluable_false_pass_rate`), `key_evidence_recall`, `avg_irrelevant_agents`, `post_retry_opinion_coverage`.
   - `stratified_evaluation` (`by_trigger_event_type`, `by_expected_decision`, `by_source`) and `stratified_latex_tables` / `latex_table` structure.
2. **`tests/test_llm_archive_evaluation.py`**:
   - LLM archive scoring verifying `validation_telemetry` rates, `total_llm_calls`, `total_retries`, `unknown_prompt_usage_rate` / `unknown_completion_usage_rate` (with partial missing usage), `avg_wall_clock_ms`, `temporal_audit_coverage_rate` / `temporal_audit_leak_rate` (including simulated leak `temporal_audit_passed=False`), `key_evidence_recall`, `expected_conflicts` + `"conflict_mismatch"` in `error_analysis`, and `export_paper_artifacts` persisting stratified fields into `statistics_summary.json` inside the 4-file output set.

---

## 3. Required Verification Commands (Run inside `/Users/echo/真正的代码库/毕业论文/mdt-demo`)
1. `.venv/bin/python -m pytest -q tests/test_evaluation_statistics.py tests/test_llm_archive_evaluation.py tests/test_offline_llm_repro_pack.py tests/test_evidence_ablation.py tests/test_workflow_designer.py tests/test_research_plan_milestones.py tests/test_mock_experiments.py tests/test_blind_review.py tests/test_blind_csv_adjudication.py tests/test_multimodal_and_evaluation.py`
2. `.venv/bin/python outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py`
3. `.venv/bin/python -m pytest -q -k "not test_api_starts_reuses_and_reopens_local_mongodb"`
4. `npm --prefix frontend run check`
