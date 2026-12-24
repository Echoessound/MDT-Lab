"""Synthetic blind-review originals must reproduce the exact consensus in isolation."""

import csv
import hashlib
import json

import pytest

from mdt_demo.research import blind_csv
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.review_replay import load_published_review, verify_review_inputs
from mdt_demo.research.seeds import seed_cases


def _write_csv(path, fields, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, p.read_bytes()) if p.is_file() else None
            for p in root.rglob("*")}


@pytest.fixture
def originals(tmp_path):
    case = seed_cases()[2]
    materials = [review_material(case, event) for event in ("E002", "E003")]
    tasks = tmp_path / "private_tasks.jsonl"
    tasks.write_text("".join(json.dumps(task) + "\n" for task in materials), encoding="utf-8")
    raters = []
    for name in ("reader_alpha", "reader_beta"):
        # Raters can return identically named files in different directories.
        csv_file = tmp_path / name / "answers.csv"
        csv_file.parent.mkdir()
        _write_csv(csv_file, blind_csv.BLANK_COLUMNS, [
            {"scenario_id": task["scenario_id"], "input_sha256": task["input_sha256"],
             "annotator_id": name, "protocol_version": "test-v1", "required_agents": "oncology",
             "expected_decision": decision, "rationale": "private synthetic review"}
            for task, decision in zip(materials, ("DEFER_DECISION", "READY_FOR_REVIEW"), strict=True)
        ])
        raters.append(csv_file)
    output = tmp_path / "initial"
    blind_csv.build_blind_adjudication_bundle(tasks, raters, output)
    return {"tasks_path": tasks, "rater_csvs": raters, "adjudication_csv": None,
            "consensus_bytes": (output / "adjudication.jsonl").read_bytes()}


def test_agreement_replay_uses_private_snapshots_and_only_returns_digests_and_counts(originals, tmp_path, monkeypatch):
    before = _tree(tmp_path)
    tasks, raters = originals["tasks_path"], originals["rater_csvs"]
    expected = {
        "tasks_sha256": _sha(tasks), "rater_sha256": sorted(map(_sha, raters)),
        "adjudication_csv_sha256": None, "consensus_sha256": _sha(tmp_path / "initial/adjudication.jsonl"),
        "scenario_count": 2, "disputed_count": 0, "cohens_kappa": 1.0, "raw_agreement": 1.0,
        "specialist_mean_jaccard": 1.0,
    }
    replay_dirs = []
    build = blind_csv.build_blind_adjudication_bundle

    def inspect_replay(copied_tasks, copied_raters, output_dir, *, adjudication_csv):
        replay_dirs.append(output_dir.parent)
        assert not output_dir.is_relative_to(tmp_path)
        assert all(path.parent == output_dir.parent for path in [copied_tasks, *copied_raters])
        assert copied_tasks.read_bytes() == tasks.read_bytes()
        assert sorted(map(_sha, copied_raters)) == expected["rater_sha256"]
        return build(copied_tasks, copied_raters, output_dir, adjudication_csv=adjudication_csv)

    monkeypatch.setattr(blind_csv, "build_blind_adjudication_bundle", inspect_replay)
    assert verify_review_inputs(**originals) == expected
    assert verify_review_inputs(**{**originals, "rater_csvs": raters[::-1]}) == expected
    assert len(replay_dirs) == 2 and all(not path.exists() for path in replay_dirs)
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("change", ["newline", "empty", "changed_rationale", "wrong_task_hash", "missing_csv"])
def test_replay_rejects_mismatched_bytes_or_originals_without_modifying_files(originals, tmp_path, change):
    first = originals["rater_csvs"][0]
    if change == "newline":
        originals["consensus_bytes"] = originals["consensus_bytes"].replace(b"\n", b"\r\n")
    elif change == "empty":
        originals["consensus_bytes"] = b""
    elif change == "missing_csv":
        originals["rater_csvs"][0] = tmp_path / "private_missing.csv"
    else:
        rows = _read_csv(first)
        if change == "wrong_task_hash":
            rows[0]["input_sha256"] = "0" * 64
        else:
            rows[0]["rationale"] = "changed rationale"
        _write_csv(first, blind_csv.BLANK_COLUMNS, rows)
    before = _tree(tmp_path)
    with pytest.raises(ValueError) as exc:
        verify_review_inputs(**originals)
    assert all(token not in str(exc.value) for token in (str(tmp_path), "reader_alpha", "LUNG-SYN", "private"))
    assert _tree(tmp_path) == before


def test_unresolved_review_rejects_old_consensus_then_replays_the_filled_dispute_sheet(originals, tmp_path):
    tasks, raters = originals["tasks_path"], originals["rater_csvs"]
    rows = _read_csv(raters[1])
    rows[0]["expected_decision"] = "READY_FOR_REVIEW"
    _write_csv(raters[1], blind_csv.BLANK_COLUMNS, rows)
    before = _tree(tmp_path)
    with pytest.raises(ValueError, match="争议"):
        verify_review_inputs(**originals)
    assert _tree(tmp_path) == before

    current = tmp_path / "disputed"
    assert not blind_csv.build_blind_adjudication_bundle(tasks, raters, current)["gold_emitted"]
    sheet = _read_csv(current / "adjudication_sheet_blank.csv")
    assert len(sheet) == 1 and sheet[0]["submissions_sha256"]
    sheet[0].update(adjudicator_id="private_chair", protocol_version="test-v1",
                    expected_decision="DEFER_DECISION", required_agents="oncology",
                    adjudication_rationale="private adjudication")
    chair = tmp_path / "resolved.csv"
    _write_csv(chair, blind_csv.ADJUDICATION_COLUMNS, sheet)
    final = tmp_path / "final"
    blind_csv.build_blind_adjudication_bundle(tasks, raters, final, adjudication_csv=chair)
    originals.update(adjudication_csv=chair, consensus_bytes=(final / "adjudication.jsonl").read_bytes())
    before = _tree(tmp_path)
    summary = verify_review_inputs(**originals)
    assert summary["adjudication_csv_sha256"] == _sha(chair)
    assert summary["consensus_sha256"] == _sha(final / "adjudication.jsonl")
    assert (summary["scenario_count"], summary["disputed_count"]) == (2, 1)
    assert (summary["raw_agreement"], summary["cohens_kappa"], summary["specialist_mean_jaccard"]) == (0.5, 0, 1)
    report_sha = _sha(final / "agreement_report.json")
    consensus, verified = load_published_review(
        tasks_path=tasks, rater_csvs=raters, adjudication_csv=chair, consensus_path=final / "adjudication.jsonl",
        expected_report_sha256=report_sha,
    )
    assert consensus == originals["consensus_bytes"]
    assert verified == {**summary, "agreement_report_sha256": report_sha}
    assert all(token not in json.dumps(summary) for token in (str(tmp_path), "reader_", "LUNG-SYN", "private"))
    assert _tree(tmp_path) == before

    # An old adjudication must not survive changes to the independent submissions.
    rows[0]["rationale"] = "updated submission"
    _write_csv(raters[1], blind_csv.BLANK_COLUMNS, rows)
    with pytest.raises(ValueError, match="原件"):
        verify_review_inputs(**originals)
