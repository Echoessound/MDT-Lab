"""Keep G05 scoring tied to original request costs even after hashes are refreshed."""

import json

import pytest

from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_planning import _reconcile_attempts
from mdt_demo.research.role_models import BENCHMARK_ROLES
from scripts.build_repro_pack import build_repro_pack
from test_pilot_run_checkpoint import pilot_release, selected_batch
from test_pilot_score_binding import pilot_batch, reviewed_archive
from test_review_replay import _tree


def _rehash_execution_plan(archive):
    results = {"plan_sha256", "batch_status", "scenario_count", "suite_metrics", "max_requests",
               "attempt_history", "checkpoint", "matrices"}
    archive["plan_sha256"] = digest({k: v for k, v in archive.items() if k not in results})


@pytest.mark.parametrize("field, value", [
    ("cumulative_usage.prompt_tokens", 0),
    ("cumulative_usage.wall_clock_ms", -1),
    ("latest_usage.llm_calls", 0),
    ("latest_usage.known_completion_tokens", 0),
    ("attempt_count", 18),
    ("unconfirmed_http_attempts", False),
    ("source_archives.0.usage.prompt_usage_requests", 0),
    ("source_archives.0.attempt_count", 18),
    ("source_archives.0.scenario_count", 2),
])
def test_rehashed_usage_changes_cannot_replace_a_pack(reviewed_archive, tmp_path, field, value):
    output = tmp_path / "scores"
    build_repro_pack(output_dir=output, **reviewed_archive)
    before = _tree(output)
    path = reviewed_archive["pilot_plan_path"]
    plan = json.loads(path.read_bytes())
    gate = plan.pop("unseal_gate")
    # One superseded attempt had no token receipt. The final six traces per cutoff all did.
    assert plan["attempt_count"] == 19 and plan["cumulative_usage"]["prompt_tokens"] is None
    assert plan["latest_usage"]["prompt_tokens"] > 0
    node = plan
    *keys, key = field.split(".")
    for item in keys:
        node = node[int(item)] if isinstance(node, list) else node[item]
    assert digest(node[key]) != digest(value)
    node[key] = value
    gate["pilot_plan_sha256"] = digest(plan)
    path.write_text(json.dumps({**plan, "unseal_gate": gate}))
    with pytest.raises(ValueError, match="账本"):
        build_repro_pack(output_dir=output, full_repro_pack=True, **reviewed_archive)
    assert _tree(output) == before


def test_selection_cap_is_enforced_without_a_scoring_plan(selected_batch, tmp_path):
    path, _ = selected_batch
    archive = json.loads(path.read_bytes())
    references = tmp_path / "references.jsonl"
    references.write_text("".join(json.dumps({
        "scenario_id": row["scenario_id"], "input_sha256": row["blind_material_sha256"],
        "expected_decision": "NEED_MORE_INFORMATION", "required_agents": ["surgery"],
    }) + "\n" for row in archive["scenarios"]))
    args = dict(llm_archive=path, annotations_path=references, output_dir=tmp_path / "tables")
    build_repro_pack(**args)
    before = _tree(args["output_dir"])
    # Keep the selection binding and embedded execution plan consistent with the changed cap.
    archive["max_requests"] = archive["suite_metrics"]["llm_calls"] - 1
    archive["dataset"]["dev_selection"]["request_limit"] = archive["max_requests"]
    _rehash_execution_plan(archive)
    path.write_text(json.dumps(archive))
    for full in (False, True):
        with pytest.raises(ValueError, match="预算"):
            build_repro_pack(**args, full_repro_pack=full)
        assert _tree(args["output_dir"]) == before


def test_selection_checks_actual_order_before_scoring(selected_batch, tmp_path):
    path, _ = selected_batch
    from mdt_demo.research.archived_scoring import _read_archive
    from mdt_demo.research.pilot_run_audit import project_run

    for fault in ("missing", "order", "history", "matrix_config", "count", "roles", "ids"):
        archive = json.loads(path.read_bytes())
        row = archive["scenarios"][0]
        matrix = archive["matrices"][row["scenario_id"]]
        if fault == "missing":
            del row["trajectory_execution_order"]
        elif fault == "order":
            for item in (row, matrix):
                item["trajectory_execution_order"].reverse()
        elif fault == "history":
            attempts = archive["attempt_history"]
            attempts[0], attempts[1] = attempts[1], attempts[0]
            attempts[0]["id"], attempts[1]["id"] = 1, 2
        elif fault == "matrix_config":
            del matrix["role_models"]
        elif fault == "count":
            archive["dataset"]["selected_family_count"] = True
        elif fault == "roles":
            del archive["role_models"]
        else:
            archive["trajectory_ids"].reverse()
        _rehash_execution_plan(archive)
        target = tmp_path / (fault + ".json")
        target.write_text(json.dumps(archive))
        with pytest.raises(ValueError):
            original, _ = _read_archive(target, include_evidence_ablation=False)
            _reconcile_attempts(original)
            project_run(original)


def test_individual_retries_cannot_hide_in_a_valid_total(pilot_batch):
    _, path = pilot_batch
    archive = json.loads(path.read_bytes())
    sid, matrix = next(iter(archive["matrices"].items()))
    trace = matrix["trajectories"]["B1"]
    call = trace["model_calls"][0]
    assert len(call["http_attempts"]) == 1
    # Two retries on one of four B1 reviewers fit the batch budget and the overall B1 retry ratio.
    call["http_attempts"].extend({"attempt": n, "prompt_tokens": 0, "completion_tokens": 0} for n in (2, 3))
    attempt = next(row for row in archive["attempt_history"] if row["scenario"] == sid
                   and row["trajectory"] == "B1" and row["state"] == "completed")
    attempt["slots"] += 2
    method = next(row for row in matrix["methods"] if row["method_id"] == "B1")
    for meter in (trace, method, attempt["usage"], matrix["suite_metrics"], archive["suite_metrics"],
                  trace["report"]["metrics"]):
        for key in ("llm_calls", "retry_count", "prompt_usage_requests", "completion_usage_requests"):
            if key in meter:
                meter[key] += 2
    with pytest.raises(ValueError, match="角色的重试上限"):
        _reconcile_attempts(archive)
    archive["transport_retries"] = 2
    _rehash_execution_plan(archive)
    _reconcile_attempts(archive)
    archive["role_models"] = {role: {"transport_retries": 2} for role in BENCHMARK_ROLES}
    archive["role_models"][call["agent_id"]]["transport_retries"] = 1
    _rehash_execution_plan(archive)
    with pytest.raises(ValueError, match="角色的重试上限"):
        _reconcile_attempts(archive)


def test_superseded_attempt_cannot_contain_only_retries(pilot_batch):
    _, path = pilot_batch
    archive = json.loads(path.read_bytes())
    paused = next(row for row in archive["attempt_history"] if row["state"] == "paused")
    assert paused["slots"] == 1
    paused["usage"]["retry_count"] = 1
    archive["suite_metrics"]["retry_count"] += 1
    with pytest.raises(ValueError, match="初始请求"):
        _reconcile_attempts(archive)
