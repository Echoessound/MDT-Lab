"""Only synthetic cases and an isolated workbench. Never submit answers to published tasks."""

import hashlib
import json
import sys

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.experiments import load_annotations_file
from mdt_demo.research.seeds import seed_cases
from scripts import replay_calibration_panel as replay


PANEL = "/api/v2/review-panel"
RATERS = ("A" * 80, "B" * 80)


def _jsonl(rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode()


def _records(path):
    return [json.loads(line) for line in path.read_bytes().split(b"\n") if line]


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def exports(tmp_path, monkeypatch):
    tasks = {}
    annotations = tmp_path / "annotations.jsonl"
    decisions = tmp_path / "adjudication.jsonl"
    with TestClient(create_app(tmp_path / "app", event_delay=0)) as client:
        for i, case in enumerate(seed_cases()[:2]):
            material = review_material(case, "E003")
            sid = material["scenario_id"]
            tasks[sid] = material
            evidence = "E003:" + next(iter(material["events"][-1]["facts"]))
            common = {
                "case_id": case.case_id, "case_version": case.version, "trigger_event_id": "E003",
                "required_agents": ["oncology"], "expected_decision": "DEFER_DECISION",
                "input_sha256": material["input_sha256"], "evidence_ids": [evidence],
            }
            for pos, rater in enumerate(RATERS):
                own = {**common, "annotator_id": rater, "rationale": "private-note\u2028第二行"}
                if i:
                    own["expected_conflicts"] = []
                    if pos:
                        own["evidence_ids"] = []
                response = client.put(f"{PANEL}/submissions/{sid}", json=own)
                assert response.status_code == 200, response.text
        dispute, = client.get(f"{PANEL}/agreement").json()["data"]["disputed_scenarios"]
        assert dispute["disagreement_types"] == ["evidence_ids"]
        response = client.put(f"{PANEL}/adjudications/{sid}", json={
            **common, "adjudicator_id": "chair", "adjudication_rationale": "private-review",
            "submissions_sha256": dispute["submissions_sha256"],
        })
        assert response.status_code == 200, response.text
        for path in (annotations, decisions):
            response = client.get(f"{PANEL}/export/{path.name}")
            assert response.status_code == 200
            path.write_bytes(response.content)
    monkeypatch.setattr(replay.calibration, "_verified_tasks", lambda: (tasks, _jsonl(tasks.values())))
    return annotations, decisions


def _run(monkeypatch, capsys, files, output=None, *, code=0):
    args = ["replay", "--annotations", str(files[0]), "--adjudications", str(files[1])]
    if output is not None:
        args.extend(["--consensus-out", str(output)])
    monkeypatch.setattr(sys, "argv", args)
    assert replay.main() == code
    out, err = capsys.readouterr()
    assert all(secret not in out + err for secret in (*RATERS, "private-", "LUNG-SYN", "chair"))
    if code == 2:
        assert not out and "复核失败" in err
        return
    assert not err
    return json.loads(out)


def test_real_api_exports_merge_unanimous_and_chair_rows_without_rewriting_inputs(exports, tmp_path, monkeypatch, capsys):
    annotations, decisions = exports
    before = [_sha(path) for path in exports]
    dry = _run(monkeypatch, capsys, exports)
    assert dry["status"] == "replayed" and dry["paired"] == 2 and dry["submissions"] == 4
    assert dry["unanimous"] == dry["disputed"] == dry["adjudicated"] == dry["conflict_assessments"] == 1
    assert dry["unresolved"] == dry["missing_submissions"] == 0 and dry["resolved_references"] == 2
    assert dry["raw_agreement"] == 1 and dry["cohens_kappa"] is None
    assert dry["per_role"]["oncology"]["pair_count"] == 2 and dry["specialist_mean_jaccard"] == 1
    assert [dry["annotations_sha256"], dry["adjudications_sha256"]] == before
    assert not (tmp_path / "private").exists()
    output = tmp_path / "private" / "consensus.jsonl"
    assert _run(monkeypatch, capsys, exports, output) == dry
    assert dry["consensus_sha256"] == _sha(output) and output.stat().st_mode & 0o077 == 0
    assert [_sha(path) for path in exports] == before
    unanimous, resolved = _records(output)
    assert unanimous["reference_source"] == "unanimous_multi_rater"
    assert unanimous["resolved_from_annotators"] == list(RATERS)
    assert resolved["reference_source"] == "adjudicated_consensus"
    assert resolved["submissions_sha256"] == _records(decisions)[0]["submissions_sha256"]
    refs = load_annotations_file(output)
    assert refs[unanimous["scenario_id"]]["expected_conflicts"] is None
    assert refs[unanimous["scenario_id"]]["annotator_id"] == ",".join(RATERS)
    assert refs[unanimous["scenario_id"]]["rationale"] == "private-note\u2028第二行"
    assert refs[resolved["scenario_id"]]["expected_conflicts"] == []
    annotations.write_bytes(_jsonl(reversed(_records(annotations))).replace(b"\n", b"\r\n"))
    again = _run(monkeypatch, capsys, exports)
    assert again["annotations_sha256"] != before[0] and again["consensus_sha256"] == _sha(output)
    _run(monkeypatch, capsys, exports, output, code=2)
    assert _sha(output) == dry["consensus_sha256"]
    output.write_bytes(_jsonl([{**unanimous, "resolved_from_annotators": ["wrong", "names"]}]))
    with pytest.raises(ValueError):
        load_annotations_file(output)


def test_all_unanimous_requires_no_verdict_rows(exports, monkeypatch, capsys):
    annotations, decisions = exports
    rows = _records(annotations)
    rows[-1]["evidence_ids"] = rows[-2]["evidence_ids"]
    annotations.write_bytes(_jsonl(rows))
    decisions.write_bytes(b"")
    result = _run(monkeypatch, capsys, exports)
    assert result["unanimous"] == result["resolved_references"] == 2
    assert result["adjudicated"] == result["disputed"] == 0


@pytest.mark.parametrize("n,missing,pending", [(0, 4, 0), (3, 1, 0), (4, 0, 1)])
def test_incomplete_panel_does_not_publish_partial_consensus(exports, monkeypatch, capsys, tmp_path, n, missing, pending):
    annotations, decisions = exports
    annotations.write_bytes(_jsonl(_records(annotations)[:n]))
    decisions.write_bytes(b"")
    target = tmp_path / "new" / "consensus.jsonl"
    result = _run(monkeypatch, capsys, exports, target, code=3)
    assert result["status"] == ("awaiting_reviews" if missing else "awaiting_adjudication")
    assert result["missing_submissions"] == missing and result["unresolved"] == pending
    assert result["consensus_sha256"] is None and not target.parent.exists()


@pytest.mark.parametrize("index,change", [
    (0, {"scenario_id": "unassigned"}), (0, {"input_sha256": "0" * 64}),
    (0, {"protocol_version": "other"}), (0, {"annotator_id": "third"}),
    (0, {"rationale": "private-revision"}), (0, {"evidence_ids": ["E099:future"]}),
    (0, {"expected_conflicts": ["E099:future"]}), (0, {"expected_conflicts": [" "]}),
    (0, {"panel_format_version": None}), (0, {"created_at": "2001-01-01"}),
    (1, {"source_disagreement_types": ["decision"]}), (1, {"resolved_from_annotators": ["other"]}),
    (1, {"submissions_sha256": None}), (1, {"adjudicator_id": RATERS[0]}),
    (1, {"adjudication_rationale": ""}), (1, {"expected_conflicts": None}),
])
def test_invalid_original_is_rejected_without_echoing_content(exports, tmp_path, monkeypatch, capsys, index, change):
    path = exports[index]
    rows = _records(path)
    for key, value in change.items():
        if value is None:
            rows[-1].pop(key)
        else:
            rows[-1][key] = value
    path.write_bytes(_jsonl(rows))
    output = tmp_path / "consensus.jsonl"
    _run(monkeypatch, capsys, exports, output, code=2)
    assert not output.exists()


@pytest.mark.parametrize("fault", ["same", "duplicate_key", "duplicate_submission", "duplicate_verdict"])
def test_rejects_ambiguous_sources(exports, monkeypatch, capsys, fault):
    a, b = exports
    if fault == "same":
        b = a
    elif fault == "duplicate_key":
        a.write_bytes(a.read_bytes().replace(b"{", b'{"annotator_id": "private-name",', 1))
    else:
        path = a if fault == "duplicate_submission" else b
        path.write_bytes(path.read_bytes() * 2)
    _run(monkeypatch, capsys, (a, b), code=2)


@pytest.mark.parametrize("location", ["frozen", "packets", "release", "wrong_suffix", "original", "symlink"])
def test_publication_never_overwrites_or_exposes_private_consensus(exports, tmp_path, monkeypatch, capsys, location):
    parent = tmp_path / location
    parent.mkdir()
    target = parent / "subfolder" / "out.jsonl"
    before = [_sha(p) for p in exports]
    if location == "frozen":
        for name in ("dataset_manifest.json", "SHA256SUMS"):
            (parent / name).touch()
    elif location in ("packets", "release"):
        monkeypatch.setattr(replay.calibration, "DESTINATION" if location == "packets" else "RELEASE", parent)
    elif location == "wrong_suffix":
        target = parent / "consensus.json"
    elif location == "original":
        target = exports[1]
    else:
        target = parent / "alias.jsonl"
        target.symlink_to(exports[0])
    _run(monkeypatch, capsys, exports, target, code=2)
    assert not (parent / "subfolder").exists() and [_sha(p) for p in exports] == before
    if location == "symlink":
        assert target.is_symlink()


def _check_report(monkeypatch, capsysbinary, files, *options, code=0):
    monkeypatch.setattr(sys, "argv", ["replay", "--annotations", str(files[0]),
                                     "--adjudications", str(files[1]), *map(str, options)])
    assert replay.main() == code
    out, err = capsysbinary.readouterr()
    if code == 2:
        assert not out and "复核失败" in err.decode()
        assert all(secret not in err for secret in (b"private-", b"LUNG-SYN", b"chair", str(files[0].parent).encode()))
    else:
        assert not err and out.endswith(b"\n")
    return out


def test_report_anchor_detects_changed_original_even_if_consensus_is_identical(exports, tmp_path, monkeypatch, capsysbinary):
    def run(*options, code=0):
        return _check_report(monkeypatch, capsysbinary, exports, *options, code=code)

    report = run()
    anchor = hashlib.sha256(report).hexdigest().upper()
    output = tmp_path / "consensus.jsonl"
    assert run("--expected-report-sha256", anchor, "--consensus-out", output) == report
    files = (*exports, output)
    before = [(p.stat().st_mtime_ns, _sha(p)) for p in files]
    assert run("--verify-consensus", output, "--expected-report-sha256", anchor) == report
    assert [(p.stat().st_mtime_ns, _sha(p)) for p in files] == before
    rows = _records(exports[0])
    rows[1]["rationale"] = "private-revision"
    exports[0].write_bytes(_jsonl(rows))
    revised = run("--verify-consensus", output)
    assert revised != report and json.loads(revised)["consensus_sha256"] == _sha(output)
    run("--verify-consensus", output, "--expected-report-sha256", anchor, code=2)
    for stale in (anchor, "", "private-invalid", hashlib.sha256(revised.rstrip()).hexdigest()):
        run("--consensus-out", tmp_path / "new" / "result.jsonl", "--expected-report-sha256", stale, code=2)
    assert not (tmp_path / "new").exists() and _sha(output) == before[-1][1]


@pytest.mark.parametrize("fault", ["missing", "newline", "symlink", "directory", "pending", "dangling"])
def test_verify_rejects_stale_or_nonregular_consensus(exports, tmp_path, monkeypatch, capsysbinary, fault):
    def run(*options, code=0):
        return _check_report(monkeypatch, capsysbinary, exports, *options, code=code)

    saved = tmp_path / "saved.jsonl"
    target = tmp_path / "compare.jsonl"
    run("--consensus-out", saved)
    before = (saved.stat().st_mtime_ns, _sha(saved))
    if fault in ("pending", "dangling"):
        exports[1].write_bytes(b"")
        assert run("--verify-consensus", target, code=3) == run(code=3)
        if fault == "pending":
            target = saved
        else:
            target.symlink_to(tmp_path / "missing")
    elif fault == "symlink":
        target.symlink_to(saved)
    elif fault == "directory":
        target.mkdir()
    elif fault == "newline":
        target.write_bytes(saved.read_bytes().replace(b"\n", b"\r\n"))
    run("--verify-consensus", target, code=2)
    assert (saved.stat().st_mtime_ns, _sha(saved)) == before
    if fault == "missing":
        assert not target.exists()
    if fault in ("dangling", "symlink"):
        assert target.is_symlink()


def test_cli_rejects_writing_while_verifying(exports, tmp_path, monkeypatch, capsys):
    target = tmp_path / "result.jsonl"
    monkeypatch.setattr(sys, "argv", ["replay", "--annotations", str(exports[0]),
                                     "--adjudications", str(exports[1]), "--verify-consensus", str(target),
                                     "--consensus-out", str(target)])
    with pytest.raises(SystemExit) as error:
        replay.main()
    assert error.value.code == 2 and not target.exists()
    assert "--verify-consensus" in capsys.readouterr().err
