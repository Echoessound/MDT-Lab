"""Check a single private sheet and carry exact receipts into dual-rater review."""

from collections import Counter
import json
from pathlib import Path
import socket
import subprocess
import sys

import pytest

from mdt_demo.research import blind_csv
from mdt_demo.research.review_intake import ReturnCheckError, check_rater_return
from scripts import adjudicate_blind_review as cli
from test_blind_adjudication_binding import batch
from test_review_replay import _read_csv, _sha, _tree, _write_csv, originals


@pytest.fixture
def check(originals, tmp_path, monkeypatch, capsys):
    task, sheet = originals["tasks_path"], originals["rater_csvs"][0]

    def forbidden(*args, **kwargs):
        pytest.fail("single-sheet check tried to publish, compare raters or use a network")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(blind_csv, "compute_agreement_report", forbidden)
    monkeypatch.setattr(blind_csv, "publish_files", forbidden)

    def invoke(*extra, tasks=task, csv=sheet, code=0):
        monkeypatch.setattr(sys, "argv", [
            "check", "--check-rater", "--tasks", str(tasks), "--rater-csv", str(csv), *map(str, extra),
        ])
        before = _tree(tmp_path)
        capsys.readouterr()
        if code == 2:
            with pytest.raises(SystemExit) as exc:
                cli.main()
            assert exc.value.code == code
        else:
            assert cli.main() == code
        out, err = capsys.readouterr()
        assert _tree(tmp_path) == before
        for secret in (str(tmp_path), "private", "answers.csv", "reader_", "test-v1", "LUNG-SYN", "E002:",
                       "DEFER_DECISION", "READY_FOR_REVIEW", "oncology", "Traceback"):
            assert secret not in out + err
        if code == 2:
            assert err and not out
            return err
        assert not err
        return json.loads(out)

    return invoke


def test_check_does_not_need_or_open_a_second_sheet(originals, check):
    task, (sheet, other) = originals["tasks_path"], originals["rater_csvs"]
    other.unlink()
    rows = _read_csv(sheet)
    rows[0]["rationale"] = "private multi-line,\r\nprivate quoted text"
    rows[1]["expected_conflicts"] = json.dumps(["E003:progression_confirmed|E002:progression_confirmed"])
    rows[1]["evidence_ids"] = "E002:progression_confirmed;E003:progression_confirmed"
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, rows)
    plain = check()
    assert plain == {
        "format_version": "blind-rater-check-v1", "status": "complete",
        "scenario_count": 2, "complete_count": 2, "incomplete_rows": [],
        "tasks_sha256": _sha(task), "rater_sha256": _sha(sheet),
        "external_tasks_checked": False, "external_rater_checked": False,
    }
    assert check("--expected-tasks-sha256", _sha(task).upper(), "--expected-rater-sha256", _sha(sheet)) == {
        **plain, "external_tasks_checked": True, "external_rater_checked": True,
    }
    for arg in ("--expected-tasks-sha256", "--expected-rater-sha256"):
        for value in ("", "private-invalid", "0" * 64):
            assert "摘要" in check(arg, value, code=2)


def test_blank_and_partially_completed_rows_are_not_publishable(originals, check):
    sheet = originals["rater_csvs"][0]
    rows = _read_csv(sheet)
    blank = [{k: row[k] for k in ("scenario_id", "input_sha256")} for row in rows]
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, blank)
    result = check(code=3)
    assert result["status"] == "incomplete" and result["complete_count"] == 0
    assert result["incomplete_rows"] == [
        {"line": line, "missing": ["annotator_id", "expected_decision", "required_agents", "rationale"]}
        for line in (2, 3)
    ]
    rows[0]["rationale"] += "\r\nprivate new line"
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, [rows[0], blank[1]])
    result = check(code=3)
    assert result["complete_count"] == 1 and result["incomplete_rows"][0]["line"] == 4
    rows[1]["rationale"] = "  "
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, rows)
    assert check(code=3)["incomplete_rows"] == [{"line": 4, "missing": ["rationale"]}]
    rows[1].update(rationale="private", annotator_id="", evidence_ids="private_future:diagnosis")
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, rows)
    assert "第 4 行 evidence_ids" in check(code=2)


