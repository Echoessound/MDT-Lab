"""Binding, legacy handling and atomicity of synthetic workbench adjudications."""

import json
import re

import pytest

from mdt_demo.research import adjudication as panel
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.seeds import seed_cases


CASE = "LUNG-SYN-003"
SID = f"{CASE}:v1:E004"


@pytest.fixture
def reviews():
    case = next(case for case in seed_cases() if case.case_id == CASE)
    material = review_material(case, "E004")
    common = {
        "case_id": CASE, "case_version": 1, "trigger_event_id": "E004",
        "input_sha256": material["input_sha256"], "required_agents": ["oncology", "radiology"],
        "expected_decision": "DEFER_DECISION", "evidence_ids": ["E002:progression_confirmed"],
    }
    return (
        {**common, "annotator_id": "A", "rationale": "初标甲"},
        {**common, "annotator_id": "B", "rationale": "初标乙", "expected_decision": "NEED_MORE_INFORMATION"},
        {**common, "adjudicator_id": "chair", "adjudication_rationale": "同日来源记录不一致。"},
    )


@pytest.fixture
def resolved(tmp_path, reviews):
    store = panel.MultiRaterStore(tmp_path / "panel.json")
    first, second, decision = reviews
    for item in (second, first):
        store.upsert_submission(SID, panel.MultiRaterSubmissionInput(**item))
    verdict = store.upsert_adjudication(SID, panel.AdjudicationInput(**decision))
    return store, verdict


def test_verdict_is_bound_to_initial_reviews_and_survives_a_repeated_submission(resolved, reviews):
    store, verdict = resolved
    assert re.fullmatch("[a-f0-9]{64}", verdict["submissions_sha256"])
    assert verdict["resolved_from_annotators"] == ["A", "B"]
    store.upsert_submission(SID, panel.MultiRaterSubmissionInput(**reviews[1]))
    for current in (store, panel.MultiRaterStore(store.path)):
        assert current.map_adjudications() == {SID: verdict}
        assert json.loads(current.export_adjudication_jsonl()) == verdict
        assert current.resolve_gold_references()[SID]["reference_source"] == "adjudicated_consensus"


@pytest.mark.parametrize("defect", ["unbound_legacy", "changed_initial_reason", "wrong_digest"])
def test_unverifiable_saved_verdict_stays_out_of_all_current_views_without_rewriting(resolved, defect):
    store, _ = resolved
    data = json.loads(store.path.read_bytes())
    if defect == "unbound_legacy":
        data = {key: data[key] for key in ("submissions", "adjudications")}
        data["adjudications"][SID].pop("submissions_sha256")
        for item in [*data["submissions"][SID].values(), data["adjudications"][SID]]:
            item["expected_conflicts"] = []
    elif defect == "changed_initial_reason":
        data["submissions"][SID]["A"]["rationale"] = "修订初标理由"
    else:
        data["adjudications"][SID]["submissions_sha256"] = "0" * 64
    original = json.dumps(data, ensure_ascii=False).encode()
    store.path.write_bytes(original)
    current = panel.MultiRaterStore(store.path)
    assert current.scenario_rater_status(SID)["adjudicated"] is False
    assert current.list_adjudications() == [] and current.map_adjudications() == {}
    assert not current.export_adjudication_jsonl()
    assert SID not in current.resolve_gold_references()
    report = current.agreement_report()
    assert report["adjudicated_count"] == 0 and report["unadjudicated_disputes"] == 1
    assert report["disputed_scenarios"][0]["adjudication"] is None
    assert len(current.submissions_for_scenario(SID)) == 2
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("action", ["edit", "withdraw"])
def test_failed_atomic_replace_keeps_initial_reviews_and_verdict_together(resolved, reviews, monkeypatch, action):
    store, verdict = resolved
    before = store.path.read_bytes()
    initial = store.export_annotations_jsonl()

    def fail_replace(*args, **kwargs):
        raise OSError("simulated write failure")

    with monkeypatch.context() as patch:
        patch.setattr(panel.os, "replace", fail_replace)
        with pytest.raises(OSError, match="simulated"):
            if action == "edit":
                changed = {**reviews[0], "rationale": "修改理由"}
                store.upsert_submission(SID, panel.MultiRaterSubmissionInput(**changed))
            else:
                store.delete_submission(SID, "B")
    assert store.path.read_bytes() == before
    assert list(store.path.parent.iterdir()) == [store.path]
    for current in (store, panel.MultiRaterStore(store.path)):
        assert current.export_annotations_jsonl() == initial
        assert current.list_adjudications() == [verdict]


