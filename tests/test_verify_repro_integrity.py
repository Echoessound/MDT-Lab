"""Offline integrity checks for published manifests, pack versions and path boundaries."""

import hashlib
import json
from pathlib import Path
import sys

import pytest

from scripts import verify_repro_integrity as verifier
from scripts.build_repro_pack import build_repro_pack


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def test_cli_checks_data_and_output_trees_without_running_archived_code(tmp_path, capsys, monkeypatch):
    for subtree in ("data", "outputs"):
        folder = tmp_path / subtree / "example"
        (folder / "related").mkdir(parents=True)
        body = b"raise RuntimeError('do not execute')"
        (folder / "related" / "reproduce.py").write_bytes(body)
        (folder / "SHA256SUMS").write_text(f"{sha(body)} *related/reproduce.py\n")
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["verify", "--repo-root", str(tmp_path)])
    assert verifier.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "passed": True, "manifests_verified": 2, "entries_verified": 2, "packs_verified": 0, "errors": [],
    }
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    (tmp_path / "data" / "example" / "related" / "reproduce.py").write_bytes(b"changed")
    assert verifier.main() == 1
    assert "data/example" in capsys.readouterr().out


@pytest.mark.parametrize("case", ["no_targets", "empty", "duplicate", "malformed", "missing", "directory",
                                  "traversal", "absolute", "symlink_file", "symlink_parent", "symlink_manifest"])
def test_reports_invalid_or_escaping_manifest_entries(tmp_path, case, monkeypatch):
    folder = tmp_path / "outputs" / "pack"
    folder.mkdir(parents=True)
    outside = folder.parent / "outside"
    outside.write_bytes(b"sample")
    target = folder / "sample"
    target.write_bytes(b"sample")
    checksum = sha(b"sample")
    manifest = folder / "SHA256SUMS"
    if case == "symlink_manifest":
        outside.write_text(f"{checksum}  sample\n")
        manifest.symlink_to(outside)
    elif case != "no_targets":
        if case == "symlink_file":
            target.unlink()
            target.symlink_to(outside)
        if case == "symlink_parent":
            (folder / "alias").symlink_to(outside.parent, target_is_directory=True)
        rows = {
            "empty": "",
            "duplicate": f"{checksum}  sample\n{checksum}  ./sample\n",
            "malformed": "not-an-actual-digest  sample\n",
            "missing": f"{checksum}  missing\n",
            "directory": f"{checksum}  .\n",
            "traversal": f"{checksum}  ../outside\n",
            "absolute": f"{checksum}  {outside}\n",
            "symlink_file": f"{checksum}  sample\n",
            "symlink_parent": f"{checksum}  alias/outside\n",
        }
        manifest.write_text(rows[case])
    read = Path.open

    def guarded_open(path, *args, **kwargs):
        assert path.resolve() != outside
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    report = verifier.verify_repro_integrity(tmp_path)
    assert not report["passed"] and report["errors"]