@pytest.mark.parametrize("column,bad", [
    ("scenario_id", "private-unknown"), ("input_sha256", ""), ("input_sha256", "0" * 64),
    ("annotator_id", "private-other"), ("protocol_version", "private-different"),
    ("expected_decision", "private-decision"), ("required_agents", "private-agent"),
    ("required_agents", "[]"), ("evidence_ids", "E999:private_future"),
    ("expected_conflicts", '["E002:progression_confirmed|E999:private_future"]'),
    ("expected_conflicts", '[["private"]]'), ("missing_fields", '["private"'),
    ("rationale", "private" * 300),
])
def test_return_error_names_only_line_and_known_column(originals, check, column, bad):
    sheet = originals["rater_csvs"][0]
    rows = _read_csv(sheet)
    rows[1][column] = bad
    _write_csv(sheet, blind_csv.BLANK_COLUMNS, rows)
    assert f"第 3 行 {column}" in check(code=2)


@pytest.mark.parametrize("fault", [
    "truncated", "duplicated", "extra", "order", "shifted", "header", "unknown_column", "encoding", "quote",
    "shadowed_task", "changed_material", "same_input", "absent", "link",
])
def test_malformed_originals_never_expose_private_data(originals, check, tmp_path, fault):
    task, sheet = originals["tasks_path"], originals["rater_csvs"][0]
    rows = _read_csv(sheet)
    header = list(blind_csv.BLANK_COLUMNS)
    if fault == "truncated":
        rows.pop()
    elif fault == "duplicated":
        rows[-1] = rows[0]
    elif fault == "extra":
        rows.append(rows[0])
    elif fault == "order":
        rows.reverse()
    elif fault == "header":
        header.reverse()
    elif fault == "unknown_column":
        header.append("private-column")
    _write_csv(sheet, header, rows)
    if fault == "shifted":
        sheet.write_bytes(sheet.read_bytes() + b"private,shifted\n")
    elif fault == "quote":
        sheet.write_bytes(sheet.read_bytes() + b'"private')
    elif fault == "encoding":
        sheet.write_bytes(b"\xffprivate")
    elif fault == "shadowed_task":
        task.write_bytes(task.read_bytes().replace(b'{"scenario_id"', b'{"scenario_id":"private","scenario_id"', 1))
    elif fault == "changed_material":
        task.write_bytes(task.read_bytes().replace(b'"event_id":', b'"private":"x","event_id":', 1))
    elif fault == "same_input":
        sheet = task
    elif fault == "absent":
        sheet.unlink()
    elif fault == "link":
        original = sheet.rename(tmp_path / "private-link-target")
        sheet.symlink_to(original)
    check(csv=sheet, code=2)


def test_wrong_cli_modes_are_rejected_before_any_read(originals, check, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "check_rater_return", lambda *a, **k: pytest.fail("read input"))
    for option in ("--rater-csv", "--adjudication-csv", "--verify-dir", "--output-dir",
                   "--expected-report-sha256", "--expected-adjudication-sha256"):
        check(option, tmp_path / "private", code=2)
    check("--expected-rater-sha256", "0" * 64, "--expected-rater-sha256", "0" * 64, code=2)


