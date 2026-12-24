"""Synthetic input revisions must not mix parsed answers and file fingerprints."""

from collections import Counter
import hashlib
import json
from pathlib import Path

import pytest

from mdt_demo.research import blind_csv
from test_blind_adjudication_binding import _write, batch


@pytest.mark.parametrize("stage", ["unanimous", "disputed", "blank_sheet", "resolved"])
def test_bundle_parses_and_hashes_one_open_per_original(tmp_path, batch, monkeypatch, stage):
    tasks, raters, a, _, decision = batch
    # Exercise UTF-8 BOM, CRLF, and a quoted multiline answer. Only edit an undisputed row.
    a[0]["rationale"] = "第一行\r\n第二行"
    _write(raters[0], blind_csv.BLANK_COLUMNS, a)
    raters[0].write_bytes(b"\xef\xbb\xbf" + raters[0].read_bytes())
    tasks.write_bytes(tasks.read_bytes().replace(b"\n", b"\r\n"))
    chair = None
    if stage == "unanimous":
        _write(raters[1], blind_csv.BLANK_COLUMNS, [{**row, "annotator_id": "B"} for row in a])
    elif stage == "blank_sheet":
        chair = tmp_path / "initial/adjudication_sheet_blank.csv"
    elif stage == "resolved":
        chair = tmp_path / "chair.csv"
        _write(chair, blind_csv.ADJUDICATION_COLUMNS, [decision])

    inputs = [tasks, *raters] + ([chair] if chair else [])
    expected = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in inputs}
    opens = Counter()
    original_open = Path.open

    def replace_while_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        if path in expected and "r" in mode:
            opens[path] += 1
            # The descriptor still points at the original. A later open would see different bytes.
            replacement = tmp_path / "replacement"
            replacement.write_bytes(b"invalid replacement")
            replacement.replace(path)
        return handle

    monkeypatch.setattr(Path, "open", replace_while_open)
    out = tmp_path / "result"
    summary = blind_csv.build_blind_adjudication_bundle(tasks, raters, out, adjudication_csv=chair)
    assert opens == Counter(inputs)
    report = json.loads((out / "agreement_report.json").read_bytes())
    assert report["tasks_sha256"] == expected[tasks]
    assert report["adjudication_csv_sha256"] == expected.get(chair)
    assert [(r["filename"], r["sha256"]) for r in report["rater_files"]] == [
        (path.name, expected[path]) for path in raters
    ]
    annotations = [json.loads(line) for line in (out / "annotations.jsonl").read_bytes().splitlines()]
    assert annotations[0]["rationale"] == a[0]["rationale"]
    assert summary["gold_emitted"] == (stage in {"unanimous", "resolved"})
    assert (out / "adjudication.jsonl").exists() == summary["gold_emitted"]
    if stage == "resolved":
        resolved = json.loads((out / "adjudication.jsonl").read_bytes().splitlines()[-1])
        assert resolved["adjudication_rationale"] == decision["adjudication_rationale"]


@pytest.mark.parametrize("key", ["scenario_id", "event_id", "imaging_complete"])
def test_shadowed_task_key_rejected_even_when_last_value_matches_fingerprint(batch, tmp_path, key):
    tasks, raters, *_ = batch
    raw = tasks.read_text()
    field = f'"{key}":'
    assert field in raw
    tasks.write_text(raw.replace(field, f"{field} null, {field}", 1))
    with pytest.raises(ValueError, match=r"tasks.jsonl.*第 1 行.*重复键"):
        blind_csv.build_blind_adjudication_bundle(tasks, raters, tmp_path / "result")
    assert not (tmp_path / "result").exists()


@pytest.mark.parametrize("bad_id", [None, True, 1, [], {}, "case:v0:E001"])
def test_invalid_scenario_id_has_line_and_original_filename(tmp_path, bad_id):
    path = tmp_path / "assignment.jsonl"
    path.write_text("\n" + json.dumps({"scenario_id": bad_id, "events": [], "input_sha256": "0" * 64}))
    with pytest.raises(ValueError, match=r"assignment.jsonl.*第 2 行.*场景编号"):
        blind_csv.load_blind_tasks(path)


@pytest.mark.parametrize("events", [None, [], [None], [{"event_id": "E001", "facts": []}],
                                     [{"event_id": "other", "facts": {}}]])
def test_malformed_event_list_is_rejected_even_with_a_matching_digest(tmp_path, events):
    path = tmp_path / "assignment.jsonl"
    item = {"scenario_id": "case:v1:E001", "events": events}
    raw = json.dumps(item, sort_keys=True, separators=(",", ":")).encode()
    path.write_text(json.dumps({**item, "input_sha256": hashlib.sha256(raw).hexdigest()}))
    with pytest.raises(ValueError, match=r"assignment.jsonl.*第 1 行.*事件"):
        blind_csv.load_blind_tasks(path)


def test_original_csv_name_survives_validation_and_aliases_cannot_be_reused(tmp_path, batch):
    tasks, raters, *_ = batch
    alias = tmp_path / "alias.csv"
    alias.symlink_to(raters[0])
    with pytest.raises(ValueError, match="重复"):
        blind_csv.build_blind_adjudication_bundle(tasks, [raters[0], alias], tmp_path / "result")
    raters[1].write_bytes(b"\xff")
    with pytest.raises(ValueError, match=r"B.csv.*UTF-8"):
        blind_csv.build_blind_adjudication_bundle(tasks, raters, tmp_path / "result")
    assert not (tmp_path / "result").exists()
