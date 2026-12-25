"""Exercise G05 with offline paired runs, including a superseded partial trajectory."""

import json
import socket
import sys

import httpx
import pytest

from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort
from mdt_demo.research.experiments import digest
from mdt_demo.research.llm_checkpoint import RESULTS
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.provider import RunLLM
from scripts import run_llm_benchmark as benchmark
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


@pytest.fixture
def pilot_batch(tmp_path, monkeypatch, request):
    cohort = tmp_path / "frozen"
    _, manifest, rows = prepare_cohort([("seed", None, 3)], trigger_scope="all", dev_ratio=2 / 3, seed=2026)
    publish_cohort(cohort, manifest_files(manifest, rows))
    dev = [row["scenario_id"] for row in rows if row["split"] == "dev"]
    selection = [dev[0], dev[1], dev[-1]]
    output = tmp_path / "paired"
    args = [
        "benchmark", "--mode", "paired", "--base-url", "https://fixture.example.com/v1",
        "--model", "fixture", "--sleep-seconds", "0", "--output-dir", str(output),
        "--frozen-cohort", str(cohort), "--split-filter", "dev",
    ]
    for sid in selection:
        args.extend(["--scenario-id", sid])
    upstream = _smart_llm_transport()
    attempts = 0
    b3_fault = getattr(request, "param", None)

    def respond(request):
        nonlocal attempts
        attempts += 1
        response = upstream.handle_request(request)
        if b3_fault:
            context = json.loads(json.loads(request.content)["messages"][1]["content"])
            if context["run_id"] == "llm_B3" and (b3_fault == "failed" or context["agent_id"] == "oncology"):
                payload = response.json()
                payload["choices"][0]["message"]["content"] = "{}"
                return httpx.Response(200, json=payload)
        if attempts == 2:
            # The first B1 runs out of budget after this call. Only the rerun has complete usage.
            payload = response.json()
            del payload["usage"]
            return httpx.Response(200, json=payload)
        return response

    monkeypatch.setenv("MDT_LLM_API_KEY", "pilot-offline-fixture")
    monkeypatch.setattr(benchmark, "RunLLM", lambda config, **kwargs: RunLLM(
        config, resolver=_public_resolver, transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(sys, "argv", [*args, "--max-requests", "2"])
    assert benchmark.main() == 3
    monkeypatch.setattr(sys, "argv", [*args, "--max-requests", "200", "--resume"])
    assert benchmark.main() == (1 if b3_fault else 0)
    archive = output / RESULTS
    assert json.loads(archive.read_bytes())["suite_metrics"]["llm_calls"] == attempts
    return cohort, archive


def test_offline_pilot_counts_families_and_keeps_cost_of_superseded_attempts(pilot_batch, monkeypatch):
    cohort, archive = pilot_batch
    original = archive.read_bytes()

    def forbidden(*args, **kwargs):
        pytest.fail("Offline planning must not make model requests")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(RunLLM, "__init__", forbidden)
    plan = build_pilot_plan(cohort, [archive])
    assert plan["scenario_count"] == 3
    assert plan["family_count"] == 2
    assert plan["test_scenarios_evaluated"] == 0
    assert plan["unseal_gate"]["status"] == "locked"
    cumulative = plan["cumulative_usage"]
    latest = plan["latest_usage"]
    assert cumulative["llm_calls"] == json.loads(original)["suite_metrics"]["llm_calls"]
    assert cumulative["llm_calls"] == latest["llm_calls"] + 1
    assert cumulative["prompt_tokens"] is None and cumulative["completion_tokens"] is None
    for side in ("prompt", "completion"):
        assert cumulative[f"{side}_usage_requests"] == latest["llm_calls"]
        assert cumulative[f"known_{side}_tokens"] == latest[f"{side}_tokens"] > 0
    assert "pilot-offline-fixture" not in json.dumps(plan)
    assert archive.read_bytes() == original


@pytest.mark.parametrize("change", ["split", "family", "input", "batch_meter", "history_meter", "trajectory_meter"])
def test_pilot_rejects_unbound_or_inconsistent_archives(pilot_batch, change):
    cohort, archive = pilot_batch
    data = json.loads(archive.read_bytes())
    row = data["scenarios"][0]
    matrix = data["matrices"][row["scenario_id"]]
    if change == "split":
        data["dataset"]["split_filter"] = row["split"] = matrix["split"] = "test"
    elif change == "family":
        row["case_family_id"] = matrix["case_family_id"] = "DIFFERENT-FAMILY"
    elif change == "input":
        matrix["frozen_case"]["current_question"] += " edited"
        row["frozen_input_sha256"] = matrix["frozen_input_sha256"] = digest(matrix["frozen_case"])
    elif change == "batch_meter":
        data["suite_metrics"]["llm_calls"] += 1
    elif change == "history_meter":
        data["attempt_history"][0]["usage"]["known_prompt_tokens"] += 1
    else:
        matrix["trajectories"]["B3"]["llm_calls"] += 1
    archive.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [archive])


def test_pilot_rejects_duplicate_scenarios_across_distinct_paths(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    copied = tmp_path / "copy.json"
    copied.write_bytes(archive.read_bytes())
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [archive, copied])


@pytest.mark.parametrize("name", ["scenario_manifest.jsonl", "dataset_manifest.json"])
def test_pilot_rejects_changed_frozen_file_bytes(pilot_batch, name):
    cohort, archive = pilot_batch
    manifest = cohort / name
    manifest.write_bytes(manifest.read_bytes() + b" ")
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [archive])