def test_ordered_receipts_protect_the_first_publication_and_replay(originals, tmp_path):
    task, raters = originals["tasks_path"], originals["rater_csvs"]
    receipts = [check_rater_return(task, csv) for csv in raters]
    expected = blind_csv.ReviewDigests(receipts[0]["tasks_sha256"], tuple(r["rater_sha256"] for r in receipts))
    target = tmp_path / "initial"
    old = _tree(target)
    assert blind_csv.verify_blind_adjudication_bundle(task, raters, target, expected=expected)["gold_emitted"]
    assert _tree(target) == old
    with pytest.raises(ValueError, match="顺序"):
        blind_csv.build_blind_adjudication_bundle(task, raters[::-1], target, expected=expected)
    with pytest.raises(ValueError, match="数量"):
        blind_csv.build_blind_adjudication_bundle(
            task, raters, target, expected=blind_csv.ReviewDigests(raters=expected.raters[:1]))
    assert _tree(target) == old
    # Alter a reason that the first rater's consensus row cannot reveal.
    rows = _read_csv(raters[1])
    rows[0]["rationale"] = "private revised reason"
    _write_csv(raters[1], blind_csv.BLANK_COLUMNS, rows)
    command = [sys.executable, "-B", "scripts/adjudicate_blind_review.py", "--tasks", task,
               "--expected-tasks-sha256", expected.tasks]
    for path, sha in zip(raters, expected.raters, strict=True):
        command.extend(["--rater-csv", path, "--expected-rater-sha256", sha])
    for mode in ("--output-dir", "--verify-dir"):
        result = subprocess.run([*command, mode, target], capture_output=True, text=True, timeout=20)
        assert result.returncode == 2 and not result.stdout
        assert all(token not in result.stderr for token in ("private", str(tmp_path), "Traceback"))
        assert _tree(target) == old
    command[-1] = _sha(raters[1])
    current = tmp_path / "current"
    subprocess.run([*command, "--output-dir", current], check=True, capture_output=True, timeout=20)
    assert (current / "adjudication.jsonl").read_bytes() == originals["consensus_bytes"]
    report_sha = _sha(current / "agreement_report.json")
    result = subprocess.run([*command, "--verify-dir", current, "--expected-report-sha256", report_sha],
                            check=True, capture_output=True, timeout=20)
    assert json.loads(result.stdout)["agreement_report_sha256"] == report_sha


@pytest.mark.parametrize("stage", ["check", "publish", "verify"])
def test_digests_and_parsing_share_the_same_open_file(originals, tmp_path, monkeypatch, stage):
    task, raters = originals["tasks_path"], originals["rater_csvs"]
    files = [task, *(raters[:1] if stage == "check" else raters)]
    expected = blind_csv.ReviewDigests(_sha(task), tuple(_sha(p) for p in files[1:]))
    opened = Counter()
    real_open = Path.open

    def replace_on_open(path, mode="r", *args, **kwargs):
        fp = real_open(path, mode, *args, **kwargs)
        if path in files and "r" in mode:
            opened[path] += 1
            changed = tmp_path / "replacement"
            changed.write_bytes(b"private unrelated bytes")
            changed.replace(path)
        return fp

    monkeypatch.setattr(Path, "open", replace_on_open)
    if stage == "check":
        result = check_rater_return(task, raters[0], expected=expected)
        assert result["rater_sha256"] == expected.raters[0] and result["tasks_sha256"] == expected.tasks
    else:
        function = (blind_csv.build_blind_adjudication_bundle if stage == "publish"
                    else blind_csv.verify_blind_adjudication_bundle)
        assert function(task, raters, tmp_path / "initial", expected=expected)["gold_emitted"]
    assert opened == Counter(files)


@pytest.mark.parametrize("fault", ["reason", "header", "order"])
def test_a_digest_of_an_unfinished_or_reformatted_sheet_is_not_a_completed_return(originals, tmp_path, fault):
    task, raters = originals["tasks_path"], originals["rater_csvs"]
    rows = _read_csv(raters[0])
    header = list(blind_csv.BLANK_COLUMNS)
    if fault == "reason":
        rows[0]["rationale"] = "  "
    elif fault == "header":
        header.reverse()
    else:
        rows.reverse()
    _write_csv(raters[0], header, rows)
    expected = blind_csv.ReviewDigests(_sha(task), tuple(map(_sha, raters)))
    output = tmp_path / "initial"
    previous = _tree(output)
    with pytest.raises(ValueError):
        blind_csv.build_blind_adjudication_bundle(task, raters, output, expected=expected)
    assert _tree(output) == previous
    assert blind_csv.build_blind_adjudication_bundle(task, raters, tmp_path / "legacy")["gold_emitted"]


