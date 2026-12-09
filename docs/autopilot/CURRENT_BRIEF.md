# WP-1 Brief: Sanitized First-Attempt Candidate Capture & Offline `A5` Evidence-Verification Ablation

- **Work Package**: `WP-1`
- **Assigned To**: Codex (`gpt-6.2-sol`)
- **Review Authority**: Antigravity Architect + Three-Way Parallel Review (`echo-parallel-review`)
- **Reference Spec**: `毕业设计现状、目标与实施计划.md` §6.2 ③ (`A5` 无证据校验消融) & §6.3

---

## 1. Scope & Exact Deliverables

Implement two tightly coupled capabilities completely offline (using `MockTransport` in tests, zero external paid LLM calls):

### A. Sanitized Attempt-1 Candidate Capture (`src/mdt_demo/research/provider.py`)
1. In `RunLLM.__init__`, initialize `self.candidate_log: list[dict] | None = None` alongside `self.attempt_log`.
2. Add `_build_sanitized_candidate(raw: object, registry: dict[str, dict] | None, expected_role: str | None, *, error_kind: str | None, finish_reason: str | None) -> dict` with strict sanitization guarantees:
   - **MUST NOT** store `summary` free-text strings, unverified claim values, HTTP bodies, or secrets.
   - Capture ONLY bounded/sanitized fields:
     - `schema_valid`: `bool` (`True` iff `error_kind is None or error_kind in {"invalid_role_or_evidence", "unsupported_claim"}`)
     - `evidence_valid`: `bool` (`True` iff `error_kind is None and schema_valid and agent_id_matched and not invalid_evidence_ids and not unsupported_claim_keys`)
     - `agent_id_matched`: `bool` (`isinstance(raw.get("agent_id"), str)` and `(expected_role is None or raw.get("agent_id") == expected_role)`)
     - `decision`: `"READY_FOR_REVIEW" | "NEED_MORE_INFORMATION" | "DEFER_DECISION" | None`
     - `confidence`: `"low" | "medium" | "high" | None`
     - `evidence_ids`: bounded list of strings (`len <= 120`, max 80 items)
     - `valid_evidence_ids`: subset of `evidence_ids` present in `registry`
     - `invalid_evidence_ids`: subset of `evidence_ids` NOT present in `registry`
     - `candidate_claim_count`: `int`
     - `valid_claim_count`: `int` (strictly matching `registry` `evidence_id`, `fact_key`, `type(value) is type(source["value"])`, `value == source["value"]`)
     - `unsupported_claim_keys`: list of safe `fact_key` identifiers (regex `^[A-Za-z_][A-Za-z0-9_]{0,79}$`, else `"<invalid_fact_key>"` / `"<invalid_claim>"`)
     - `missing_information`: list of safe token identifiers matching `^[A-Za-z0-9_.:-]{1,80}$` (max 80 items; drop free-text sentences)
     - `error_kind`: sanitized `error_kind` or `None`
     - `finish_reason`: `sanitized_finish_reason` or `None`
3. Update `RunLLM._request(..., expected_role: str | None = None)`:
   - Inside the attempt loop, track `attempt_raw: object = None`, set `attempt_raw = raw` after `json.loads(content)`.
   - **CRITICAL LOOP DETAIL**: Inside `finally:`, check **`current_attempt == 1`** (NOT `attempt_index == 0`, because `attempt_index += 1` executes before `continue` on retryable failures!). When `self.candidate_log is not None and track_telemetry and current_attempt == 1`, append `_build_sanitized_candidate(attempt_raw, registry, expected_role, error_kind=None if valid else error_kind, finish_reason=finish_reason)`.
   - Pass `expected_role=context["agent_id"]` in `RunLLM.__call__`.

### B. Trajectory & Call Candidate Alignment (`src/mdt_demo/research/llm_benchmark.py`)
1. Add `_extract_conflict_keys(report: dict) -> list[str]` collecting sorted unique non-empty fact/dimension keys from `report.get("unresolved_conflicts", [])` / conflicts in `report`.
2. In `_single_llm_b0` and `_llm_trajectory`:
   - Enable `llm.candidate_log = []` alongside `llm.attempt_log = []`.
   - Pass `expected_role=role` in `_single_llm_b0`'s `llm._request(...)` call.
   - Align per-call first-attempt candidates via slice `cand_start = len(llm.candidate_log)` -> `first_attempt_candidate = llm.candidate_log[cand_start] if cand_start < len(llm.candidate_log) else None`, attached to each `model_calls` entry (`"first_attempt_candidate": ...`).
   - Emit `"cited_evidence_ids"` (sorted unique evidence IDs cited across valid opinions) and `"conflict_fact_keys"` (`_extract_conflict_keys(report)`) on both `B0` and `_llm_trajectory` return dicts.