def _rewrite_sibling_hashes(folder, version):
    """Give a legacy or archive fixture a consistent outer envelope."""
    dataset = json.loads((folder / "dataset_manifest.json").read_bytes())
    dataset["manifest_version"] = version
    if version == "dataset-manifest-v1":
        rows = [json.loads(line) for line in (folder / "scenario_manifest.jsonl").read_bytes().splitlines()]
        dataset["scenario_manifest_sha256"] = sha(json.dumps(
            rows, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
    (folder / "dataset_manifest.json").write_text(json.dumps(dataset))
    config = json.loads((folder / "experiment_config.json").read_bytes())
    config["dataset_manifest_sha256"] = sha((folder / "dataset_manifest.json").read_bytes())
    (folder / "experiment_config.json").write_text(json.dumps(config))
    summary = json.loads((folder / "statistics_summary.json").read_bytes())
    summary["provenance"].update(dataset_manifest_sha256=config["dataset_manifest_sha256"],
                                 experiment_config_sha256=sha((folder / "experiment_config.json").read_bytes()))
    (folder / "statistics_summary.json").write_text(json.dumps(summary))
    (folder / "reproduce.md").write_text("".join(
        f"| `{name}` | `{sha((folder / name).read_bytes())}` |\n" for name in verifier.PACK_FILES))


@pytest.fixture
def pack(tmp_path):
    directory = tmp_path / "outputs" / "repro"
    build_repro_pack(output_dir=directory, split_filter="dev", dev_ratio=1.0,
                     sources=[("seed", None, 1)], trigger_scope="latest")
    return directory


@pytest.mark.parametrize("version", ["dataset-manifest-v1", "dataset-manifest-v2", "archive-dataset-manifest-v1"])
def test_validates_legacy_array_and_current_byte_fingerprints(tmp_path, pack, version):
    assert verifier.verify_repro_integrity(tmp_path)["packs_verified"] == 1
    _rewrite_sibling_hashes(pack, version)
    report = verifier.verify_repro_integrity(tmp_path)
    assert report["passed"] and report["packs_verified"] == 1
    (pack / "scenario_manifest.jsonl").write_bytes((pack / "scenario_manifest.jsonl").read_bytes() + b" ")
    assert not verifier.verify_repro_integrity(tmp_path)["passed"]


@pytest.mark.parametrize("name", ["reproduce.md", "experiment_config.json", "run_index.jsonl", "scores.csv"])
def test_incomplete_pack_fails_even_when_other_manifests_pass(tmp_path, pack, name):
    (pack / name).unlink()
    data = tmp_path / "data"
    data.mkdir()
    (data / "sample").write_bytes(b"x")
    (data / "SHA256SUMS").write_text(f"{sha(b'x')}  sample\n")
    report = verifier.verify_repro_integrity(tmp_path)
    assert report["manifests_verified"] == 1 and not report["passed"]


@pytest.mark.parametrize("name", ["statistics_summary.json", "experiment_config.json", "dataset_manifest.json"])
def test_changed_inner_hash_is_detected_even_when_outer_files_are_rehashed(tmp_path, pack, name):
    path = pack / name
    data = json.loads(path.read_bytes())
    record = data["provenance"] if name == "statistics_summary.json" else data
    record["scenario_manifest_sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    _rewrite_sibling_hashes(pack, "dataset-manifest-v2")
    result = verifier.verify_repro_integrity(tmp_path)
    assert not result["passed"] and name in result["errors"][0]


@pytest.mark.parametrize("primary", ["paired_methods.csv", "paired_results.csv", "scenario_manifest.jsonl"])
def test_frozen_and_paired_releases_require_complete_checksums(tmp_path, pack, primary):
    folder = pack.parent / "release"
    folder.mkdir()
    if primary == "scenario_manifest.jsonl":
        secondary = "dataset_manifest.json"
        for name in (primary, secondary):
            (folder / name).write_bytes((pack / name).read_bytes())
    else:
        secondary = "summary.json"
        (folder / secondary).write_text("{}")
        (folder / primary).write_text("method,score\n")
    manifest = folder / "SHA256SUMS"
    for listing in (None, [primary], [secondary], [primary, secondary]):
        if listing:
            manifest.write_text("".join(
                f"{sha((folder / name).read_bytes())}  {name}\n" for name in listing))
        report = verifier.verify_repro_integrity(tmp_path)
        assert report["packs_verified"] == 1
        assert report["passed"] == (listing == [primary, secondary])
        if not report["passed"]:
            assert "SHA256SUMS" in report["errors"][0]


def _release(directory, content=b"original"):
    directory.mkdir(exist_ok=True)
    (directory / "report.json").write_bytes(content)
    sums = directory / "SHA256SUMS_ALL"
    sums.write_text(f"{sha(content)}  report.json\n")
    return sums


def _inventory(root, *paths):
    inventory = root / "inventory.json"
    inventory.write_text(json.dumps({
        "version": verifier.INVENTORY_VERSION,
        "sha256": {p.relative_to(root).as_posix(): sha(p.read_bytes()) for p in paths},
    }))
    return inventory


def test_inventory_cli_detects_missing_release_and_rehashed_files(tmp_path, pack, monkeypatch, capsys):
    release = pack.parent / "complete"
    checksums = _release(release)
    inventory = _inventory(tmp_path, checksums, pack / "reproduce.md")
    # The baseline is a minimum set, so a later release must not fail verification.
    _release(pack.parent / "later")
    monkeypatch.setattr(sys, "argv", ["verify", "--repo-root", str(tmp_path), "--inventory", str(inventory)])
    assert verifier.main() == 0
    assert json.loads(capsys.readouterr().out) == {
        "passed": True, "manifests_verified": 2, "entries_verified": 2, "packs_verified": 1,
        "inventory_entries_verified": 2, "errors": [],
    }
    (release / "report.json").write_bytes(b"new")
    assert not verifier.verify_repro_integrity(tmp_path)["passed"]
    _release(release, b"new")
    assert verifier.verify_repro_integrity(tmp_path)["passed"]
    assert verifier.main() == 1
    result = json.loads(capsys.readouterr().out)
    assert result["inventory_entries_verified"] == 1 and "基线指纹不符" in result["errors"][0]
    _release(release)
    pack.rename(tmp_path / "removed")
    assert verifier.verify_repro_integrity(tmp_path)["passed"]
    result = verifier.verify_repro_integrity(tmp_path, inventory=inventory)
    assert not result["passed"] and "outputs/repro/reproduce.md" in result["errors"][0]
    assert result["inventory_entries_verified"] == 1


@pytest.mark.parametrize("invalid", [
    "", '{"version": "unknown", "sha256": {}}',
    '{"version": "mdt-repro-inventory-v1", "sha256": {}}',
    '{"version": "mdt-repro-inventory-v1", "sha256": {"outputs/../SHA256SUMS": "' + "0" * 64 + '"}}',
    '{"version": "mdt-repro-inventory-v1", "sha256": {"data/SHA256SUMS": "bad"}}',
    '{"version": "mdt-repro-inventory-v1", "sha256": {}, "sha256": {}}',
])
def test_inventory_must_be_valid_and_nonempty(tmp_path, invalid):
    _release(tmp_path / "data")
    inventory = tmp_path / "baseline.json"
    inventory.write_text(invalid)
    check = verifier.verify_repro_integrity(tmp_path, inventory=inventory)
    assert not check["passed"] and check["inventory_entries_verified"] == 0
    assert "发布基线" in check["errors"][0]


def test_published_llm_results_need_full_coverage_but_live_checkpoints_are_not_releases(tmp_path):
    _release(tmp_path / "data")
    directory = tmp_path / "outputs"
    directory.mkdir()
    names = ("llm_paired_results.json", "llm_batch_status.json", "llm_checkpoint.sqlite3")
    for name in names:
        (directory / name).write_bytes(b"example")
    assert verifier.verify_repro_integrity(tmp_path)["passed"]
    (directory / "README.md").write_text("published batch")
    assert not verifier.verify_repro_integrity(tmp_path)["passed"]
    manifest = directory / "SHA256SUMS"
    for omitted in [*names, None]:
        manifest.write_text("".join(f"{sha(b'example')}  {name}\n" for name in names if name != omitted))
        report = verifier.verify_repro_integrity(tmp_path)
        assert report["passed"] == (omitted is None)


@pytest.mark.parametrize("paired", ["paired_results.csv", "paired_methods.csv"])
def test_missing_summary_cannot_be_hidden_by_removing_its_checksum(tmp_path, paired):
    directory = tmp_path / "outputs"
    directory.mkdir()
    (directory / paired).write_bytes(b"method,score")
    (directory / "SHA256SUMS").write_text(f"{sha(b'method,score')}  {paired}\n")
    report = verifier.verify_repro_integrity(tmp_path)
    assert not report["passed"] and "summary.json" in report["errors"][0]
