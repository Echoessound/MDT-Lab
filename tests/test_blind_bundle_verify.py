"""Only a byte-exact replay of the private CSV bundle can pass the read-only CLI."""

import json
import subprocess
import sys

import pytest

from mdt_demo.research import blind_csv
from test_review_replay import _read_csv, _sha, _tree, _write_csv, originals


def _verify(inputs, directory, expected, *extra):
    command = [sys.executable, "-B", "scripts/adjudicate_blind_review.py", "--tasks", inputs["tasks_path"]]
    for path in inputs["rater_csvs"]:
        command.extend(["--rater-csv", path])
    if inputs["adjudication_csv"]:
        command.extend(["--adjudication-csv", inputs["adjudication_csv"]])
    command.extend(["--verify-dir", directory, *extra])
    before = _tree(directory.parent)
    result = subprocess.run(command, text=True, capture_output=True, timeout=20)
    assert _tree(directory.parent) == before
    output = result.stdout + result.stderr
    assert result.returncode == expected, output
    assert output.strip()
    for token in (str(directory.parent), "reader_", "LUNG-SYN", "private", "answers.csv", "Traceback"):
        assert token not in output
    if expected in (0, 3):
        summary = json.loads(result.stdout)
        assert summary["agreement_report_sha256"] == _sha(directory / "agreement_report.json")
        assert summary["verified_files"] == (4 if expected == 0 else 3)
        assert summary["unresolved_dispute_count"] == (0 if expected == 0 else 1)


def test_verify_agreement_and_exclusive_output_modes(originals, tmp_path):
    bundle = tmp_path / "initial"
    _verify(originals, bundle, 0)
    _verify(originals, bundle, 2, "--output-dir", tmp_path / "must_not_exist")


@pytest.mark.parametrize("change", ["order", "line_endings", "linked_report"])
def test_verified_report_requires_original_bytes_and_input_order(originals, tmp_path, change):
    bundle = tmp_path / "initial"
    if change == "order":
        originals["rater_csvs"].reverse()
    elif change == "line_endings":
        tasks = originals["tasks_path"]
        tasks.write_bytes(tasks.read_bytes().replace(b"\n", b"\r\n"))
    else:
        report = bundle / "agreement_report.json"
        moved = report.rename(tmp_path / "private_report.json")
        report.symlink_to(moved)
    _verify(originals, bundle, 2)


@pytest.mark.parametrize("name", [
    "annotations.jsonl", "agreement_report.json", "adjudication_sheet_blank.csv", "adjudication.jsonl",
])
@pytest.mark.parametrize("defect", ["missing", "changed"])
def test_verify_checks_every_published_byte(originals, tmp_path, name, defect):
    bundle = tmp_path / "initial"
    artifact = bundle / name
    if defect == "missing":
        artifact.unlink()
    else:
        artifact.write_bytes(artifact.read_bytes() + b"\n")
    _verify(originals, bundle, 2)


def test_second_rater_reason_changes_even_when_same_consensus_replays(originals, tmp_path):
    pinned = _sha(tmp_path / "initial/agreement_report.json")
    _verify(originals, tmp_path / "initial", 0, "--expected-report-sha256", pinned)
    second = originals["rater_csvs"][1]
    rows = _read_csv(second)
    rows[0]["rationale"] = "private revised reason"
    _write_csv(second, blind_csv.BLANK_COLUMNS, rows)
    rebuilt = tmp_path / "rebuilt"
    blind_csv.build_blind_adjudication_bundle(originals["tasks_path"], originals["rater_csvs"], rebuilt)
    assert (rebuilt / "adjudication.jsonl").read_bytes() == originals["consensus_bytes"]
    _verify(originals, tmp_path / "initial", 2)
    _verify(originals, rebuilt, 0)
    _verify(originals, rebuilt, 2, "--expected-report-sha256", pinned)


def test_pending_bundle_requires_absent_consensus_and_completed_bundle_requires_chair(originals, tmp_path):
    tasks, raters = originals["tasks_path"], originals["rater_csvs"]
    rows = _read_csv(raters[1])
    rows[0]["expected_decision"] = "READY_FOR_REVIEW"
    _write_csv(raters[1], blind_csv.BLANK_COLUMNS, rows)
    pending = tmp_path / "pending"
    blind_csv.build_blind_adjudication_bundle(tasks, raters, pending)
    _verify(originals, pending, 3)
    (pending / "adjudication.jsonl").write_bytes(originals["consensus_bytes"])
    _verify(originals, pending, 2)

    sheet = _read_csv(pending / "adjudication_sheet_blank.csv")
    sheet[0].update(adjudicator_id="private_chair", protocol_version="test-v1",
                    expected_decision="DEFER_DECISION", required_agents="oncology",
                    adjudication_rationale="private adjudication")
    chair = tmp_path / "private_chair.csv"
    _write_csv(chair, blind_csv.ADJUDICATION_COLUMNS, sheet)
    final = tmp_path / "final"
    blind_csv.build_blind_adjudication_bundle(tasks, raters, final, adjudication_csv=chair)
    _verify(originals, final, 2)
    originals["adjudication_csv"] = chair
    _verify(originals, final, 0)
    chair.write_bytes(chair.read_bytes() + b"\n")
    _verify(originals, final, 2)


@pytest.mark.parametrize("defect", ["invalid_rater", "missing_tasks", "missing_bundle"])
def test_verify_errors_do_not_disclose_source_paths_or_private_records(originals, tmp_path, defect):
    bundle = tmp_path / "initial"
    if defect == "invalid_rater":
        first = originals["rater_csvs"][0]
        rows = _read_csv(first)
        rows[0]["scenario_id"] = "private_unknown_scenario"
        _write_csv(first, blind_csv.BLANK_COLUMNS, rows)
    elif defect == "missing_tasks":
        originals["tasks_path"].unlink()
    else:
        bundle = tmp_path / "private_missing_bundle"
    _verify(originals, bundle, 2)
