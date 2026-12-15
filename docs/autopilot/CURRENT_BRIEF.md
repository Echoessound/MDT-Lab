# WP-3 Brief: Multi-Archive Batch Merging, Full 9-File §6.4 LLM Pack, Method Interleaving, Rule-Hints Ablation & Role Config

- **Work Package**: `WP-3`
- **Assigned To**: Codex (`gpt-6.2-sol`)
- **Review Authority**: Antigravity Architect + Three-Way Parallel Review (`echo-parallel-review`)
- **Reference Spec**: `毕业设计现状、目标与实施计划.md` §1 (model input / rule-hints boundary), §5 (`S6` method interleaving), §6.2 (heterogeneous role-model layer), §6.4 (9-file repro pack)
- **Target Files**:
  - `src/mdt_demo/research/archived_scoring.py`
  - `scripts/build_repro_pack.py`
  - `src/mdt_demo/research/llm_benchmark.py`
  - `scripts/run_llm_benchmark.py`
  - `tests/test_batch_repro_extensions.py`

---

## 1. Non-Negotiable Compatibility & Academic Invariants

1. **Preserve frozen defaults & existing tests**:
   - **MUST NOT** alter `METHOD_ORDER = ("B0", "B1", "B2", "B3", "A1", "A2", "A3", "A4")`, `_build_scores_csv` (33 columns), `_build_error_analysis_csv` (13 columns), `evaluate_library`'s `"protocol_version": "mdt-library-eval-v3"`, or `evaluate_ablation_matrix`'s `"protocol_version": "mock-matrix-v2"`.
   - **MUST NOT** change default 4-file output (`scores.csv`, `error_analysis.csv`, `ablation_table.tex`, `statistics_summary.json`) when calling `score_llm_archive(...)` or `build_repro_pack.py --llm-archive ...` **without** `--full-repro-pack` (`test_offline_llm_repro_pack.py`, `test_evidence_ablation.py`, and `test_blind_csv_adjudication.py` assert the 4-file default and byte-for-byte reproducibility).
   - **MUST NOT** change default execution order (`interleave=False`), default rule hints (`rule_hints="on"`), or single-config behavior when `--interleave`, `--rule-hints off`, or `--role-config` are omitted (`test_g01_readiness.py` and `test_research_plan_milestones.py` depend on these defaults).
   - **MUST NOT** modify `src/mdt_demo/research/engine.py`, `frontend/`, `outputs/experiments/*`, or `SHA256SUMS`, and **MUST NOT** score or export `test` holdouts or leak secrets/API keys/raw HTTP bodies into JSON, Markdown, or logs.
   - **MUST NOT** run `git commit` or `git push`.

---

## 2. Scope & Exact Deliverables

### A. Multi-Archive Merging & WP-1 P2 Hardening (`src/mdt_demo/research/archived_scoring.py`, `scripts/build_repro_pack.py`)
1. **Harden `derive_evidence_ablation_row` (WP-1 P2)**:
   - Update `archived_scoring.py:88` from `report.get("routing", {}).get("selected_agents")` to `(report.get("routing") or {}).get("selected_agents")` so archives with explicit `"routing": None` return `{"status": "not_applicable", "reason": "missing_archived_call_context"}` instead of raising `AttributeError`.