### C. Offline `A5` Evidence-Verification Ablation (`evaluation.py`, `archived_scoring.py`, `scripts/build_repro_pack.py`)
1. **`src/mdt_demo/research/evaluation.py`**:
   - **MUST NOT** modify `METHOD_ORDER = ("B0", "B1", "B2", "B3", "A1", "A2", "A3", "A4")` (exact 8 methods required by `outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py`).
   - **MUST NOT** modify `_build_scores_csv` 33-column layout.
   - Add `EXTENDED_METHOD_ORDER = (*METHOD_ORDER, "A5")`.
   - In `_build_paired_statistics`, add conditional `"B3_vs_A5"` contrast ONLY when `"a5_decision"` is present in the paired records (so all existing 8-method statistics JSONs remain byte-for-byte compatible when `A5` is absent).
2. **`src/mdt_demo/research/archived_scoring.py`**:
   - Add `derive_evidence_ablation_row(matrix: dict) -> dict`: inspects `B3`'s recorded `model_calls[*]["first_attempt_candidate"]` in an archived matrix and reconstructs what `A5` (event routing + bounded discussion + safety gate, but **`evidence_check=off`** accepting attempt-1 structurally valid outputs even when `invalid_evidence_ids` or `unsupported_claim_keys` occurred) would yield (`status`: `"derived"` vs `"not_applicable"` when legacy archives lack `first_attempt_candidate`). Never crash on legacy archives!
3. **`scripts/build_repro_pack.py`**:
   - Add `--include-evidence-ablation` CLI flag (default `False`) and `include_evidence_ablation: bool = False` param on `build_repro_pack`.
   - When enabled on an `--llm-archive` run, compute the offline `A5` summary from the archive matrices and attach it to `provenance["evidence_ablation"]` (showing `"status": "not_applicable"` gracefully for legacy archives without `first_attempt_candidate`, or `"derived"` counts/divergences vs `B3` for archives containing candidate telemetry).
   - **MUST NOT** change the default 4-file artifact set (`scores.csv`, `error_analysis.csv`, `ablation_table.tex`, `statistics_summary.json`) asserted by `tests/test_offline_llm_repro_pack.py:61`.

### D. Unit & Regression Tests (`tests/test_evidence_ablation.py`)
Write `tests/test_evidence_ablation.py` covering:
1. Sanitized `candidate_log` capture in `RunLLM` via `MockTransport` (asserts ZERO `summary` / free-text leakage, verifies attempt-1 `invalid_role_or_evidence` / `unsupported_claim` -> attempt-2 recovery sets `schema_valid=True, evidence_valid=False, error_kind="unsupported_claim"` in attempt-1 candidate).
2. `evaluate_llm_ablation_matrix` / `_single_llm_b0` / `_llm_trajectory` populate `model_calls[*]["first_attempt_candidate"]`, `cited_evidence_ids`, and `conflict_fact_keys`.
3. `derive_evidence_ablation_row` derives `A5` divergence vs `B3` when attempt 1 had invalid evidence and attempt 2 recovered or failed; returns `"not_applicable"` cleanly on legacy archives missing `first_attempt_candidate`.
4. `build_repro_pack(..., llm_archive=..., include_evidence_ablation=True)` records `provenance["evidence_ablation"]` while preserving exact 4-file output structure and leaving existing `reproduce.py` passing.

---

## 2. Hard Boundaries & Prohibitions
- **DO NOT** run `git commit` or `git push`. Leave changes in the working tree for Antigravity review.
- **DO NOT** modify `outputs/experiments/acrin_unseen_dev_mock_v1/`, `outputs/experiments/acrin_6668_increment_v1_unseen/`, `outputs/experiments/acrin_unseen_dev_deepseek_pilot_v1/`, `outputs/experiments/acrin_unseen_dev_deepseek_calibration_v1/`, or any `SHA256SUMS`.
- **DO NOT** touch `test` holdout splits or execute live external LLM calls.

---

## 3. Required Verification Commands (Run inside `/Users/echo/真正的代码库/毕业论文/mdt-demo`)
1. `.venv/bin/python -m pytest -q tests/test_evidence_ablation.py tests/test_research_provider.py tests/test_g01_readiness.py tests/test_offline_llm_repro_pack.py tests/test_evaluation_statistics.py`
2. `.venv/bin/python outputs/experiments/acrin_unseen_dev_mock_v1/reproduce.py`
3. `.venv/bin/python -m pytest -q -k "not test_api_starts_reuses_and_reopens_local_mongodb"`
