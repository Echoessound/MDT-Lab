"""End-to-end source timing replay on a small local, non-study release."""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import socket
import sys

import pytest

from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort, select_split
from scripts import audit_acrin_sources as audit


EXAMPLE = Path(__file__).resolve().parents[1] / "data/acrin_6668/local_sample.json"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def release(tmp_path, monkeypatch):
    parent = tmp_path / "outputs/acrin_6668_increment_v1"
    inputs = parent / "inputs"
    inputs.mkdir(parents=True)
    sample = inputs / "sample.json"
    sample.write_bytes(EXAMPLE.read_bytes())
    cases, manifest, rows = prepare_cohort(
        [("research_json", sample, 12)], trigger_scope="all", dev_ratio=.5, seed=2026,
    )
    files = manifest_files(manifest, rows)
    publish_cohort(parent / "frozen_cohort", files)
    dev_cases, dev = select_split(cases, rows, "dev")
    # Omit an entire family to ensure the audit uses only the selected development subset.
    active = dev_cases[1:]
    selected = {case.case_id for case in active}
    selected_rows = {r["scenario_id"]: r for r in dev if r["case_id"] in selected}
    subset = manifest_files(manifest, list(selected_rows.values()))["scenario_manifest.jsonl"]
    organizer = parent.with_name(parent.name + "_unseen") / "organizer"
    organizer.mkdir(parents=True)
    (organizer / "scenario_manifest.jsonl").write_bytes(subset)
    pins = {name: _sha(raw) for name, raw in files.items()}
    pins["subset_manifest.jsonl"] = _sha(subset)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/dev_baseline_sha256.json").write_text(json.dumps({"acrin_unseen": pins}))
    first = active[0]
    task = review_material(first, first.timeline[0].event_id)
    raw = json.dumps(task).encode() + b"\n"
    (organizer / audit.packets.TASKS).write_bytes(raw)
    for key, value in (("ROOT", tmp_path), ("RELEASE", organizer), ("TASK_SHA256", _sha(raw)),
                       ("SCOPE_SHA256", _sha(subset))):
        monkeypatch.setattr(audit.packets, key, value)

    def inspect_scope(cases, cache):
        # Byte/column reconciliation against ZIP files is tested separately.
        assert cache == tmp_path / "data/raw/external"
        assert cases == active
        return {"events": len(selected_rows), "radiotherapy_pairs": {"reversed": 0}}

    monkeypatch.setattr(audit, "audit_source_events", inspect_scope)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("unexpected network"))
    monkeypatch.setattr(sys, "argv", ["audit_acrin_sources"])
    return active, selected_rows, {task["scenario_id"]: task}


def test_replay_is_aggregate_only_and_repeatable(release, capsys, tmp_path):
    cases, rows, _ = release
    before = {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()}
    assert audit.main() == 0
    text = capsys.readouterr().out
    assert audit.main() == 0 and capsys.readouterr().out == text
    assert {f: f.read_bytes() for f in tmp_path.rglob("*") if f.is_file()} == before
    assert "ACRIN-6668-" not in text and "source_record_locator" not in text
    assert "entryage" not in text and "patient" not in text
    report = json.loads(text)
    cutoffs = report["cutoffs"]
    assert cutoffs["replayed"] == cutoffs["blocked"] + cutoffs["registration_visible"] == len(rows)
    assert cutoffs["blocked"] > 0
    pool = cutoffs["capacity"]
    assert pool["visible"]["all"]["families"] == len(cases) - 1
    assert pool["visible"]["all"]["scenarios"] > pool["later"]["all"]["scenarios"]
    assert pool["visible_without_notice"]["all"]["scenarios"] < pool["visible"]["all"]["scenarios"]
    # Non-completion receipts can be observations after registration. Count
    # from the sample itself, independently of the manifest's warning labels.
    expected = []
    for case in cases[1:]:
        registered = next(e.occurred_at for e in case.timeline if e.event_id.endswith("_register"))
        expected.extend(case.case_id for e in case.timeline
                        if e.event_type == "observation" and e.occurred_at > registered
                        and sum(t.occurred_at == e.occurred_at for t in case.timeline) == 1)
    assert expected
    assert pool["later_without_notice"]["all"]["by_trigger"]["observation"] == {
        "scenarios": len(expected), "families": len(set(expected)),
    }
    assert cutoffs["excluded_calibration_families"] == 1


