"""A resolution belongs to the disputed cutoff and original independent submissions."""

import csv
import json
import re

import pytest

from mdt_demo.research.blind_csv import (
    ADJUDICATION_COLUMNS,
    BLANK_COLUMNS,
    build_blind_adjudication_bundle,
    load_blind_tasks,
    parse_adjudication_csv,
)
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.seeds import seed_cases


def _write(path, columns, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)


def _sheet(output):
    with (output / "adjudication_sheet_blank.csv").open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.fixture
def batch(tmp_path):
    case = seed_cases()[2]
    tasks = tmp_path / "tasks.jsonl"
    materials = [review_material(case, trigger) for trigger in ("E002", "E003")]
    tasks.write_text("".join(json.dumps(item) + "\n" for item in materials))
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    a = [{
        "scenario_id": item["scenario_id"], "input_sha256": item["input_sha256"],
        "annotator_id": "A", "protocol_version": "v1", "required_agents": "oncology;radiology",
        "expected_decision": "NEED_MORE_INFORMATION", "evidence_ids": "E002:imaging_complete",
        "missing_fields": "histology", "expected_conflicts": "", "rationale": "待补记录。",
    } for item in materials]
    b = [{**row, "annotator_id": "B"} for row in a]
    b[1].update(expected_decision="DEFER_DECISION", rationale="请复核同日记录。")
    _write(files[0], BLANK_COLUMNS, a)
    _write(files[1], BLANK_COLUMNS, b)
    initial = tmp_path / "initial"
    assert not build_blind_adjudication_bundle(tasks, files, initial)["gold_emitted"]
    dispute, = _sheet(initial)
    dispute.update(adjudicator_id="chair", protocol_version="v1", expected_decision="DEFER_DECISION",
                   required_agents="oncology", adjudication_rationale="两份进展记录相互矛盾。")
    return tasks, files, a, b, dispute


@pytest.mark.parametrize("index", [0, 1])
def test_ordinary_third_rater_csv_is_parseable_but_cannot_adjudicate(tmp_path, batch, index):
    tasks, files, a, _, _ = batch
    third = tmp_path / "C.csv"
    _write(third, BLANK_COLUMNS, [{**a[index], "annotator_id": "C", "expected_decision": "READY_FOR_REVIEW"}])
    assert parse_adjudication_csv(third, load_blind_tasks(tasks))[a[index]["scenario_id"]]["adjudicator_id"] == "C"
    out = tmp_path / "final"
    with pytest.raises(ValueError, match="本轮争议表"):
        build_blind_adjudication_bundle(tasks, files, out, adjudication_csv=third)
    assert not out.exists()


def test_previously_disputed_cutoff_cannot_override_current_unanimity(tmp_path, batch):
    tasks, files, a, _, resolved = batch
    _write(files[1], BLANK_COLUMNS, [{**row, "annotator_id": "B"} for row in a])
    path = tmp_path / "resolved.csv"
    _write(path, ADJUDICATION_COLUMNS, [resolved])
    with pytest.raises(ValueError, match="无争议|已一致"):
        build_blind_adjudication_bundle(tasks, files, tmp_path / "final", adjudication_csv=path)
    assert not (tmp_path / "final").exists()


def test_third_rater_cannot_replace_an_entirely_unanimous_batch(tmp_path, batch):
    tasks, files, a, _, _ = batch
    _write(files[1], BLANK_COLUMNS, [{**row, "annotator_id": "B"} for row in a])
    third = tmp_path / "C.csv"
    _write(third, BLANK_COLUMNS, [{**row, "annotator_id": "C", "expected_decision": "READY_FOR_REVIEW"} for row in a])
    with pytest.raises(ValueError, match="无争议"):
        build_blind_adjudication_bundle(tasks, files, tmp_path / "final", adjudication_csv=third)
    assert not (tmp_path / "final").exists()


@pytest.mark.parametrize(("field", "value"), [
    ("rationale", "仅修改复核理由。"),
    ("expected_decision", "READY_FOR_REVIEW"),
    ("evidence_ids", "E003:imaging_complete"),
    ("required_agents", "oncology"),
    ("missing_fields", "pathology_confirmed"),
    ("expected_conflicts", "progression_confirmed"),
    ("annotator_id", "B2"),
    ("protocol_version", "v2"),
])
def test_stale_resolution_rejected_even_while_decision_dispute_persists(tmp_path, batch, field, value):
    tasks, files, a, b, resolved = batch
    if field in {"annotator_id", "protocol_version"}:
        b[0][field] = value
    if field == "protocol_version":
        for row in [*a, resolved]:
            row[field] = value
        _write(files[0], BLANK_COLUMNS, a)
    b[1][field] = value
    _write(files[1], BLANK_COLUMNS, b)
    path = tmp_path / "resolved.csv"
    _write(path, ADJUDICATION_COLUMNS, [resolved])
    out = tmp_path / "final"
    with pytest.raises(ValueError, match="本轮争议表"):
        build_blind_adjudication_bundle(tasks, files, out, adjudication_csv=path)
    assert not out.exists()


def test_binding_is_per_cutoff_and_stable_across_rater_order_and_normalization(tmp_path, batch):
    tasks, files, _, b, resolved = batch
    assert re.fullmatch("[0-9a-f]{64}", resolved["submissions_sha256"])
    b[0]["rationale"] = "不同截点的修订。"
    b[1].update(required_agents="radiology, oncology", rationale="  请复核同日记录。 ")
    _write(files[1], BLANK_COLUMNS, b)
    path = tmp_path / "resolved.csv"
    _write(path, ADJUDICATION_COLUMNS, [resolved])
    out = tmp_path / "final"
    result = build_blind_adjudication_bundle(tasks, files[::-1], out, adjudication_csv=path)
    assert result["gold_emitted"] and result["adjudicated_count"] == 1
    assert _sheet(out)[0]["submissions_sha256"] == resolved["submissions_sha256"]
    first, second = map(json.loads, (out / "adjudication.jsonl").read_text().splitlines())
    assert first["reference_source"] == "unanimous_multi_rater"
    assert second["adjudication_rationale"] == resolved["adjudication_rationale"]


@pytest.mark.parametrize(("field", "value", "error"), [
    ("adjudication_rationale", " \t ", "adjudication_rationale"),
    ("submissions_sha256", "", "本轮争议表"),
    ("submissions_sha256", "0" * 64, "本轮争议表"),
    ("disagreement_types", "missing_fields", "本轮争议表"),
    ("rater_summaries", "替换了原始初标摘要", "本轮争议表"),
])
def test_invalid_backfill_cannot_emit_consensus(tmp_path, batch, field, value, error):
    tasks, files, _, _, resolved = batch
    path = tmp_path / "resolved.csv"
    _write(path, ADJUDICATION_COLUMNS, [{**resolved, field: value}])
    if field == "adjudication_rationale":
        with pytest.raises(ValueError, match=error):
            parse_adjudication_csv(path, load_blind_tasks(tasks))
    with pytest.raises(ValueError, match=error):
        build_blind_adjudication_bundle(tasks, files, tmp_path / "final", adjudication_csv=path)
    assert not (tmp_path / "final").exists()