@pytest.mark.parametrize("change", [
    {"adjudicator_id": None}, {"adjudicator_id": "  "}, {"adjudicator_id": " A "},
    {"case_version": 2}, {"trigger_event_id": "E003"}, {"expected_conflicts": None},
])
def test_restart_retires_incomplete_or_mismatched_resolution(tmp_path, reviews, change):
    store = panel.MultiRaterStore(tmp_path / "panel.json")
    a, b, chair = reviews
    store.upsert_submission(SID, panel.MultiRaterSubmissionInput(**a, expected_conflicts=[]))
    store.upsert_submission(SID, panel.MultiRaterSubmissionInput(**b))
    store.upsert_adjudication(SID, panel.AdjudicationInput(**chair, expected_conflicts=[]))
    data = json.loads(store.path.read_bytes())
    row = data["adjudications"][SID]
    for key, value in change.items():
        if value is None:
            row.pop(key)
        else:
            row[key] = value
    store.path.write_text(json.dumps(data), encoding="utf-8")
    reopened = panel.MultiRaterStore(store.path)
    assert not reopened.list_adjudications() and not reopened.resolve_gold_references()
    assert reopened.agreement_report()["unadjudicated_disputes"] == 1


@pytest.mark.parametrize("defect", ["duplicate_key", "not_json", "wrong_reviewer", "wrong_cutoff", "blank_conflict"])
def test_malformed_initial_store_never_looks_like_a_valid_or_empty_panel(resolved, defect):
    store, _ = resolved
    data = json.loads(store.path.read_bytes())
    row = data["submissions"][SID]["B"]
    if defect == "wrong_reviewer":
        row["annotator_id"] = "A"
    elif defect == "wrong_cutoff":
        row["trigger_event_id"] = "E003"
    elif defect == "blank_conflict":
        row["expected_conflicts"] = [" "]
    raw = json.dumps(data).encode()
    if defect == "duplicate_key":
        raw = b'{"submissions": {},' + raw[1:]
    if defect == "not_json":
        raw = b'{"private_reason":'
    store.path.write_bytes(raw)
    with pytest.raises(ValueError, match="无法读取多人盲标原件"):
        panel.MultiRaterStore(store.path)
    assert store.path.read_bytes() == raw


def test_legacy_unanimous_implicit_empty_lists_are_unscored_on_reexport(resolved):
    store, _ = resolved
    data = json.loads(store.path.read_bytes())
    rows = data["submissions"][SID]
    for row in rows.values():
        row.update(expected_conflicts=[], expected_decision="DEFER_DECISION")
    legacy = json.dumps({"submissions": {SID: rows}, "adjudications": {}}).encode()
    store.path.write_bytes(legacy)
    current = panel.MultiRaterStore(store.path)
    assert "expected_conflicts" not in current.resolve_gold_references()[SID]
    exported = [json.loads(line) for line in current.export_annotations_jsonl().splitlines()]
    assert len(exported) == 2
    assert all(r["panel_format_version"] == 2 and "expected_conflicts" not in r for r in exported)
    assert store.path.read_bytes() == legacy


def test_last_withdrawal_cannot_restore_old_single_person_reference_after_restart(resolved):
    store, _ = resolved
    legacy = {SID: {"annotator_id": "old"}, "elsewhere": {"annotator_id": "unrelated"}}
    for rater in ("A", "B"):
        store.delete_submission(SID, rater)
        store = panel.MultiRaterStore(store.path)
        assert set(store.resolve_gold_references(legacy)) == {"elsewhere"}
    assert store.submission_counts() == {} and not store.list_adjudications()
