"""Offline reproducibility checks must work without a private outputs tree."""

import csv
import hashlib
import io
import json
from pathlib import Path
import socket

import pytest

from scripts import build_external_cohort_baseline as builder
from scripts import reproduce_dev_baselines as replay
from test_research_plan_milestones import tcia_bytes


@pytest.mark.parametrize(("cohort", "filename"), [
    ("acrin_unseen", "acrin_6668_set1.zip"),
    ("tcia_nsclc", "tcia_nsclc_clinical.csv"),
    ("tcga_luad", "tcga_luad_pan2018.tsv"),
])
def test_missing_source_reports_only_basename(tmp_path, cohort, filename, capsys):
    with pytest.raises(SystemExit) as exc:
        replay.main(["--cache-dir", str(tmp_path), "--cohort", cohort, "--json"])
    captured = capsys.readouterr()
    assert exc.value.code == 2 and not captured.out and filename in captured.err
    assert str(tmp_path) not in captured.err and "Traceback" not in captured.err


@pytest.fixture
def release(tmp_path, monkeypatch):
    raw = tcia_bytes(tuple(f"R01-{i:03d}" for i in range(1, 7)))
    catalog = json.loads(replay.CATALOG.read_bytes())
    ds = next(d for d in catalog["datasets"] if d["dataset_id"] == "nsclc-radiogenomics-v4")
    ds["files"][0].update(sha256=hashlib.sha256(raw).hexdigest(), byte_size=len(raw))
    ds["size_bytes"] = len(raw)
    path = tmp_path / "datasets.json"
    path.write_text(json.dumps(catalog))
    monkeypatch.setattr(replay, "CATALOG", path)
    (tmp_path / ds["files"][0]["filename"]).write_bytes(raw)
    cohort, exp = tmp_path / "cohort", tmp_path / "mock"
    builder.build_external_cohort_baseline(
        "tcia_nsclc", cohort_dir=cohort, exp_dir=exp, cache_dir=tmp_path, datasets_json=path,
    )
    files = {name: (exp / name).read_bytes() for name in ("paired_results.csv", "summary.json")}
    frozen = cohort / "frozen_cohort"
    pins = {name: replay._sha(raw) for name, raw in files.items()}
    pins.update({name: replay._sha((frozen / name).read_bytes())
                 for name in ("dataset_manifest.json", "scenario_manifest.jsonl")})
    pins_file = tmp_path / "pins.json"
    pins_file.write_text(json.dumps({"tcia_nsclc": pins}))
    monkeypatch.setattr(replay, "PINS", pins_file)
    return files, pins


def test_rebuild_without_archives_or_network(release, tmp_path, monkeypatch, capsys):
    files, pins = release
    original = Path.open

    def restricted(path, *args, **kwargs):
        assert not {"cohort", "mock", "outputs"} & set(path.parts)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", restricted)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: pytest.fail("unexpected socket"))
    args = ["--cache-dir", str(tmp_path), "--cohort", "tcia_nsclc", "--json"]
    assert replay.main(args) == 0
    first = capsys.readouterr().out
    target = tmp_path / "new"
    assert replay.main([*args, "--tables-dir", str(target)]) == 0
    assert first == capsys.readouterr().out and "R01-" not in first and "events" not in first
    row, = json.loads(first)["cohorts"]
    assert row["sha256"] == pins and row["method_rows"] == row["scenarios"] * 8
    assert row["split"] == "dev" and row["families"] == 2
    assert {p.name: p.read_bytes() for p in (target / "tcia_nsclc").iterdir()} == files
    with pytest.raises(SystemExit) as error:
        replay.main([*args, "--tables-dir", str(target)])
    assert error.value.code == 2
    assert {p.name: p.read_bytes() for p in (target / "tcia_nsclc").iterdir()} == files


@pytest.mark.parametrize("artifact", ["dataset_manifest.json", "scenario_manifest.jsonl",
                                       "paired_results.csv", "summary.json"])
def test_changed_fingerprints_stop_at_the_right_boundary(release, tmp_path, monkeypatch, artifact):
    _, pins = release
    pins[artifact] = "0" * 64
    if "manifest" in artifact:
        monkeypatch.setattr(replay, "_tasks_digest", lambda *args: pytest.fail("unstable membership"))
        monkeypatch.setattr(builder, "evaluate_library", lambda *args, **kwargs: pytest.fail("scored"))
    with pytest.raises(replay.ReproductionError, match=artifact):
        replay.reproduce("tcia_nsclc", tmp_path, pins)