2. **Multi-archive input & strict compatibility validation**:
   - Update `score_llm_archive(archive_path: Path | Sequence[Path], ...)` (or normalize `archive_path` to `archive_paths: list[Path]`) and `build_repro_pack(..., llm_archive: Path | Sequence[Path] | None = None, full_repro_pack: bool = False)`.
   - In `scripts/build_repro_pack.py`, change `--llm-archive` to `action="append"` so passing it once (`--llm-archive a.json`) or multiple times (`--llm-archive a.json --llm-archive b.json`) both work seamlessly while preserving `Path | Sequence[Path]` compatibility in `build_repro_pack(...)`.
   - Validate each archive individually first (`protocol_version in {"llm-paired-batch-v1", "llm-paired-batch-v2"}`, `scenario_count == len(matrices)`, `dataset["selected_scenario_count"] == len(matrices)`, `batch_status in {"completed", "completed_with_failures"}`, `execution_mode == "llm"`, `include_evidence_ablation` `dev`-only guard: reject if **any** archive has `split_filter == "test"` or `source == "frozen_cohort"` with `split_filter != "dev"`).
   - Enforce cross-archive consistency when merging `>= 2` archives:
     - Reject overlapping `scenario_id` across archives (`ValueError`).
     - Reject inconsistent `execution_source` across archives.
     - Reject mixed dataset splits across archives (e.g., if specified `split_filter` values differ, or mixing `dev` and `test`; if `frozen_cohort` archives specify `dataset_manifest_sha256`, require matching manifest hashes).
     - Reject mismatched core experiment parameters across archives: `(model, base_url, response_format_mode, thinking_mode, prompt_version, temperature, max_output_tokens_per_request, repeat_index, rule_hints_mode, role_models, bool(interleave_methods))` (missing optional keys default consistently so legacy v1/v2 archives like `pilot_v1` + `calibration_v1` with matching model/settings merge cleanly).
     - Reconstruct `cases` per archive (supporting both embedded `frozen_case` v2 archives and legacy non-embedded v1 archives when `frozen_cohort` / `cohort_inputs` are supplied, rejecting conflicting `(case_id, version)` revisions via `digest`) and enforce consistent `case_family_id` per `case_id`.
   - Provenance formatting:
     - Single archive (`len(archive_paths) == 1`): keep `provenance["archive"]` and `provenance["results_sha256"]` unchanged for backward compatibility.
     - Merged archives (`len(archive_paths) > 1`): record `provenance["merged_archive_count"] = len(archive_paths)`, `provenance["archives"]` (per-archive metadata + individual `results_sha256` + `scenario_ids`), `provenance["results_sha256"] = digest([entry["results_sha256"] for entry in archive_entries])`, and set `provenance["archive"]` to shared settings + summed `scenario_count`, merged `batch_status`, and aggregated `suite_metrics` (`aggregate_usage_meters` + summed `wall_clock_ms`).

