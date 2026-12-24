"""Exercise current blind-review consensus through the local workbench API only."""

import json

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app


PANEL = "/api/v2/review-panel"
CASE = "LUNG-SYN-003"
SID = f"{CASE}:v1:E004"
PAIR = ["E002:progression_confirmed", "E003:progression_confirmed"]


def _data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _initial(client, **differences):
    material = _data(client.get("/api/v2/annotations/material", params={
        "case_id": CASE, "version": 1, "trigger_event_id": "E004",
    }))
    assert material["scenario_id"] == SID
    common = {
        "case_id": CASE, "case_version": 1, "trigger_event_id": "E004",
        "input_sha256": material["input_sha256"], "expected_decision": "DEFER_DECISION",
        "required_agents": ["oncology", "radiology"], "evidence_ids": PAIR,
        "expected_conflicts": ["|".join(PAIR)], "missing_fields": [],
    }
    second = {**common, "annotator_id": "B", "rationale": "独立初标乙", **differences}
    first = {**common, "annotator_id": "A", "rationale": "独立初标甲"}
    for submission in (second, first):
        _data(client.put(f"{PANEL}/submissions/{SID}", json=submission))
    return common, second


def _score(client, expected_count, mode="merged"):
    result = _data(client.post("/api/v2/experiments/evaluate", json={
        "case_ids": [CASE], "trigger_scope": "latest", "reference_source": mode,
    }))
    assert result["annotated_scenario_count"] == expected_count
    scenario, = result["scenarios"]
    assert scenario["scenario_id"] == SID and scenario["annotated"] is bool(expected_count)
    return next(row for row in result["methods"] if row["method_id"] == "B3")


def _adjudicate(client, common):
    return _data(client.put(f"{PANEL}/adjudications/{SID}", json={
        **common, "adjudicator_id": "chair", "adjudication_rationale": "两个同日来源对进展记录不一致。",
    }))


def _export(client, name):
    response = client.get(f"{PANEL}/export/{name}.jsonl")
    assert response.status_code == 200
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


@pytest.mark.parametrize(("difference", "dimension"), [
    ({"evidence_ids": PAIR[:1]}, "evidence_ids"),
    ({"expected_conflicts": []}, "expected_conflicts"),
    ({"expected_decision": "NEED_MORE_INFORMATION"}, "decision"),
])
def test_pending_disputes_exclude_legacy_single_reference_from_merged_scores(tmp_path, difference, dimension):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        _data(client.put(f"/api/v2/annotations/{SID}", json={
            "case_id": CASE, "case_version": 1, "trigger_event_id": "E004",
            "annotator_id": "legacy", "required_agents": ["oncology"], "expected_decision": "READY_FOR_REVIEW",
        }))
        _score(client, 1)
        common, _ = _initial(client, **difference)
        agreement = _data(client.get(f"{PANEL}/agreement"))
        assert agreement["disputed_count"] == agreement["unadjudicated_disputes"] == 1
        dispute, = agreement["disputed_scenarios"]
        assert dispute["scenario_id"] == SID and dispute["disagreement_types"] == [dimension]
        assert dispute["adjudication"] is None
        _score(client, 0)
        _score(client, 1, "single_only")
        decision = _adjudicate(client, common)
        assert decision["source_disagreement_types"] == [dimension]
        scored = _score(client, 1)
        assert scored["conflict_pair_scored_scenarios"] == 1 and scored["conflict_pair_f1"] == 1