def test_acrin_historical_subtraction_is_pinned_before_materials(tmp_path, monkeypatch):
    specs = [("seed", None, 3)]
    cases, manifest, rows = replay.prepare_cohort(specs, trigger_scope="all", dev_ratio=0.30, seed=2026)
    pins = {k: replay._sha(v) for k, v in replay.manifest_files(manifest, rows).items()}
    pins["subset_manifest.jsonl"] = pins["scenario_manifest.jsonl"]
    monkeypatch.setattr(replay, "_acrin_inputs", lambda *args: (specs, {cases[0].case_id: 1}))
    monkeypatch.setattr(replay, "_tasks_digest", lambda *args: pytest.fail("used changed ACRIN subset"))
    with pytest.raises(replay.ReproductionError, match="subset_manifest"):
        replay.reproduce("acrin_unseen", tmp_path, pins)


@pytest.mark.parametrize("defect", ["case", "family", "overlap", "row", "audit", "trigger", "hash", "partial"])
def test_only_exact_verified_dev_timelines_can_reach_scoring(monkeypatch, defect):
    cases, manifest, rows = replay.prepare_cohort([("seed", None, 3)], trigger_scope="all", dev_ratio=0.30, seed=2026)
    dev, selected = replay.select_split(cases, rows, "dev")
    split = manifest["split"]
    if defect == "case":
        dev, selected = replay.select_split(cases, rows, "test")
        for row in selected:
            row["split"] = "dev"
    elif defect == "family":
        split["family_to_split"][selected[0]["case_family_id"]] = "test"
    elif defect == "overlap":
        split["test_families"].append(selected[0]["case_family_id"])
    elif defect == "row":
        selected[0]["split"] = "test"
    elif defect == "audit":
        selected[0]["temporal_audit_passed"] = False
    elif defect == "trigger":
        selected[0]["trigger_event_id"] = "E999"
    elif defect == "hash":
        selected[-1]["frozen_input_sha256"] = "0" * 64
    else:
        selected.pop()
    monkeypatch.setattr(builder, "evaluate_library", lambda *a, **kw: pytest.fail("unverified cutoff was scored"))
    with pytest.raises(ValueError, match="开发集"):
        builder.evaluate_dev_baseline("synthetic", dev, selected, split, {})


def test_consistent_file_hashes_alone_do_not_prove_call_totals(release, tmp_path, monkeypatch):
    files, pins = release
    rows = list(csv.DictReader(io.StringIO(files["paired_results.csv"].decode())))
    rows[0]["agent_calls"] = str(int(rows[0]["agent_calls"]) + 1)
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=rows[0].keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    files["paired_results.csv"] = buf.getvalue().encode()
    pins["paired_results.csv"] = replay._sha(files["paired_results.csv"])
    monkeypatch.setattr(replay, "evaluate_dev_baseline", lambda *a, **k: (json.loads(files["summary.json"]), files))
    with pytest.raises(replay.ReproductionError, match="调用合计"):
        replay.reproduce("tcia_nsclc", tmp_path, pins)


def test_no_partial_tables_or_raw_records_on_failure(tmp_path, monkeypatch, capsys):
    def fail_late(name, *args):
        if name == replay.COHORTS[1]:
            raise ValueError("private_record")
        return {"cohort": name}, {"paired_results.csv": b"data", "summary.json": b"{}"}

    monkeypatch.setattr(replay, "reproduce", fail_late)
    with pytest.raises(SystemExit) as exc:
        replay.main(["--tables-dir", str(tmp_path / "out"), "--json"])
    out = capsys.readouterr()
    assert exc.value.code == 2 and not out.out and "private_record" not in out.err and not list(tmp_path.iterdir())


def test_interrupted_write_does_not_publish_a_partial_batch(tmp_path, monkeypatch):
    write = Path.write_bytes

    def interrupted(path, raw):
        if path.name == "summary.json":
            raise OSError("interruption")
        return write(path, raw)

    monkeypatch.setattr(Path, "write_bytes", interrupted)
    with pytest.raises(OSError):
        replay._write_tables(tmp_path / "new", {"example": {"paired_results.csv": b"data", "summary.json": b"{}"}})
    assert not list(tmp_path.iterdir())