### B. Full 9-File §6.4 Pack for `--llm-archive --full-repro-pack` (`src/mdt_demo/research/archived_scoring.py`, `scripts/build_repro_pack.py`)
1. Add `--full-repro-pack` flag to `scripts/build_repro_pack.py` (requires `--llm-archive`; raise `ValueError` if passed without `--llm-archive`) and `full_repro_pack: bool = False` to `build_repro_pack` and `score_llm_archive`.
2. Update conflict-check `targets` in `score_llm_archive` to check all 9 output filenames when `full_repro_pack=True` against `{p.resolve() for p in [*archive_paths, annotations_path]}`.
3. When `full_repro_pack=True`, emit all 9 Plan §6.4 files cleanly without mutating `frozen_cohort` or calling any LLM/network API:
   - `dataset_manifest.json` & `scenario_manifest.jsonl`: built deterministically over the scored scenarios in `matrices` (sorted by `scenario_id`), computing `frozen_input_sha256`, `blind_material_sha256` (`material_from_frozen`), and `audit_frozen_snapshot(case, frozen, trigger)` for `temporal_audit_summary` without re-splitting or inventing `dev`/`test` labels (preserve each scenario's recorded `split` / archive `split_filter` if in `{"dev", "test"}`, else `"unspecified"`).
   - `run_index.jsonl`: one JSONL line per scored scenario matching `build_repro_pack.py`'s `run_index_rows` plus LLM traceability fields (`execution_mode`, `execution_source`, `source_archive_sha256`, `trajectory_statuses`, `b3_llm_calls`, `b3_retry_count`, `b3_error_code`, `temporal_audit_passed`).
   - `experiment_config.json`: includes `protocol_version`, `execution_mode`, `execution_source`, `generated_at_utc`, `git_commit`, `runtime`, `implementation_sha256`, `source_archives` (sanitized per-archive configs & checksums, never secrets), `interleave_methods`, `rule_hints_mode`, `role_models`, `heterogeneous_roles`, `include_evidence_ablation`, `annotations_sha256`, `scored_annotations_sha256`, `dataset_manifest_sha256`, `scenario_manifest_sha256`, `run_index_sha256`.
   - Write `export_paper_artifacts(output_dir, scores, provenance)` passing `dataset_manifest_sha256`, `scenario_manifest_sha256`, `experiment_config_sha256`, `run_index_sha256` in `provenance` so `statistics_summary.json` records hashes of the 7 sibling files (`scores.csv`, `error_analysis.csv`, `ablation_table.tex`, `dataset_manifest.json`, `scenario_manifest.jsonl`, `experiment_config.json`, `run_index.jsonl`).
   - `reproduce.md`: Markdown manifest listing SHA-256 of all 8 data/config/summary files, source archive checksums, exact `shlex.join(...)` re-scoring command (including all `--llm-archive`, `--annotations`, `--include-evidence-ablation`, `--full-repro-pack`), `shasum -a 256` command, and academic/heterogeneous-role boundary notes.

### C. Trajectory Conflict Parity, Interleaving, Rule-Hints Ablation & Role Config (`src/mdt_demo/research/llm_benchmark.py`, `scripts/run_llm_benchmark.py`)
1. **WP-2 P2 conflict parity in `llm_benchmark.py`**:
   - Import `conflict_evidence_pairs`, `conflict_fact_keys` from `.engine`.
   - In `_single_llm_b0` and `_llm_trajectory`, also emit `"initial_conflicts"`, `"initial_conflict_fact_keys"`, `"conflict_evidence_pairs"`, and `"initial_conflict_evidence_pairs"` at the trajectory top level (using `report["conflicts"]` and `report["unresolved_conflicts"]` with `context["evidence_registry"]` / `report["evidence_registry"]`), matching `engine.py` / `workflow_designer.py`.
2. **Deterministic Method Interleaving**:
   - Add `interleave: bool = False`, `interleave_seed: int = 2026`, `repeat_index: int = 1` to `evaluate_llm_ablation_matrix(...)` and `--interleave` / `--interleave-seed` (default `2026`, paired mode only) to `scripts/run_llm_benchmark.py`.
   - When `interleave=False`: preserve exact default order `("B0", "B1", "B3", "A1", "A3", "A4")`.
   - When `interleave=True`: compute a deterministic per-scenario order using `hashlib.sha256(f"{interleave_seed}:{repeat_index}:{case.case_id}:v{case.version}:{trigger_event_id}".encode("utf-8")).digest()` (NEVER built-in `hash()`) to seed `random.Random(...)` and shuffle the 6 trajectory IDs, so order is invariant under `--scenario-id` subsetting and across Python restarts.
   - Execute `get_trace(...)` in that order (preserving `checkpoint.run(sid, trajectory, run)` resume semantics!), keep `matrix["methods"]` in canonical `B0, B1, B2, B3, A1, A3, A4` order, and record `"trajectory_execution_order"`, `"interleave_methods"`, and `"interleave_seed"` on `matrix` and in `plan` (`build_plan` `model` dict).
3. **Rule-Hints Ablation (`--rule-hints on|off`)**:
   - Add `rule_hints: Literal["on", "off"] = "on"` (validate invalid values with `ValueError`) to `evaluate_llm_ablation_matrix`, `_single_llm_b0`, `_llm_trajectory`, and `--rule-hints` (`choices=["on", "off"]`, default `"on"`) to `scripts/run_llm_benchmark.py`.
   - Define `RULE_HINT_KEYS = ("required_fields", "required_evidence_ids", "missing_information")`.
   - When `rule_hints == "off"`: omit `RULE_HINT_KEYS` from the JSON prompt context sent to `RunLLM` AND recorded in `model_calls[i]["input"]` in both `_single_llm_b0` and `_llm_trajectory`, while keeping `engine.execute`'s deterministic safety gate and `_model_context_matches_source` intact (use `context.get("required_evidence_ids", [])` in `_model_context_matches_source`!).
   - Record `"rule_hints_mode": rule_hints` and `"withheld_rule_hint_keys": [] if rule_hints == "on" else list(RULE_HINT_KEYS)` on trajectories, `matrix`, and `plan` (`build_plan`).
4. **Heterogeneous Role Config (`--role-config PATH`)**:
   - Add `--role-config` (`type=Path`, accepted in `preflight`, `smoke`, and `paired` modes) to `scripts/run_llm_benchmark.py` and role-factory / `RoleLLMDispatcher` support in `src/mdt_demo/research/llm_benchmark.py`.
   - Parse `--role-config` JSON strictly:
     - Top-level keys must be a subset of `{*ROLES, "general_reviewer"}`.
     - Reject any secret fields (`"api_key"`, `"secret"`, `"encrypted_api_key"` -> `ValueError` / `parser.error`); per-role secrets must come strictly from `api_key_env` via `os.environ` or `--env-file`.
     - Supported override keys per role: `provider`, `base_url`, `model`, `api_key_env`, `json_mode`, `thinking_mode`, `temperature`, `max_tokens` (or `max_output_tokens`), `timeout` (or `timeout_seconds`), `transport_retries`.
     - Validate every effective role config with `LLMConfigInput` (SSRF/HTTPS/non-empty key checks apply to every role!).
   - Implement `RoleLLMDispatcher` in `llm_benchmark.py` wrapping per-role `RunLLM` instances as a drop-in duck-type for `RunLLM`:
     - Shares unified `attempt_log` and `candidate_log` lists so `_llm_trajectory` slices exact per-call `http_attempts` and `first_attempt_candidate` seamlessly across heterogeneous roles.
     - Forwards `before_http_attempt` and `after_http_attempt` (publishing aggregated trajectory-wide `{**self.metrics, **self.usage_summary()}` on every HTTP attempt so `TrajectoryCheckpoint` stays accurate!).
     - Aggregates `metrics`, `usage_summary()`, `validation_summary()` across used role generators; enforces single consistent `execution_source`; implements `_request(...)` (delegating to `"general_reviewer"` for `B0` / `test()`), `__call__(context)`, and `close()`.
   - Also allow `evaluate_llm_ablation_matrix` to accept either a zero-arg `llm_factory` returning a `RunLLM` / `RoleLLMDispatcher` (preserving existing tests), and allow `run_g01_smoke_suite` to accept optional `role_llm_factory` / `role_configs` cleanly without breaking existing signatures.
   - Record sanitized `role_models` (`{role: {provider, base_url, model, response_format_mode, thinking_mode, prompt_version, temperature, max_output_tokens, timeout_seconds, transport_retries}}`, zero `api_key`!) and `heterogeneous_roles: bool` in `g01_preflight.json` (with per-role config readiness issues if invalid), `g01_smoke_report.json`, `plan`, and `matrix` (so `open_checkpoint` rejects mismatched `--resume` runs and Plan §6.2 attribution boundaries are preserved).

### D. Comprehensive Offline Tests (`tests/test_batch_repro_extensions.py`)
Write thorough offline tests (zero paid API calls, using `MockTransport` + `_public_resolver`) covering:
1. **Multi-archive merging & guards**:
   - Merging 2+ disjoint `llm-paired-batch-v2` archives produces identical combined scores to a single unified archive and tracks per-archive SHA-256s in `provenance["archives"]`.
   - Rejects duplicate `scenario_id`, mismatched `execution_source`, mixed `dev`/`test` splits, mismatched model/config (`max_tokens`, `model`, `rule_hints_mode`, `repeat_index`), and rejects `include_evidence_ablation=True` if ANY merged archive targets `test`.
   - Verifies WP-1 P2 regression: `derive_evidence_ablation_row` with `report={"routing": None, ...}` returns `status == "not_applicable"`, `reason == "missing_archived_call_context"`, and `score_llm_archive(..., include_evidence_ablation=True)` rejects `split_filter == "test"` + aggregates multi-family `B3_vs_A5` cluster bootstrap CI.
2. **Full 9-file §6.4 repro pack**:
   - Default `--llm-archive` stays 4 files; `--llm-archive ... --full-repro-pack` (including multi-archive + `--include-evidence-ablation` on `dev`) writes all 9 files (`dataset_manifest.json`, `scenario_manifest.jsonl`, `experiment_config.json`, `run_index.jsonl`, `scores.csv`, `error_analysis.csv`, `ablation_table.tex`, `statistics_summary.json`, `reproduce.md`) with valid SHA-256 cross-references and zero secrets/raw HTTP bodies.
3. **Method interleaving**:
   - Default `interleave=False` keeps `("B0", "B1", "B3", "A1", "A3", "A4")`.
   - `--interleave` produces deterministic per-scenario execution orders invariant across `--scenario-id` filtering, distinct across scenarios, compatible with `--max-trajectories` + `--resume` checkpoints, while preserving canonical `methods` order and rejecting mismatched `--resume` flags.
4. **Rule-hints ablation (`--rule-hints off`)**:
   - Captures HTTP request bodies and `model_calls[i]["input"]` to prove `required_fields`, `required_evidence_ids`, and `missing_information` are withheld under `--rule-hints off` for both `B0` and `B1/B3/A1/A3/A4`, while temporal audit passes and `B3` safety gate remains intact; verifies `plan` rejects resuming `on` with `off`.
5. **Heterogeneous role config (`--role-config`)**:
   - Rejects raw `api_key` inside `--role-config` JSON and unknown roles.
   - Dispatches distinct models/endpoints/env keys per role across `oncology`, `radiology`, `pathology`, `surgery`, and `general_reviewer` (including `preflight` readiness, `smoke`, `paired` with `--max-trajectories` + `--resume`, `validation_telemetry`, `known_*_tokens`, `candidate_log` / `A5` offline replay, and zero credential leaks across all outputs).

---

## 3. Required Verification Commands (Run inside `/Users/echo/真正的代码库/毕业论文/mdt-demo`)
1. `.venv/bin/python -m pytest -q tests/test_batch_repro_extensions.py tests/test_offline_llm_repro_pack.py tests/test_llm_archive_evaluation.py tests/test_evidence_ablation.py tests/test_g01_readiness.py tests/test_research_plan_milestones.py tests/test_blind_csv_adjudication.py tests/test_cohort_freeze.py`
2. `.venv/bin/python outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py`
3. `.venv/bin/python -m pytest -q -k "not test_api_starts_reuses_and_reopens_local_mongodb"`
4. `npm --prefix frontend run check`
