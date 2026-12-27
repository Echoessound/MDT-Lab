"""Precommit, build and recheck a miniature draw without study data or provider calls."""

from collections import Counter
import hashlib
import json
import socket
import sys
from zipfile import ZipFile

import pytest

from mdt_demo.research.cohort_freeze import manifest_files, publish_cohort
from mdt_demo.research.cohort_split import build_dataset_and_scenario_manifests, scenario_manifest_lines
from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_planning import _dev_selection, _development_index
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.seeds import seed_cases
from scripts import prepare_acrin_pilot as pilot
from test_review_replay import _sha, _tree


_SEED = "a3" * 32
_OTHER_SEED = "7f" * 32


@pytest.fixture
def candidates(monkeypatch):
    # All nine synthetic families can fill any of four cells. Two follow-up
    # cutoffs per family must not count as two chances in the first stage.
    base = seed_cases()[0].model_dump(mode="json")
    template = base["timeline"][0]
    base["timeline"] = [
        {**template, "event_id": f"SYN_EVT_{i}", "occurred_at": f"2026-01-{i:02}",
         "event_type": kind, "title": "合成事件", "facts": {"offset_days": i}}
        for i, kind in enumerate((*pilot.coverage.TRIGGERS, "follow_up"), 1)
    ]
    cases = [ResearchCase.model_validate({**base, "case_id": f"private-family-{i}"}) for i in range(9)]
    manifest, rows = build_dataset_and_scenario_manifests(cases, {"source": "synthetic"}, dev_ratio=1)
    audit = {
        "dataset_sha256": hashlib.sha256(manifest_files(manifest, rows)["dataset_manifest.json"]).hexdigest(),
        "parent_scenarios_sha256": manifest["scenario_manifest_sha256"],
        "scope_sha256": manifest["scenario_manifest_sha256"], "calibration_sha256": digest([]),
        "sources": {"zip_sha256": {}},
        "cutoffs": {"capacity": {"visible_without_notice": {
            "exclude_reversed_families": pilot.sources.packets._capacity(rows),
        }}},
    }
    monkeypatch.setattr(pilot.coverage, "SIZES", (8,))
    monkeypatch.setattr(pilot.sources, "_verified_candidates", lambda raw_dir: (audit, rows, cases))
    monkeypatch.setattr(socket.socket, "connect", lambda *args: pytest.fail("unexpected network access"))
    return rows


@pytest.fixture
def cli(candidates, monkeypatch, tmp_path, capsys):
    def invoke(mode, *args, code=0):
        monkeypatch.setattr(sys, "argv", ["prepare", mode, "--families", "8", *map(str, args)])
        before = _tree(tmp_path)
        assert pilot.main() == code
        out, err = capsys.readouterr()
        assert all(token not in out + err for token in (
            str(tmp_path), "private-", "SYN_EVT_", _SEED, _OTHER_SEED, "Traceback",
        ))
        if mode != "build" or code:
            assert _tree(tmp_path) == before
        if code:
            assert not out and "失败" in err
            return
        assert not err
        report = json.loads(out)
        assert report["sample_drawn"] is (mode != "plan")
        assert report["provider_requests_sent"] == report["test_scenarios_evaluated"] == 0
        assert report["design_sha256"] == digest(report["design"])
        return report
    return invoke


@pytest.fixture
def committed(cli, tmp_path):
    seed = tmp_path / "private-seed"
    seed.write_bytes((_SEED + "\n").encode())
    report = cli("plan", "--seed-sha256", _sha(seed))
    assert report["design"]["seed_sha256"] == _sha(seed)
    directory = tmp_path / "private-output" / "复核 01"
    return seed, report, directory


def _options(seed, report, directory):
    return ["--seed-file", seed, "--expected-design-sha256", report["design_sha256"], "--directory", directory]


def test_cli_precommit_draw_and_detached_verification(cli, candidates, committed, tmp_path):
    seed, report, directory = committed
    design = report["design"]
    assert design["eligible_families"] == 9 and design["eligible_scenarios"] == 45
    assert int(design["feasible_assignments"]) == 22680  # 9! / ((2!)**4)
    assert not directory.parent.exists()
    args = _options(*committed)
    built = cli("build", *args)
    assert built["design"] == design
    manifest = directory / "selection.json"
    assert built["selection_sha256"] == _sha(manifest)
    selection = json.loads(manifest.read_bytes())
    assert selection["design_sha256"] == report["design_sha256"]
    selected = [row for row in candidates if row["scenario_id"] in selection["scenario_ids"]]
    assert [row["scenario_id"] for row in selected] == selection["scenario_ids"]
    assert len({r["case_family_id"] for r in selected}) == len(selected) == 8
    assert Counter(r["trigger_event_type"] for r in selected) == dict.fromkeys(pilot.coverage.TRIGGERS, 2)
    raw = "".join(scenario_manifest_lines(selected)).encode()
    assert hashlib.sha256(raw).hexdigest() == selection["selected_scenario_manifest_sha256"]
    files = {"dev_tasks.jsonl", "ACRIN_pilot_A.zip", "ACRIN_pilot_B.zip"}
    assert set(p.name for p in directory.iterdir()) == files | {"selection.json"}
    assert selection["artifact_sha256"] == {name: _sha(directory / name) for name in files}
    tasks = (directory / "dev_tasks.jsonl").read_bytes()
    materials = [json.loads(line) for line in tasks.splitlines()]
    assert len(materials) == len(selected)
    assert {row["scenario_id"]: row["input_sha256"] for row in materials} == {
        row["scenario_id"]: row["blind_material_sha256"] for row in selected
    }
    for label in ("A", "B"):
        with ZipFile(directory / f"ACRIN_pilot_{label}.zip") as archive:
            assert archive.read("dev_tasks.jsonl") == tasks
            assert set(archive.namelist()) == {"独立评阅说明.md", "dev_tasks.jsonl", f"annotator_{label}_blank.csv"}
    verified = cli("verify", *args, "--expected-selection-sha256", _sha(manifest))
    assert verified == {**built, "mode": "verify"}
    cli("build", *args, code=2)
    second = tmp_path / "private-copy"
    assert cli("build", *_options(seed, report, second)) == built
    assert all((second / p.name).read_bytes() == p.read_bytes() for p in directory.iterdir())