def test_pilot_precision_and_budget_keep_family_count_separate_from_repeats(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    source = json.loads(archive.read_bytes())
    refs = tmp_path / "refs.jsonl"
    refs.write_text("".join(json.dumps({
        "scenario_id": s["scenario_id"], "input_sha256": s["blind_material_sha256"],
        "expected_decision": "NEED_MORE_INFORMATION", "required_agents": ["oncology"],
    }) + "\n" for s in source["scenarios"]))
    kwargs = dict(planned_scenarios=[3, 4], repeats=2, request_budget=396, annotations_path=refs)
    plan = build_pilot_plan(cohort, [archive], **kwargs)
    assert plan["annotated_scenarios"] == plan["scenario_count"] == 3
    assert "reference_consensus_unverified" in plan["unseal_gate"]["blockers"]
    assert plan["review_provenance"] == {"consensus_records": 0, "unverified_records": 3, "protocol_count": 0}
    assert plan["family_count"] == 2
    assert plan["primary_B2_minus_B3_false_pass"]["eligible_families"] == 2
    assert plan["primary_B2_minus_B3_false_pass"]["paired_scenarios"] == 3
    assert plan["precision"]["worst_case_single_proportion_families"] == 97
    assert plan["precision"]["worst_case_paired_difference_families"] == 385
    first, second = plan["projections"]
    assert first["planned_trajectories"] == 36
    assert first["projected_http_attempts"] == 2 * plan["cumulative_usage"]["llm_calls"]
    assert first["default_request_limit"] == 396 and first["covered_by_request_budget"] is True
    assert second["covered_by_request_budget"] is False
    protocol = tmp_path / "protocol.json"
    protocol.write_text(json.dumps({"pilot_plan_sha256": plan["unseal_gate"]["pilot_plan_sha256"],
                                    "scenario_count": 4}))
    locked = build_pilot_plan(cohort, [archive], **kwargs, protocol_path=protocol)
    assert {"selected_scale_not_budgeted", "missing_stopping_rules", "simulated_or_unknown_source"} <= set(
        locked["unseal_gate"]["blockers"])
    with pytest.raises(ValueError, match="指纹"):
        build_pilot_plan(cohort, [archive], **kwargs, protocol_path=protocol, target_half_width=.08)


def test_temporal_recheck_catches_unplaced_context_even_when_recorded_audit_passed(pilot_batch):
    cohort, archive = pilot_batch
    data = json.loads(archive.read_bytes())
    matrix = next(iter(data["matrices"].values()))
    trace = matrix["trajectories"]["B3"]
    assert trace["temporal_audit_passed"] is True
    trace["model_calls"][0]["input"]["unplaced_records"] = [{"record_id": "unplaced-marker"}]
    archive.write_text(json.dumps(data))
    plan = build_pilot_plan(cohort, [archive])
    assert plan["temporal_audit_passed"] == plan["latest_trajectory_count"] - 1
    assert plan["routing_A3_minus_B3_agent_calls"]["paired_scenarios"] == 2
    assert "temporal_audit_incomplete" in plan["unseal_gate"]["blockers"]
    assert "unplaced-marker" not in json.dumps(plan)


def test_planning_cli_replay_preserves_existing_files_and_refuses_frozen_outputs(pilot_batch, tmp_path, monkeypatch):
    from scripts.plan_formal_experiment import main

    cohort, archive = pilot_batch
    out = tmp_path / "report"
    args = ["plan", "--cohort", str(cohort), "--archives", str(archive), "--output-dir", str(out)]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == 0
    snapshot = {p.name: p.read_bytes() for p in out.iterdir()}
    assert snapshot.keys() == {"pilot_plan.json", "pilot_report.md"}
    assert main() == 0
    monkeypatch.setattr(sys, "argv", [*args, "--require-review-ready"])
    assert main() == 3
    monkeypatch.setattr(sys, "argv", [*args, "--repeats", "2"])
    with pytest.raises(SystemExit):
        main()
    assert {p.name: p.read_bytes() for p in out.iterdir()} == snapshot
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(cohort / "report")])
    with pytest.raises(SystemExit):
        main()
    assert not (cohort / "report").exists()


