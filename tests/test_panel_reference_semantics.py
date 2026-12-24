"""Workbench conflict annotations must keep their coverage and provenance on export."""

import re

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app
from mdt_demo.research.experiments import load_annotations_file
from test_panel_current_consensus import CASE, PAIR, PANEL, SID, _data, _export, _score


@pytest.fixture
def panel(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        yield client


def _submit(client, rater, **fields):
    return _data(client.put(f"{PANEL}/submissions/{SID}", json={
        "case_id": CASE, "case_version": 1, "trigger_event_id": "E004",
        "annotator_id": rater, "required_agents": ["oncology", "radiology"],
        "expected_decision": "DEFER_DECISION", "evidence_ids": PAIR,
        "rationale": f"独立初标 {rater}", **fields,
    }))


def _verdict(client, **fields):
    return client.put(f"{PANEL}/adjudications/{SID}", json={
        "case_id": CASE, "case_version": 1, "trigger_event_id": "E004",
        "adjudicator_id": "chair", "required_agents": ["oncology", "radiology"],
        "expected_decision": "DEFER_DECISION", "evidence_ids": PAIR,
        "adjudication_rationale": "复核同日记录", **fields,
    })


def _dispute(client):
    agreement = _data(client.get(f"{PANEL}/agreement"))
    assert agreement["unadjudicated_disputes"] == 1
    dispute, = agreement["disputed_scenarios"]
    assert dispute["scenario_id"] == SID
    return dispute


def _load_export(client, tmp_path):
    response = client.get(f"{PANEL}/export/adjudication.jsonl")
    assert response.status_code == 200
    output = tmp_path / "adjudication.jsonl"
    output.write_bytes(response.content)
    loaded = load_annotations_file(output)
    assert list(loaded) == [SID] and loaded[SID]["annotator_id"] == "chair"
    return loaded[SID]


@pytest.mark.parametrize("explicit", [False, True])
def test_unanimous_omission_and_confirmed_no_conflict_have_different_denominators(panel, explicit):
    fields = {"expected_conflicts": []} if explicit else {}
    for rater in ("A", "B"):
        _submit(panel, rater, **fields)
    assert _data(panel.get(f"{PANEL}/agreement"))["disputed_count"] == 0
    rows = _export(panel, "annotations")
    assert len(rows) == 2
    assert all(("expected_conflicts" in row) is explicit for row in rows)
    score = _score(panel, 1)
    for prefix in ("conflict_fact", "conflict_pair"):
        assert score[f"{prefix}_scored_scenarios"] == int(explicit)
        assert score[f"{prefix}_empty_reference_count"] == int(explicit)


@pytest.mark.parametrize("answer", [[], ["|".join(PAIR)]])
def test_omitted_and_explicit_conflicts_require_an_explicit_verdict(panel, tmp_path, answer):
    _submit(panel, "A")
    _submit(panel, "B", expected_conflicts=answer)
    assert _dispute(panel)["disagreement_types"] == ["expected_conflicts"]
    _score(panel, 0)
    missing = _verdict(panel)
    assert missing.status_code == 422 and missing.json()["error"]["code"] == "CONFLICT_REVIEW_REQUIRED"
    assert _export(panel, "adjudication") == []
    assert _dispute(panel)["adjudication"] is None
    _data(_verdict(panel, expected_conflicts=answer))
    assert _load_export(panel, tmp_path)["expected_conflicts"] == answer
    score = _score(panel, 1)
    assert score["conflict_pair_scored_scenarios"] == 1
    assert score["conflict_pair_empty_reference_count"] == int(not answer)


def test_dispute_fingerprint_rejects_a_stale_chair_form_and_keeps_cli_compatibility(panel, tmp_path):
    _submit(panel, "A")
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION")
    original = _dispute(panel)["submissions_sha256"]
    assert re.fullmatch("[a-f0-9]{64}", original)
    assert _dispute(panel)["submissions_sha256"] == original
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION", rationale="修订后的判断依据")
    current = _dispute(panel)["submissions_sha256"]
    assert current != original
    stale = _verdict(panel, submissions_sha256=original)
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "REVIEW_SUBMISSIONS_CHANGED"
    assert _export(panel, "adjudication") == []
    _score(panel, 0)
    _data(_verdict(panel, submissions_sha256=current))
    assert _load_export(panel, tmp_path)["expected_conflicts"] is None
    assert _score(panel, 1)["conflict_pair_scored_scenarios"] == 0


@pytest.mark.parametrize("answer", [[], ["|".join(PAIR)]])
def test_decision_only_verdict_keeps_agreed_conflict_assessment(panel, tmp_path, answer):
    _submit(panel, "A", expected_conflicts=answer)
    _submit(panel, "B", expected_conflicts=answer, expected_decision="NEED_MORE_INFORMATION")
    assert _dispute(panel)["disagreement_types"] == ["decision"]
    first = _data(_verdict(panel))
    assert first["expected_conflicts"] == answer
    assert _data(_verdict(panel)) == first
    assert _load_export(panel, tmp_path)["expected_conflicts"] == answer
    score = _score(panel, 1)
    assert score["conflict_pair_scored_scenarios"] == 1
    assert score["conflict_pair_empty_reference_count"] == int(not answer)


def test_blank_items_never_count_as_confirmed_no_conflict(panel):
    _submit(panel, "A", expected_conflicts=[])
    old = _submit(panel, "B")
    bad = {k: v for k, v in old.items() if k not in {"created_at", "updated_at", "scenario_id"}}
    bad["expected_conflicts"] = ["   "]
    assert panel.put(f"{PANEL}/submissions/{SID}", json=bad).status_code == 422
    assert _verdict(panel, expected_conflicts=["\t"]).status_code == 422
    assert _dispute(panel)["disagreement_types"] == ["expected_conflicts"]
    _score(panel, 0)


@pytest.mark.parametrize("answer", [[], ["|".join(PAIR)]])
def test_incomplete_edit_cannot_turn_dispute_into_unanimity(panel, answer):
    _submit(panel, "A")
    saved = _submit(panel, "B", expected_conflicts=answer)
    before = _dispute(panel)
    body = {k: v for k, v in saved.items() if k not in {"created_at", "updated_at", "scenario_id", "expected_conflicts"}}
    response = panel.put(f"{PANEL}/submissions/{SID}", json={**body, "rationale": "修订理由"})
    assert response.status_code == 422 and "CONFLICT_REVIEW_REQUIRED" in response.text
    assert _dispute(panel) == before
    _score(panel, 0)
    _submit(panel, "B", rationale="修订理由", expected_conflicts=answer)
    assert _dispute(panel)["submissions_sha256"] != before["submissions_sha256"]


@pytest.mark.parametrize("initial", [{}, {"expected_conflicts": []}])
def test_legacy_verdict_edit_cannot_replace_manual_conflicts_or_evidence(panel, initial):
    _submit(panel, "A", **initial)
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION", **initial)
    manual = _data(_verdict(panel, expected_conflicts=["|".join(PAIR)], evidence_ids=PAIR[:1]))
    incomplete = _verdict(panel, adjudication_rationale="修改理由")
    assert incomplete.status_code == 422 and "CONFLICT_REVIEW_REQUIRED" in incomplete.text
    assert _export(panel, "adjudication") == [manual]
    updated = _data(_verdict(panel, expected_conflicts=[], evidence_ids=PAIR[:1], adjudication_rationale="修改理由"))
    assert updated["expected_conflicts"] == []


def test_changing_verdict_evidence_requires_current_initial_binding(panel):
    _submit(panel, "A")
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION")
    manual = _data(_verdict(panel, evidence_ids=PAIR[:1]))
    response = _verdict(panel, adjudication_rationale="修改理由")
    assert response.status_code == 409 and "REVIEW_BINDING_REQUIRED" in response.text
    assert _export(panel, "adjudication") == [manual]
    updated = _data(_verdict(panel, submissions_sha256=manual["submissions_sha256"]))
    assert updated["evidence_ids"] == PAIR
