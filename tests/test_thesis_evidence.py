"""Paper tables must be bound to complete paired inputs and contain no individual development data."""

import csv
import io
import json
import socket

import pytest

from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.datasets import prepare_import
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest
from mdt_demo.research.schemas import ResearchCase
from scripts import verify_thesis_evidence as paper
from test_cutoff_readiness import case_with


def comparison(cases):
    roster = {case.case_id: case.case_id for case in cases}
    split = {"dev_families": list(roster), "test_families": [], "case_to_family": roster,
             "family_to_split": dict.fromkeys(roster, "dev")}
    rows = []
    for case in cases:
        for event in case.timeline:
            frozen = freeze_context(case, event.event_id)
            task = material_from_frozen(frozen)
            rows.append({
                "case_id": case.case_id, "case_version": case.version, "trigger_event_id": event.event_id,
                "scenario_id": task["scenario_id"], "case_family_id": case.case_id, "split": "dev",
                "temporal_audit_passed": True, "visible_event_count": len(frozen.timeline),
                "frozen_input_sha256": digest(frozen.model_dump(mode="json")),
                "blind_material_sha256": task["input_sha256"],
            })
    run = paper.baseline.evaluate_dev_baseline
    summary, files = run("fixture", cases, rows, split, {}, replay_baseline=True)
    _, current = run("fixture", cases, rows, split, {})
    files["current.csv"] = current["paired_results.csv"]
    calls = {row["method_id"]: row["total_calls"] for row in summary["methods"]}
    scope = dict(cohort="acrin_unseen", split="dev", scenarios=len(rows), method_rows=8 * len(rows),
                 families=len(roster), B3_calls=calls["B3"], A3_calls=calls["A3"])
    return scope, files


@pytest.fixture(scope="module")
def uneven():
    first = case_with((1, "observation", {"note": "fixture"}))
    second = case_with((1, "follow_up", {"note": "first"}), (2, "follow_up", {"note": "second"}))
    return comparison([first, second.model_copy(update={"case_id": "OTHER"})])


def test_family_weight_is_independent_of_number_of_visits(uneven):
    total, triggers, decisions, _, _ = paper._summarize(*uneven)
    assert total[1:] == (2, 3, 5, 4, 9, 24, "62.5%", "5.500", "2 / 0 / 0")
    assert [entry[1:] for entry in triggers] == [
        ("观察", 1, 1, 0, 1, 8, 7), ("随访", 2, 2, 2, 4, 8, 4),
    ]
    assert decisions[1:] == (3, 0, 0, 2, 0, 0, 0, 0)


@pytest.mark.parametrize("defect", [
    "duplicate", "lost", "cross_scope", "paired_call", "unblinded", "version", "incomplete", "family",
    "frozen", "reference", "other_method", "missing", "unshared", "double_count",
])
def test_wrong_denominators_or_drift_reject_the_whole_comparison(uneven, defect):
    original, files = uneven
    scope = original.copy()
    reader = csv.DictReader(io.StringIO(files["current.csv"].decode()))
    rows = list(reader)
    first = {row["method_id"]: row for row in rows[:8]}
    if defect == "duplicate":
        rows.append(rows[0])
    elif defect == "lost":
        rows.pop()
    elif defect == "cross_scope":
        scope["split"] = "test"
    elif defect == "paired_call":
        scope["A3_calls"] -= 1
    elif defect == "unblinded":
        first["A2"]["expected_decision"] = "READY_FOR_REVIEW"
    elif defect == "version":
        first["A2"]["matrix_protocol_version"] = "mock-matrix-v2"
    elif defect == "incomplete":
        first["B3"]["status"] = "failed"
    elif defect == "family":
        first["A2"]["case_family_id"] = "OTHER"
    elif defect == "frozen":
        first["A2"]["frozen_input_sha256"] = "0" * 64
    elif defect == "reference":
        first["A2"]["blind_material_sha256"] = "0" * 64
    elif defect == "other_method":
        first["A1"]["agent_calls"] = "7"
    elif defect == "missing":
        first["A2"]["missing_count"] = "42"
    elif defect == "unshared":
        first["B2"]["trajectory_id"] = "A4"
    else:
        first["B3"]["selected_agents"] = '["oncology", "oncology"]'
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=reader.fieldnames)
    writer.writeheader()
    writer.writerows(rows)
    with pytest.raises(ValueError):
        paper._summarize(scope, {**files, "current.csv": buf.getvalue().encode()})


def test_public_demo_reconciles_each_source_and_rejects_a_forged_citation(monkeypatch):
    path = paper.ROOT / "data/acrin_6668/local_sample.json"
    records = prepare_import("research_json", path.read_bytes(), max_cases=12)
    cases = [ResearchCase.model_validate(row) for row in records.cases[:2]]
    _, _, totals, old, new = paper._summarize(*comparison(cases))
    reasons, recency, windows, _, _, _ = paper._acrin_sources(cases, old, new)
    assert reasons[-1][1:3] == (totals[-1], totals[-2])
    assert recency[0][1] == recency[1][1] > 0
    assert all(row[1] + row[2] == recency[0][1] for row in windows)
    assert all(row[4] <= row[3] <= recency[0][2] for row in windows)
    original = paper.infer_semantic_completeness

    def wrong_field(*args, **kwargs):
        result = original(*args, **kwargs)
        if not kwargs["replay_baseline"] and result["semantic_inferred"]:
            result["semantic_inferred"][0]["source_evidence_id"] = "OTHER:histology"
        return result

    monkeypatch.setattr(paper, "infer_semantic_completeness", wrong_field)
    with pytest.raises(ValueError):
        paper._acrin_sources(cases, old, new)


def test_draft_must_contain_each_selected_table_exactly_once():
    tables = {"usage": "observed"}
    section = paper._section("usage", "observed")
    paper.check_draft(section, tables)
    for changed in ("", section + section, section.replace("observed", "different"), section[:-4]):
        with pytest.raises(ValueError):
            paper.check_draft(changed, tables)


def test_clean_checkout_verifies_synthetic_table_and_reports_omissions(tmp_path, capsys, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external dependency")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(paper, "development", forbidden)
    assert paper.main(["--synthetic-only", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["checked"] == ["behavior"] and report["unchecked"] == list(paper.GROUPS[1:])
    assert report["pilot_sha256"] is None and report["files_sha256"] == {}
    assert paper.main(["--synthetic-only", "--print-tables"]) == 0
    assert capsys.readouterr().out.strip() in paper.DRAFT.read_text()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure", ["absent", "raw", "pilot", "manuscript"])
def test_failure_never_prints_a_partial_result_or_private_record(tmp_path, capsys, monkeypatch, failure):
    def bad_source(*args, **kwargs):
        raise ValueError("PRIVATE_RECORD")

    args = ["--cache-dir", str(tmp_path), "--json"]
    if failure == "raw":
        monkeypatch.setattr(paper.baseline, "reproduce", bad_source)
    if failure in ("pilot", "manuscript"):
        monkeypatch.setattr(paper, "development", lambda *args: ({}, {}))
        path = tmp_path / "private.json"
        path.write_text("PRIVATE_RECORD")
        if failure == "pilot":
            args.extend(["--pilot-plan", str(path)])
        else:
            monkeypatch.setattr(paper, "DRAFT", path)
    with pytest.raises(SystemExit) as stop:
        paper.main(args)
    out, err = capsys.readouterr()
    assert stop.value.code == 2 and not out and "核对失败" in err
    assert all(token not in err for token in ("PRIVATE_RECORD", "Traceback", str(tmp_path), "private.json"))