def test_scope_manifest_is_a_complete_family_subset_of_the_frozen_release(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    lines = (cohort / "scenario_manifest.jsonl").read_bytes().splitlines(keepends=True)
    dev = [line for line in lines if json.loads(line)["split"] == "dev"]
    scope = tmp_path / "subset.jsonl"
    scope.write_bytes(b"".join(dev))
    plan = build_pilot_plan(cohort, [archive], scope_manifest=scope)
    assert plan["precision"]["available_holdout_families"] == 0
    assert "empty_holdout" in plan["unseal_gate"]["blockers"]
    # The frozen runner uses parent order even if the organization copy was reordered.
    scope.write_bytes(b"".join(reversed(dev)))
    shuffled = build_pilot_plan(cohort, [archive], scope_manifest=scope)
    assert shuffled["scope_manifest_sha256"] != plan["scope_manifest_sha256"]
    assert shuffled["source_archives"] == plan["source_archives"]
    for invalid in (dev[1:], [*dev, dev[0]], [*dev, b"{}\n"]):
        scope.write_bytes(b"".join(invalid))
        with pytest.raises(ValueError, match="子集"):
            build_pilot_plan(cohort, [archive], scope_manifest=scope)


@pytest.mark.parametrize("change", [
    "source", "trajectory_id", "missing_http", "changed_tokens", "uncovered_subtotal",
    "hint_mode", "pre_gate_decision", "final_decision", "batch_status", "undersized_cap",
    "changed_role", "changed_phase", "changed_trigger", "changed_opinions", "report_meter", "call_failed",
])
def test_pilot_rejects_drift_between_summaries_and_underlying_records(pilot_batch, change):
    cohort, archive = pilot_batch
    data = json.loads(archive.read_bytes())
    matrix = next(iter(data["matrices"].values()))
    trace = matrix["trajectories"]["B3"]
    call = trace["model_calls"][0]
    if change == "source":
        # Changing both outer labels must not turn simulated traces into provider evidence.
        data["execution_source"] = "provider_http"
        for item in data["matrices"].values():
            item["execution_source"] = "provider_http"
    elif change == "trajectory_id":
        trace["trajectory_id"] = "A3"
    elif change == "batch_status":
        assert data["batch_status"] == "completed"
        data["batch_status"] = "completed_with_failures"
    elif change == "undersized_cap":
        data["max_requests"] = data["suite_metrics"]["llm_calls"] - 1
    elif change == "changed_role":
        call["agent_id"] = call["input"]["agent_id"] = "general_reviewer"
    elif change == "changed_phase":
        call["phase"] = call["input"]["phase"] = "discussion"
    elif change == "changed_trigger":
        trace["input_trigger_event_id"] = "E999"
    elif change == "changed_opinions":
        trace["valid_opinions"] += 1
    elif change == "report_meter":
        trace["report"]["metrics"]["llm_calls"] += 1
    elif change == "call_failed":
        call["error_code"] = "LLM_INVALID_OUTPUT"
    elif change == "missing_http":
        call["http_attempts"] = []
    elif change == "changed_tokens":
        call["http_attempts"][0]["completion_tokens"] += 1
    elif change == "uncovered_subtotal":
        paused = next(row for row in data["attempt_history"] if row["state"] == "paused")
        assert paused["usage"]["prompt_usage_requests"] == 0
        paused["usage"]["known_prompt_tokens"] += 9999
        data["suite_metrics"]["known_prompt_tokens"] += 9999
    elif change == "hint_mode":
        assert "required_fields" in call["input"]
        data["rule_hints_mode"] = "off"
        for item in data["matrices"].values():
            item["rule_hints_mode"] = "off"
    else:
        # The two derived labels still agree. The original opinions and report disagree.
        method_id = "B2" if change == "pre_gate_decision" else "B3"
        changed = "DEFER_DECISION" if trace[change] == "READY_FOR_REVIEW" else "READY_FOR_REVIEW"
        trace[change] = changed
        next(m for m in matrix["methods"] if m["method_id"] == method_id)["final_decision"] = changed
    archive.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        build_pilot_plan(cohort, [archive])


def test_pilot_does_not_accept_prompt_for_different_role(pilot_batch):
    cohort, archive = pilot_batch
    data = json.loads(archive.read_bytes())
    trace = next(iter(data["matrices"].values()))["trajectories"]["B3"]
    trace["model_calls"][0]["input"]["agent_id"] = "general_reviewer"
    archive.write_text(json.dumps(data))
    try:
        plan = build_pilot_plan(cohort, [archive])
    except ValueError:
        return
    assert plan["unseal_gate"]["status"] == "locked"
    assert "temporal_audit_incomplete" in plan["unseal_gate"]["blockers"]


def test_pilot_protocol_requires_explicit_approval_and_feasible_scale(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    kwargs = dict(planned_scenarios=[1, 1000], request_budget=66000)
    plan = build_pilot_plan(cohort, [archive], **kwargs)
    protocol = tmp_path / "protocol.json"
    for count, approval in [(1, "pending"), (1, 1), (1, False), (1, True), (1000, True)]:
        protocol.write_text(json.dumps({
            "pilot_plan_sha256": plan["unseal_gate"]["pilot_plan_sha256"],
            "scenario_count": count, "reviewer_approval": approval,
        }))
        gate = build_pilot_plan(cohort, [archive], protocol_path=protocol, **kwargs)["unseal_gate"]
        assert ("missing_reviewer_approval" in gate["blockers"]) == (approval is not True)
        assert ("selected_scale_exceeds_holdout" in gate["blockers"]) == (count == 1000)
        assert "selected_scale_not_budgeted" not in gate["blockers"]
        assert gate["status"] == "locked" and "simulated_or_unknown_source" in gate["blockers"]


def test_pilot_verifies_consensus_lineage_separately_from_exploratory_labels(pilot_batch, tmp_path):
    from mdt_demo.research.experiments import load_annotations_file
    from scripts.plan_formal_experiment import render_report

    cohort, archive = pilot_batch
    records = [{
        "scenario_id": row["scenario_id"], "input_sha256": row["blind_material_sha256"],
        "required_agents": ["oncology"], "expected_decision": "NEED_MORE_INFORMATION",
        "protocol_version": "review-v1", "reference_source": "unanimous_multi_rater",
        "annotator_id": "reader,01,reader02", "resolved_from_annotators": ["reader,01", "reader02"],
    } for row in json.loads(archive.read_bytes())["scenarios"]]
    records[1].update(reference_source="adjudicated_consensus", annotator_id="chair03", adjudicator_id="chair03")
    records[2].update(annotator_id="chair03", adjudicator_id="chair03")
    del records[2]["reference_source"]  # Legacy workbench adjudication.
    refs = tmp_path / "refs.jsonl"

    def evaluate():
        refs.write_text("".join(json.dumps(record) + "\n" for record in records))
        return build_pilot_plan(cohort, [archive], annotations_path=refs)

    plan = evaluate()
    assert "reference_consensus_unverified" not in plan["unseal_gate"]["blockers"]
    assert "review_originals_not_replayed" in plan["unseal_gate"]["blockers"]
    assert "须从独立初标 CSV" in render_report(plan)
    assert plan["review_provenance"] == {"consensus_records": 3, "unverified_records": 0, "protocol_count": 1}
    assert "reader02" not in json.dumps(plan) and "chair03" not in render_report(plan)
    assert "3 个具备双人共识来源记录" in render_report(plan)
    # The extra fields must not alter the ordinary scorer's reference projection.
    assert all("resolved_from_annotators" not in item for item in load_annotations_file(refs).values())
    records[1]["protocol_version"] = "review-v2"
    assert "mixed_reference_protocols" in evaluate()["unseal_gate"]["blockers"]
    records[1]["protocol_version"] = "review-v1"
    for change in (
        {"resolved_from_annotators": ["reader02"]},
        {"resolved_from_annotators": ["reader02", " reader02 "]},
        {"resolved_from_annotators": ["reader02", None]},
        {"resolved_from_annotators": "reader,01,reader02"},
        {"adjudicator_id": "reader02", "annotator_id": "reader02"},
        {"adjudicator_id": "someone-else"},
        {"reference_source": "single_annotator"},
        {"protocol_version": ""},
    ):
        original = records[1]
        records[1] = {**original, **change}
        result = evaluate()
        assert "reference_consensus_unverified" in result["unseal_gate"]["blockers"]
        assert result["review_provenance"]["consensus_records"] == 2
        assert result["annotated_scenarios"] == 3
        records[1] = original
    # A comma in an ID is not proof of multiple raters.
    del records[0]["resolved_from_annotators"]
    assert "reference_consensus_unverified" in evaluate()["unseal_gate"]["blockers"]


def test_protocol_precision_uses_unique_families_and_checks_capacity(tmp_path):
    from mdt_demo.research.pilot_planning import _protocol_gate

    report = {
        "projections": [{"scenario_count": n, "covered_by_request_budget": True} for n in (1, 6, 9)],
        "precision": {"available_holdout_families": 3, "available_holdout_scenarios": 9,
                      "worst_case_paired_difference_families": 385},
    }
    protocol = tmp_path / "protocol.json"

    def gate(count, families):
        protocol.write_text(json.dumps({"pilot_plan_sha256": digest(report), "scenario_count": count,
                                        "family_count": families}))
        return _protocol_gate(report, protocol, [], (5, 3, 1))

    for amount in (None, False, True, 0, 1.5, "2", 4):
        assert "invalid_selected_family_count" in gate(6, amount)["blockers"]
    assert "invalid_selected_family_count" in gate(1, 2)["blockers"]
    assert "selected_scale_exceeds_family_capacity" in gate(6, 1)["blockers"]
    assert "selected_scale_exceeds_family_capacity" in gate(9, 2)["blockers"]
    selected = gate(6, 2)["selected_scale"]
    assert selected["family_count"] == 2 and selected["scenario_count"] == 6
    assert selected["paired_half_width_upper_at_full_coverage"] == pytest.approx(1.385904)
    assert selected["meets_worst_case_precision"] is False
