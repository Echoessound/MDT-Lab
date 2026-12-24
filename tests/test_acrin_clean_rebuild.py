"""Clean-room CLI replay using the public 12-case example, with no study archives."""

import hashlib
import json
from pathlib import Path
import socket
import sys

import pytest

from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort
from mdt_demo.research.cohort_split import scenario_manifest_lines
from scripts import audit_acrin_sources as audit
from scripts import plan_acrin_dev_coverage as coverage
from scripts import reproduce_dev_baselines as replay


SAMPLE = Path(__file__).resolve().parents[1] / "data/acrin_6668/local_sample.json"


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _forbidden(*args, **kwargs):
    pytest.fail("clean reconstruction accessed an archive or network")


@pytest.fixture
def clean(tmp_path, monkeypatch):
    cache = tmp_path / "raw"
    cache.mkdir()
    sample = cache / "sample.json"
    sample.write_bytes(SAMPLE.read_bytes())
    cases, manifest, rows = prepare_cohort(
        [("research_json", sample, 12)], trigger_scope="all", dev_ratio=.30, seed=2026,
    )
    # Recreate the parent split first, then exclude a preflight family. The
    # subset digest covers both splits, but only three dev cases may be audited.
    eligible = {c.case_id: 1 for c in cases if c.case_id != "ACRIN-6668-011"}
    subset = [row for row in rows if row["case_id"] in eligible]
    pins = {name: _sha(raw) for name, raw in manifest_files(manifest, rows).items()}
    pins["subset_manifest.jsonl"] = _sha("".join(scenario_manifest_lines(subset)).encode())
    pin_file = tmp_path / "docs/dev_baseline_sha256.json"
    pin_file.parent.mkdir()
    pin_file.write_text(json.dumps({"acrin_unseen": pins}))
    dev_ids = {"ACRIN-6668-002", "ACRIN-6668-005", "ACRIN-6668-006"}
    dev = {c.case_id: c for c in cases if c.case_id in dev_ids}
    assert {r["case_id"] for r in subset if r["split"] == "dev"} == dev_ids
    # Explicit non-lexical order. The historical first task predates registration.
    tasks = [review_material(dev[cid], dev[cid].timeline[0].event_id)
             for cid in ("ACRIN-6668-006", "ACRIN-6668-002")]
    task_bytes = "".join(json.dumps(t, ensure_ascii=False, sort_keys=True) + "\n" for t in tasks).encode()
    monkeypatch.setattr(audit.packets, "ROOT", tmp_path)
    monkeypatch.setattr(audit.packets, "SCOPE_SHA256", pins["subset_manifest.jsonl"])
    monkeypatch.setattr(audit.packets, "TASK_SHA256", _sha(task_bytes))
    monkeypatch.setattr(audit, "_CALIBRATION_ORDER", tuple(t["input_sha256"] for t in tasks))
    workdirs = []

    def inputs(directory, work):
        assert directory == cache and work.is_dir()
        workdirs.append(work)
        window = work / "window.json"
        window.write_bytes((directory / "sample.json").read_bytes())
        return [("research_json", window, 12)], eligible

    def inspect(selected, directory):
        assert directory == cache and selected == list(dev.values())
        return {"events": 35, "radiotherapy_pairs": {"reversed": 0}, "zip_sha256": {"example": _sha(sample.read_bytes())}}

    original_open = Path.open

    def no_archives(path, *args, **kwargs):
        if "outputs" in path.parts:
            _forbidden()
        return original_open(path, *args, **kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(Path, "open", no_archives)
    monkeypatch.setattr(socket, "getaddrinfo", _forbidden)
    monkeypatch.setattr(socket.socket, "connect", _forbidden)
    monkeypatch.setattr(audit, "_archived_inputs", _forbidden)
    monkeypatch.setattr(audit, "audit_source_events", inspect)
    monkeypatch.setattr(replay, "_acrin_inputs", inputs)
    yield cache, pin_file, pins
    assert workdirs and all(not directory.exists() for directory in workdirs)
    assert {p for p in tmp_path.rglob("*") if p.is_file()} == {sample, pin_file}


def _run(module, cache, monkeypatch, capsys, *options, expected=0):
    monkeypatch.setattr(sys, "argv", [module.__name__, "--from-raw", str(cache), *options])
    assert module.main() == expected
    result = capsys.readouterr()
    assert all(key not in result.out + result.err for key in (
        "ACRIN-6668-", "source_record_locator", "entryage", "scenario_id", str(cache),
    ))
    if expected:
        assert not result.out and "失败" in result.err
    else:
        assert not result.err
        return json.loads(result.out)


def test_both_clis_rebuild_the_same_dev_scope_and_inclusive_history_counts(clean, monkeypatch, capsys):
    cache, _, pins = clean
    result = _run(audit, cache, monkeypatch, capsys)
    assert result == _run(audit, cache, monkeypatch, capsys)
    assert result["dataset_sha256"] == pins["dataset_manifest.json"]
    assert result["parent_scenarios_sha256"] == pins["scenario_manifest.jsonl"]
    cutoffs = result["cutoffs"]
    assert (cutoffs["replayed"], cutoffs["blocked"], cutoffs["registration_visible"]) == (35, 2, 33)
    assert cutoffs["excluded_calibration_families"] == 2
    plan = _run(coverage, cache, monkeypatch, capsys, "--repeats", "2", "--transport-retries", "3")
    assert plan["scope_sha256"] == result["scope_sha256"] == pins["subset_manifest.jsonl"]
    assert plan["calibration_sha256"] == result["calibration_sha256"] == audit.packets.TASK_SHA256
    assert plan["source_zip_sha256"] == result["sources"]["zip_sha256"]
    assert plan["pool"] == cutoffs["capacity"]["visible_without_notice"]["exclude_reversed_families"]
    assert (plan["pool"]["families"], plan["pool"]["scenarios"]) == (1, 17)
    assert (plan["repeats"], plan["transport_retries"]) == (2, 3)
    assert plan["provider_requests_sent"] == 0 and plan["sample_drawn"] is False
    assert all(d["request_bounds"] is None for d in plan["designs"])
    # The remaining example starts with an excluded pre-registration scan.
    # History lengths still count it, and include each trigger itself.
    table = plan["visible_events_including_trigger"]
    assert {kind: [cells[band]["scenarios"] for band in coverage.BANDS] for kind, cells in table.items()} == {
        "observation": [1, 0, 0], "treatment": [1, 1, 0], "imaging": [0, 3, 0], "follow_up": [0, 1, 10],
    }


@pytest.mark.parametrize("defect", [
    "task_order", "missing_task", "unknown_task", "dataset_manifest.json", "scenario_manifest.jsonl",
    "subset_manifest.jsonl", "visible_count", "boolean_count",
])
def test_rebuild_rejects_drift_before_emitting_any_results(clean, monkeypatch, capsys, defect):
    cache, pin_file, pins = clean
    order = audit._CALIBRATION_ORDER
    if defect in pins:
        pins[defect] = "0" * 64
        pin_file.write_text(json.dumps({"acrin_unseen": pins}))
        # Exercise the recomputed subset hash even if both published references agree.
        monkeypatch.setattr(audit.packets, "SCOPE_SHA256", pins["subset_manifest.jsonl"])
        monkeypatch.setattr(audit, "review_material", _forbidden)
    elif defect in ("visible_count", "boolean_count"):
        select = audit.select_split

        def drift(*args):
            cases, dev = select(*args)
            row = next(row for row in dev if row["visible_event_count"] == 1)
            row["visible_event_count"] = True if defect == "boolean_count" else 2
            return cases, dev

        monkeypatch.setattr(audit, "select_split", drift)
    else:
        changed = {"task_order": order[::-1], "missing_task": order[:-1], "unknown_task": (*order, "0" * 64)}
        monkeypatch.setattr(audit, "_CALIBRATION_ORDER", changed[defect])
        monkeypatch.setattr(audit, "audit_source_events", _forbidden)
    for module in (audit, coverage):
        _run(module, cache, monkeypatch, capsys, expected=2)