def test_uncommitted_plan_or_changed_inputs_cannot_draw(cli, committed, candidates, monkeypatch):
    seed, report, directory = committed
    monkeypatch.setattr(pilot, "_draw", lambda *args: pytest.fail("drew before checking approval"))
    preview = cli("plan")
    assert preview["design"]["seed_sha256"] is None and preview["design_sha256"] != report["design_sha256"]
    cli("build", *_options(seed, preview, directory), code=2)
    cli("plan", "--seed-sha256", "private-invalid", code=2)
    for text in (_OTHER_SEED, _SEED, _SEED + "\n\n", "private-malformed"):
        seed.write_bytes(text.encode())
        cli("build", *_options(*committed), code=2)
    seed.write_bytes((_SEED + "\n").encode())
    original = seed.with_suffix(".original")
    seed.rename(original)
    seed.symlink_to(original)
    cli("build", *_options(*committed), code=2)
    seed.unlink()
    original.rename(seed)
    candidates.reverse()
    cli("build", *_options(*committed), code=2)
    assert not directory.parent.exists()


@pytest.mark.parametrize("fault", ["anchor", "extra", "missing", "link", "dangling", "modified", "manifest"])
def test_verify_rejects_incomplete_or_changed_releases_without_writing(cli, committed, tmp_path, fault):
    args = _options(*committed)
    anchor = cli("build", *args)["selection_sha256"]
    directory = committed[2]
    packet = directory / "ACRIN_pilot_A.zip"
    if fault == "anchor":
        anchor = "0" * 64
    elif fault == "extra":
        (directory / "private-extra").touch()
    elif fault == "missing":
        packet.unlink()
    elif fault in ("link", "dangling"):
        original = tmp_path / "private-archive"
        packet.rename(original)
        packet.symlink_to(original if fault == "link" else tmp_path / "missing")
    elif fault == "modified":
        packet.write_bytes(packet.read_bytes() + b"\n")
    else:
        manifest = directory / "selection.json"
        manifest.write_bytes(manifest.read_bytes() + b"\n")
        anchor = _sha(manifest)
    cli("verify", *args, "--expected-selection-sha256", anchor, code=2)


@pytest.mark.parametrize("fault", ["raw", "frozen", "existing", "link"])
def test_build_preserves_protected_outputs(cli, committed, tmp_path, fault):
    seed, report, directory = committed
    args = []
    if fault == "raw":
        args = ["--from-raw", tmp_path]
    elif fault == "frozen":
        (tmp_path / "SHA256SUMS").touch()
    elif fault == "existing":
        directory.mkdir(parents=True)
    else:
        directory.parent.mkdir()
        directory.symlink_to(tmp_path / "missing")
    cli("build", *_options(seed, report, directory), *args, code=2)


def test_equal_family_design_requires_same_mode_for_all_three_stages(cli, committed):
    seed, uniform, directory = committed
    mode = ["--assignment", "equal-family"]
    report = cli("plan", *mode, "--seed-sha256", _sha(seed))
    assert report["design_sha256"] != uniform["design_sha256"]
    design = report["design"]
    assert design["feasible_assignments"] == "22680" and design["draw_space_size"] == "9"
    assert design["family_inclusion"] == [
        {"assignments": "8", "families": 9, "probability": round(8 / 9, 8)}
    ]
    args = _options(seed, report, directory)
    cli("build", *args, code=2)
    cli("build", *mode, *_options(*committed), code=2)
    built = cli("build", *mode, *args)
    proof = [*args, "--expected-selection-sha256", built["selection_sha256"]]
    cli("verify", *proof, code=2)
    assert cli("verify", *mode, *proof) == {**built, "mode": "verify"}


@pytest.mark.parametrize("mode", ["uniform", "equal-family"])
def test_planner_accepts_unchanged_cli_selection_and_complete_synthetic_scope(cli, committed, tmp_path, mode):
    seed, _, directory = committed
    _, rows, cases = pilot.sources._verified_candidates(None)
    manifest, _ = build_dataset_and_scenario_manifests(cases, {"source": "synthetic"}, dev_ratio=1)
    cohort = tmp_path / "frozen"
    publish_cohort(cohort, manifest_files(manifest, rows))
    scope = _development_index(cohort, cohort / "scenario_manifest.jsonl")
    choice = ["--assignment", mode]
    plan = cli("plan", *choice, "--seed-sha256", _sha(seed))
    built = cli("build", *choice, *_options(seed, plan, directory))
    selection = _dev_selection(directory / "selection.json", built["selection_sha256"], scope)
    materials = (directory / "dev_tasks.jsonl").read_bytes()
    assert selection.ids == {json.loads(line)["scenario_id"] for line in materials.splitlines()}
    assert selection.tasks_sha256 == hashlib.sha256(materials).hexdigest()
    assert selection.binding["design_sha256"] == plan["design_sha256"]