def test_reversed_pair_sensitivity_removes_entire_family_only_once(release):
    cases, rows, tasks = release
    flagged = {cases[0].case_id, cases[1].case_id}
    result = audit._cutoffs(cases, rows, tasks, flagged)
    assert result["reversed_family_calibration_overlap"] == 1
    assert result["reversed_family_scenarios"] == sum(len(c.timeline) for c in cases[:2])
    for label, estimates in result["capacity"].items():
        reduced = estimates["exclude_reversed_families"]
        assert reduced["families"] == len(cases) - 2
        assert reduced["scenarios"] < estimates["all"]["scenarios"]
        assert reduced["max_balanced_total"] <= estimates["all"]["max_balanced_total"]


@pytest.mark.parametrize("defect", ["split", "family", "version", "visible_count", "warning", "frozen", "blind", "missing",
                                    "extra", "duplicate", "task", "not_blocked", "not_visible"])
def test_mismatched_or_incomplete_replay_fails(release, defect, monkeypatch):
    cases, rows, tasks = deepcopy(release)
    sid = next(iter(tasks))
    row = rows[sid]
    if defect == "split":
        row["split"] = "test"
    elif defect == "family":
        row["case_family_id"] = "OTHER"
    elif defect == "version":
        row["case_version"] = True
    elif defect == "visible_count":
        row["visible_event_count"] = True
    elif defect == "warning":
        row["temporal_audit_warnings"] = ["wrong"]
    elif defect in {"frozen", "blind"}:
        row["frozen_input_sha256" if defect == "frozen" else "blind_material_sha256"] = "a" * 64
    elif defect == "missing":
        rows.pop(next(k for k in rows if k != sid))
    elif defect == "extra":
        rows["OTHER"] = row
    elif defect == "duplicate":
        cases.append(cases[0])
    elif defect == "task":
        tasks[sid]["events"][0]["facts"]["offset_days"] = True
    elif defect == "not_blocked":
        monkeypatch.setattr(audit, "require_visible_registration", lambda *_: None)
    else:
        def blocked(*_):
            raise ValueError
        monkeypatch.setattr(audit, "require_visible_registration", blocked)
    with pytest.raises(ValueError):
        audit._cutoffs(cases, rows, tasks, set())


@pytest.mark.parametrize("target", ["parent", "scope", "calibration", "source", "inputs"])
def test_bad_release_returns_nonzero_without_details_or_partial_report(release, tmp_path, monkeypatch, capsys, target):
    if target == "parent":
        path = tmp_path / "docs/dev_baseline_sha256.json"
        data = json.loads(path.read_bytes())
        data["acrin_unseen"]["dataset_manifest.json"] = "a" * 64
        path.write_text(json.dumps(data))
    elif target == "scope":
        monkeypatch.setattr(audit.packets, "SCOPE_SHA256", "b" * 64)
    elif target == "calibration":
        (audit.packets.RELEASE / audit.packets.TASKS).write_text("private")
    elif target == "inputs":
        (tmp_path / "outputs/acrin_6668_increment_v1/inputs/sample.json").write_text("private")
    else:
        def fail(*_):
            raise ValueError("private")
        monkeypatch.setattr(audit, "audit_source_events", fail)
    assert audit.main() == 2
    output = capsys.readouterr()
    assert not output.out and "核验失败" in output.err
    assert all(x not in output.err for x in ("private", str(tmp_path), "ACRIN-6668-", "Traceback"))
