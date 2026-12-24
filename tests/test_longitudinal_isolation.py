"""Offline workbench readouts must stay independent of registration demographics."""

from collections import Counter
from unittest.mock import Mock

import pytest

from mdt_demo.research import consensus_metrics, engine
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.workflow_designer import evaluate_ablation_matrix
from test_acrin_benchmark_timing import REGISTER, adapter_case


@pytest.fixture
def source(adapter_case):
    data = adapter_case.model_dump(mode="json")
    data["unplaced_records"] = [{
        "record_id": "untimed", "title": "Undated fixture", "facts": {"undated_canary": True},
        "source": data["provenance"][0]["source_name"], "source_record_id": "untimed",
        "source_record_locator": "fixture", "source_fields": {"undated_canary": "field"},
    }]
    return ResearchCase.model_validate(data)


def _check_projection(value):
    if isinstance(value, dict):
        assert value.keys().isdisjoint({"patient", "age", "sex", "case_snapshot", "unplaced_records", "undated_canary"})
        for child in value.values():
            _check_projection(child)
    elif isinstance(value, list):
        for child in value:
            _check_projection(child)


def test_all_three_routes_receive_only_the_frozen_prefix(source, monkeypatch):
    execute = Mock(wraps=engine.execute)
    monkeypatch.setattr(consensus_metrics, "execute", execute)
    result = consensus_metrics.compute_case_longitudinal_dynamics(source)
    ids = [e.event_id for e in source.timeline]
    assert ids[:4] == ["E001", "000_same_day", REGISTER, "E002"]
    assert source.timeline[1].occurred_at == source.timeline[2].occurred_at == source.timeline[3].occurred_at
    assert [item["event_id"] for item in result["checkpoints"]] == ids
    seen = Counter()
    for call in execute.call_args_list:
        frozen, request = call.args[:2]
        assert request.mode == "mock" and not frozen.unplaced_records
        assert frozen.timeline == source.timeline[:ids.index(request.trigger_event_id) + 1]
        seen[request.trigger_event_id, request.routing_mode] += 1
    assert seen == Counter((eid, mode) for eid in ids for mode in ("event", "adaptive", "fixed"))


def test_registration_fields_do_not_influence_mock_inputs_or_readouts(source, monkeypatch):
    mock = Mock(wraps=engine._mock)
    monkeypatch.setattr(engine, "_mock", mock)

    def replay(case):
        mock.reset_mock()
        outputs = [
            consensus_metrics.compute_case_longitudinal_dynamics(case),
            evaluate_ablation_matrix(case, "E001"),
            evaluate_ablation_matrix(case, "000_same_day"),
        ]
        inputs = [call.args[0] for call in mock.call_args_list]
        assert inputs
        for context in inputs:
            if context["trigger_event"]["event_id"] in {"E001", "000_same_day"}:
                assert REGISTER not in {e["event_id"] for e in context["events"]}
        _check_projection([inputs, outputs])
        return inputs, outputs

    altered = source.model_dump(mode="json")
    altered["patient"] = {"age": source.patient.age + 1, "sex": "other"}
    assert replay(source) == replay(ResearchCase.model_validate(altered))