def test_pinned_chair_and_rater_digests_follow_dispute_replay(batch, tmp_path, monkeypatch, capsys):
    tasks, raters, _, _, resolution = batch
    chair, final = tmp_path / "private-chair.csv", tmp_path / "final"
    _write_csv(chair, blind_csv.ADJUDICATION_COLUMNS, [resolution])
    args = ["review", "--tasks", str(tasks), "--expected-tasks-sha256", _sha(tasks)]
    for csv in raters:
        receipt = check_rater_return(tasks, csv)
        assert receipt["status"] == "complete"
        args.extend(["--rater-csv", str(csv), "--expected-rater-sha256", receipt["rater_sha256"]])
    monkeypatch.setattr(sys, "argv", [*args, "--verify-dir", str(tmp_path / "initial")])
    assert cli.main() == 3
    args.extend(["--adjudication-csv", str(chair), "--expected-adjudication-sha256", _sha(chair)])
    monkeypatch.setattr(sys, "argv", [*args, "--output-dir", str(final)])
    assert cli.main() == 0
    verified = [*args, "--verify-dir", str(final), "--expected-report-sha256", _sha(final / "agreement_report.json")]
    monkeypatch.setattr(sys, "argv", verified)
    assert cli.main() == 0
    capsys.readouterr()
    before = _tree(final)
    chair.write_bytes(chair.read_bytes() + b"\n")
    for argv in (verified, [*args, "--output-dir", str(final)]):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2 and _tree(final) == before
        out, err = capsys.readouterr()
        assert not out and err and "private" not in err and "LUNG-SYN" not in err


def test_corrupt_task_error_does_not_expose_exception_context(originals):
    task, sheet = originals["tasks_path"], originals["rater_csvs"][0]
    task.write_text('{"private-key":1,"private-key":2}')
    with pytest.raises(ReturnCheckError) as exc:
        check_rater_return(task, sheet)
    assert "private" not in str(exc.value) and exc.value.__suppress_context__


@pytest.mark.parametrize("fault", ["none", "pending", "duplicate", "missing", "wrong_citation"])
def test_pinned_publication_only_prints_a_private_receipt_or_fixed_error(
    originals, tmp_path, monkeypatch, capsys, fault,
):
    task, raters = originals["tasks_path"], originals["rater_csvs"]
    target = tmp_path / "private-output"
    rows = _read_csv(raters[1])
    if fault == "duplicate":
        for item in rows:
            item["annotator_id"] = _read_csv(raters[0])[0]["annotator_id"]
    if fault == "pending":
        rows[0]["expected_decision"] = "READY_FOR_REVIEW"
    if fault == "wrong_citation":
        rows[0]["evidence_ids"] = "private:future_fact"
    _write_csv(raters[1], blind_csv.BLANK_COLUMNS, rows)
    args = ["review", "--tasks", str(task), "--expected-tasks-sha256", _sha(task), "--output-dir", str(target)]
    for csv in raters:
        args.extend(["--rater-csv", str(csv), "--expected-rater-sha256", _sha(csv)])
    if fault == "missing":
        raters[1].unlink()
    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", args)
    if fault in ("none", "pending"):
        assert cli.main() == (3 if fault == "pending" else 0)
        out, err = capsys.readouterr()
        receipt = json.loads(out)
        assert not err and "output_dir" not in receipt
        assert receipt["agreement_report_sha256"] == _sha(target / "agreement_report.json")
        assert receipt["gold_emitted"] is (fault == "none")
    else:
        with pytest.raises(SystemExit) as exc:
            cli.main()
        out, err = capsys.readouterr()
        assert exc.value.code == 2 and not out and not target.exists()
        assert err.startswith("汇总失败")
    for secret in (str(tmp_path), "private", "answers.csv", "reader_", "test-v1", "LUNG-SYN", "E002:",
                   "DEFER_DECISION", "READY_FOR_REVIEW", "oncology", "Traceback"):
        assert secret not in out + err
