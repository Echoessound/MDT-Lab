"""Experiment controls at the provider boundary and at durable trajectory checkpoints."""

import json
import sqlite3
import sys

import httpx
import pytest

from mdt_demo.research.engine import conflict_evidence_pairs
from mdt_demo.research.llm_benchmark import RULE_HINT_KEYS, evaluate_llm_ablation_matrix
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
from scripts import run_llm_benchmark as benchmark
from test_research_plan_milestones import _make_llm_config, _public_resolver


def ready_response(request):
    """An optimistic reviewer lets the test distinguish a decision from the safety gate."""
    context = json.loads(json.loads(request.content)["messages"][1]["content"])
    evidence = context["evidence_registry"][0]
    answer = {"agent_id": context["agent_id"], "decision": "READY_FOR_REVIEW", "summary": "Mock review",
              "evidence_ids": [evidence["evidence_id"]], "missing_information": [], "confidence": "medium",
              "claims": [{key: evidence[key] for key in ("fact_key", "value", "evidence_id")}]}
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}, "finish_reason": "stop"}],
                                    "usage": {"prompt_tokens": 11, "completion_tokens": 7}})


@pytest.mark.parametrize("trigger", ["E002", "E004"])
@pytest.mark.parametrize("mode", ["on", "off"])
def test_rule_hints_filter_the_recorded_and_wire_context_with_temporal_and_gate_audits(trigger, mode):
    case = seed_cases()[0 if trigger == "E002" else 2]
    wire = []

    def handle(request):
        wire.append(json.loads(json.loads(request.content)["messages"][1]["content"]))
        return ready_response(request)

    matrix = evaluate_llm_ablation_matrix(case, trigger,
        lambda: RunLLM(_make_llm_config(), resolver=_public_resolver, transport=httpx.MockTransport(handle)),
        rule_hints=mode)
    assert matrix["rule_hints_mode"] == mode
    assert matrix["trajectory_execution_order"] == ["B0", "B1", "B3", "A1", "A3", "A4"]
    audited = []
    for trace in matrix["trajectories"].values():
        assert trace["status"] == "completed" and trace["temporal_audit_passed"]
        assert trace["withheld_rule_hint_keys"] == matrix["withheld_rule_hint_keys"]
        report = trace["report"]
        assert trace["initial_conflicts"] == len(report["conflicts"])
        assert trace["initial_conflict_evidence_pairs"] == conflict_evidence_pairs(report["conflicts"])
        assert trace["conflict_evidence_pairs"] == conflict_evidence_pairs(report["unresolved_conflicts"])
        audited.extend(call["input"] for call in trace["model_calls"])
    assert wire == audited
    for context in wire:
        assert set(RULE_HINT_KEYS).intersection(context) == (set(RULE_HINT_KEYS) if mode == "on" else set())
        assert context["events"][-1]["event_id"] == trigger
    assert matrix["trajectories"]["B3"]["pre_gate_decision"] == "READY_FOR_REVIEW"
    assert matrix["trajectories"]["B3"]["final_decision"] in {"NEED_MORE_INFORMATION", "DEFER_DECISION"}
    if trigger == "E004":
        assert any(ctx["phase"] == "discussion" for ctx in wire)
        assert matrix["trajectories"]["B3"]["initial_conflict_evidence_pairs"]


def test_invalid_rule_hint_mode_before_any_model_is_created():
    with pytest.raises(ValueError, match="rule_hints"):
        evaluate_llm_ablation_matrix(seed_cases()[0], "E002", lambda: pytest.fail("unexpected provider"),
                                     rule_hints="auto")


def test_interleave_subset_and_resume_match_the_actual_trajectory_order(tmp_path, monkeypatch):
    monkeypatch.setenv("MDT_LLM_API_KEY", "offline-example")
    monkeypatch.setattr(benchmark, "RunLLM", lambda cfg, **kwargs: RunLLM(
        cfg, resolver=_public_resolver, transport=httpx.MockTransport(ready_response), **kwargs))
    common = ["benchmark", "--mode", "paired", "--base-url", "https://example.com/v1", "--model", "example",
              "--max-cases", "2", "--sleep-seconds", "0", "--interleave", "--rule-hints", "off"]

    def run(directory, *args):
        monkeypatch.setattr(sys, "argv", [*common, "--output-dir", str(directory), *args])
        return benchmark.main()

    batch = tmp_path / "batch"
    assert run(batch) == 0
    archived = json.loads((batch / "llm_paired_results.json").read_bytes())
    matrices = archived["matrices"]
    orders = {sid: matrix["trajectory_execution_order"] for sid, matrix in matrices.items()}
    assert len(set(map(tuple, orders.values()))) == 2
    assert archived["interleave_seed"] == 2026 and archived["interleave_methods"] is True
    for row in archived["scenarios"]:
        assert row["trajectory_execution_order"] == orders[row["scenario_id"]]
    selected = list(orders)[1]
    single = tmp_path / "subset"
    subset = ["--scenario-id", selected]
    assert run(single, *subset, "--max-trajectories", "2") == 3
    with sqlite3.connect(single / "llm_checkpoint.sqlite3") as db:
        assert [row[0] for row in db.execute("SELECT trajectory FROM attempts ORDER BY id")] == orders[selected][:2]
    for changed in (["--interleave-seed", "101"], ["--rule-hints", "on"], ["--repeat-index", "2"]):
        with pytest.raises(SystemExit) as error:
            run(single, *subset, "--resume", *changed)
        assert error.value.code == 2
    assert run(single, *subset, "--resume") == 0
    resumed = json.loads((single / "llm_paired_results.json").read_bytes())
    matrix = resumed["matrices"][selected]
    assert matrix["trajectory_execution_order"] == orders[selected]
    assert [row["trajectory"] for row in resumed["attempt_history"]] == orders[selected]
    assert [r["method_id"] for r in matrix["methods"]] == ["B0", "B1", "B2", "B3", "A1", "A3", "A4"]
