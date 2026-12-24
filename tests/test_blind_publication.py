"""A failed write must not pair a new agreement report with a stale consensus."""

import hashlib
import json
from pathlib import Path

import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from test_blind_csv_adjudication import _write_csv, two_cutoffs


def _files(directory):
    return {p.name: p.read_bytes() for p in directory.iterdir()}


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("fail_on", [
    "annotations.jsonl", "agreement_report.json", "adjudication_sheet_blank.csv", "adjudication.jsonl",
])
def test_interruption_rolls_back_the_whole_batch(two_cutoffs, tmp_path, monkeypatch, existing, fail_on):
    tasks, a, b = two_cutoffs
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    for path, rows in zip(files, (a, b), strict=True):
        _write_csv(path, BLANK_COLUMNS, rows)
    out = tmp_path / "out"
    out.mkdir()
    (out / "organizer.txt").write_text("untouched")
    if existing:
        assert build_blind_adjudication_bundle(tasks, files, out)["gold_emitted"]
    original = _files(out)
    a[0]["rationale"] = "修改记载，仍为同一决定。"
    _write_csv(files[0], BLANK_COLUMNS, a)
    replace = Path.replace

    def interrupt(source, destination):
        if destination == out / fail_on:
            assert not (out / "adjudication.jsonl").exists()
            raise OSError("simulated interruption")
        return replace(source, destination)

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(OSError, match="simulated interruption"):
        build_blind_adjudication_bundle(tasks, files, out)
    assert _files(out) == original


def test_report_binds_the_outputs_and_a_new_dispute_withdraws_consensus(two_cutoffs, tmp_path):
    tasks, a, b = two_cutoffs
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    out = tmp_path / "review"
    _write_csv(files[0], BLANK_COLUMNS, a)
    for disputed in (False, True):
        if disputed:
            b[0]["expected_decision"] = "DEFER_DECISION"
        _write_csv(files[1], BLANK_COLUMNS, b)
        result = build_blind_adjudication_bundle(tasks, files, out)
        assert result["gold_emitted"] is not disputed
        contents = _files(out)
        assert ("adjudication.jsonl" in contents) is not disputed
        report = json.loads(contents.pop("agreement_report.json"))
        assert report["artifact_sha256"] == {
            name: hashlib.sha256(data).hexdigest() for name, data in contents.items()
        }