def test_adjudicated_pair_and_initial_raters_survive_export_restart_and_scoring(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        common, _ = _initial(client, expected_decision="NEED_MORE_INFORMATION")
        originals = _export(client, "annotations")
        assert {item["annotator_id"] for item in originals} == {"A", "B"}
        decision = _adjudicate(client, common)
        assert sorted(decision["resolved_from_annotators"]) == ["A", "B"]
        assert decision["expected_conflicts"] == common["expected_conflicts"]
    with TestClient(create_app(tmp_path, event_delay=0)) as reopened:
        assert _export(reopened, "annotations") == originals
        assert _export(reopened, "adjudication") == [decision]
        score = _score(reopened, 1)
        assert score["conflict_pair_scored_scenarios"] == 1 and score["conflict_pair_f1"] == 1


def test_semantically_identical_pair_is_unanimous_and_scored(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        _initial(client, evidence_ids=PAIR[::-1], expected_conflicts=[" <-> ".join(PAIR[::-1])])
        assert _data(client.get(f"{PANEL}/agreement"))["disputed_count"] == 0
        score = _score(client, 1)
        assert score["conflict_pair_scored_scenarios"] == 1 and score["conflict_pair_recall"] == 1


def _assert_withdrawn(client, remaining):
    task = next(t for t in _data(client.get(f"{PANEL}/tasks")) if t["scenario_id"] == SID)
    assert task["submission_count"] == remaining and task["adjudicated"] is False
    agreement = _data(client.get(f"{PANEL}/agreement"))
    assert agreement["adjudicated_count"] == 0 and agreement["unadjudicated_disputes"] == int(remaining == 2)
    assert _data(client.get(f"{PANEL}/adjudications")) == []
    assert not _export(client, "adjudication")
    _score(client, 0)


@pytest.mark.parametrize("change", ["evidence", "rationale_only", "delete"])
def test_verdict_depends_on_current_initial_reviews_across_restarts(tmp_path, change):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        common, second = _initial(client, expected_decision="NEED_MORE_INFORMATION")
        verdict = _adjudicate(client, common)
    remaining = 1 if change == "delete" else 2
    with TestClient(create_app(tmp_path, event_delay=0)) as reopened:
        assert _data(reopened.get(f"{PANEL}/adjudications")) == [verdict]
        _score(reopened, 1)
        if change == "delete":
            _data(reopened.delete(f"{PANEL}/submissions/{SID}", params={"annotator_id": "B"}))
        else:
            patch = {"evidence_ids": PAIR[1:]} if change == "evidence" else {"rationale": "乙修订了初标理由"}
            _data(reopened.put(f"{PANEL}/submissions/{SID}", json={**second, **patch}))
        _assert_withdrawn(reopened, remaining)
    with TestClient(create_app(tmp_path, event_delay=0)) as restarted:
        _assert_withdrawn(restarted, remaining)
        # Restoring the initial text must not resurrect a previously withdrawn verdict.
        _data(restarted.put(f"{PANEL}/submissions/{SID}", json=second))
        _assert_withdrawn(restarted, 2)
        _adjudicate(restarted, common)
        _score(restarted, 1)


@pytest.mark.parametrize("defect", ["invalid_json", "mixed_protocol", "mixed_material"])
def test_unreadable_panel_blocks_panel_access_but_preserves_single_scoring(tmp_path, defect):
    path = tmp_path / "multi_rater_reviews.json"
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        common, second = _initial(client)
        _data(client.put(f"/api/v2/annotations/{SID}", json={**common, "annotator_id": "single"}))
    original = path.read_bytes()
    state = json.loads(original)
    row = state["submissions"][SID]["B"]
    row["rationale"] = "private reason"
    if defect == "mixed_protocol":
        row["protocol_version"] = "other"
    elif defect == "mixed_material":
        row["input_sha256"] = "0" * 64
    damaged = json.dumps(state).encode()
    if defect == "invalid_json":
        damaged = damaged[:-1]
    path.write_bytes(damaged)
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        _score(client, 1, "single_only")
        for response in (
            client.get(f"{PANEL}/agreement"), client.get(f"{PANEL}/export/annotations.jsonl"),
            client.put(f"{PANEL}/submissions/{SID}", json=second),
            client.delete(f"{PANEL}/submissions/{SID}", params={"annotator_id": "B"}),
            client.post("/api/v2/experiments/evaluate", json={"case_ids": [CASE]}),
        ):
            assert response.status_code == 503
            assert "REVIEW_PANEL_UNAVAILABLE" in response.text and "private reason" not in response.text
        assert path.read_bytes() == damaged
    path.write_bytes(original)
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        assert len(_export(client, "annotations")) == 2
        _score(client, 1)
