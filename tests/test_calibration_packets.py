import hashlib
import json
from zipfile import ZipFile

import pytest

from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort
from mdt_demo.research.seeds import seed_cases
from scripts import prepare_acrin_calibration as packets
from scripts.export_blind_tasks import export_blind_tasks


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def calibration(tmp_path, monkeypatch):
    parent = tmp_path / "outputs/acrin_6668_increment_v1"
    source = parent / "inputs/synthetic.json"
    source.parent.mkdir(parents=True)
    base = seed_cases()[0].model_dump(mode="json")
    cases = [{**base, "case_id": f"SYN-{i}"} for i in range(6)]
    source.write_text(json.dumps({"cases": cases}), encoding="utf-8")
    _, manifest, rows = prepare_cohort(
        [("research_json", source, 6)], trigger_scope="latest", dev_ratio=5 / 6, seed=2026,
    )
    frozen = parent / "frozen_cohort"
    publish_cohort(frozen, manifest_files(manifest, rows))
    release = tmp_path / "release"
    tasks = release / packets.TASKS
    blanks = [release / f"annotator_{label}_blank.csv" for label in "AB"]
    assert export_blind_tasks(frozen, [source], "dev", tasks, blank_csvs=blanks) == 5
    handbook = tmp_path / "docs/开发集盲标手册.md"
    handbook.parent.mkdir()
    excerpt = "## 每个截点回答什么\n独立填写。"
    handbook.write_text(
        f"内部前言\n{excerpt}\n**网页录入**\n## 组织者操作\noutputs/private\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(packets, "ROOT", tmp_path)
    monkeypatch.setattr(packets, "RELEASE", release)
    monkeypatch.setattr(packets, "DESTINATION", tmp_path / "packets")
    monkeypatch.setattr(packets, "TASK_SHA256", _sha(tasks))
    monkeypatch.setattr(packets, "BLANK_SHA256", _sha(blanks[0]))
    monkeypatch.setattr(packets, "EXCERPT_SHA256", hashlib.sha256(excerpt.encode()).hexdigest())
    return frozen


def test_packets_contain_only_each_reviewers_material_and_rebuild_identically(calibration, tmp_path):
    out = packets.DESTINATION
    with pytest.raises(ValueError, match="缺失"):
        packets.prepare_packets(out)
    assert not out.exists()
    hashes = packets.prepare_packets(out, build=True)
    expected = {f"ACRIN_dev_{label}.zip" for label in "AB"}
    assert hashes.keys() == {path.name for path in out.iterdir()} == expected
    raw = (packets.RELEASE / packets.TASKS).read_bytes()
    for label in "AB":
        path = out / f"ACRIN_dev_{label}.zip"
        blank = f"annotator_{label}_blank.csv"
        assert hashes[path.name] == _sha(path)
        with ZipFile(path) as archive:
            assert sorted(archive.namelist()) == sorted(["独立评阅说明.md", packets.TASKS, blank])
            assert archive.read(blank) == (packets.RELEASE / blank).read_bytes()
            assert archive.read(packets.TASKS) == raw
            guide = archive.read("独立评阅说明.md").decode()
            assert "独立填写。" in guide
            assert not any(text in guide for text in ("内部前言", "网页录入", "## 组织者", "outputs/private"))
            for task in map(json.loads, raw.splitlines()):
                assert task["scenario_id"] in guide and task["input_sha256"] in guide
    assert packets.prepare_packets(out) == hashes
    rebuilt = tmp_path / "rebuilt"
    assert packets.prepare_packets(rebuilt, build=True) == hashes
    for name in expected:
        assert (out / name).read_bytes() == (rebuilt / name).read_bytes()


@pytest.mark.parametrize("fault", ["outside_dev", "shared_family", "fingerprint", "temporal_audit"])
def test_release_must_match_independent_frozen_dev_cutoffs(calibration, monkeypatch, fault):
    replay = packets.replay_frozen_split

    def changed(directory, inputs, split):
        assert directory == calibration and split == "dev"
        cases, manifest, rows = replay(directory, inputs, split)
        if fault == "outside_dev":
            rows.pop()
        elif fault == "shared_family":
            rows[0]["case_family_id"] = rows[1]["case_family_id"]
        elif fault == "fingerprint":
            rows[0]["blind_material_sha256"] = "0" * 64
        else:
            rows[0]["temporal_audit_passed"] = False
        return cases, manifest, rows

    monkeypatch.setattr(packets, "replay_frozen_split", changed)
    with pytest.raises(ValueError, match="开发病例族|冻结截点"):
        packets.prepare_packets(packets.DESTINATION, build=True)
    assert not packets.DESTINATION.exists()


@pytest.mark.parametrize("fault", ["task_bytes", "filled_blank", "repinned_blank", "organizer", "excerpt"])
def test_tainted_release_publishes_neither_packet(calibration, monkeypatch, fault):
    if fault == "task_bytes":
        path = packets.RELEASE / packets.TASKS
        path.write_bytes(b" " + path.read_bytes())  # Same parsed tasks, different release hash.
    elif fault in {"filled_blank", "repinned_blank"}:
        path = packets.RELEASE / "annotator_B_blank.csv"
        path.write_bytes(path.read_bytes().replace(b",,", b",reviewer,", 1))
        if fault == "repinned_blank":  # Structural checks must stand even if a bad checksum is approved.
            (packets.RELEASE / "annotator_A_blank.csv").write_bytes(path.read_bytes())
            monkeypatch.setattr(packets, "BLANK_SHA256", _sha(path))
    else:
        path = packets.ROOT / "docs/开发集盲标手册.md"
        new_text = "organizer/private" if fault == "organizer" else "未审核文字"
        path.write_text(path.read_text(encoding="utf-8").replace("独立填写。", new_text), encoding="utf-8")
    with pytest.raises(ValueError, match="发布版|原始校准表|组织者材料|评阅说明已变更"):
        packets.prepare_packets(packets.DESTINATION, build=True)
    assert not packets.DESTINATION.exists()


def test_build_never_overwrites_changed_packets_or_writes_inside_frozen_cohort(calibration):
    out = packets.DESTINATION
    packets.prepare_packets(out, build=True)
    (out / "ACRIN_dev_B.zip").write_bytes(b"existing version")
    before = {path.name: path.read_bytes() for path in out.iterdir()}
    for build in (False, True):
        with pytest.raises(ValueError, match="不同版本"):
            packets.prepare_packets(out, build=build)
        assert {path.name: path.read_bytes() for path in out.iterdir()} == before
    for parent in (calibration, packets.RELEASE):
        with pytest.raises(ValueError, match="冻结目录"):
            packets.prepare_packets(parent / "packets", build=True)
        assert not (parent / "packets").exists()


@pytest.mark.parametrize("resigned", [False, True])
def test_changed_task_rejected_even_with_recomputed_fingerprints(calibration, monkeypatch, resigned):
    path = packets.RELEASE / packets.TASKS
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    task = rows[0]
    task["events"][0]["title"] = "未经核对的记录"
    if resigned:
        material = {key: task[key] for key in ("scenario_id", "events")}
        task["input_sha256"] = hashlib.sha256(json.dumps(
            material, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
        ).encode()).hexdigest()
    path.write_bytes(b"".join(json.dumps(row).encode() + b"\n" for row in rows))
    monkeypatch.setattr(packets, "TASK_SHA256", _sha(path))
    with pytest.raises(ValueError, match="冻结截点" if resigned else "input_sha256"):
        packets.prepare_packets(packets.DESTINATION, build=True)
    assert not packets.DESTINATION.exists()


@pytest.mark.parametrize("fault", ["order", "short_row", "fingerprint"])
def test_repinned_blank_must_match_task_rows_and_columns(calibration, monkeypatch, fault):
    path = packets.RELEASE / "annotator_B_blank.csv"
    rows = path.read_bytes().splitlines(keepends=True)
    if fault == "order":
        rows[1], rows[2] = rows[2], rows[1]
    elif fault == "short_row":
        rows[1] = rows[1].replace(b",,", b",", 1)
    else:
        rows[1] = rows[1].replace(rows[1].split(b",")[1], b"0" * 64)
    for label in "AB":
        (packets.RELEASE / f"annotator_{label}_blank.csv").write_bytes(b"".join(rows))
    monkeypatch.setattr(packets, "BLANK_SHA256", _sha(path))
    with pytest.raises(ValueError, match="原始校准表"):
        packets.prepare_packets(packets.DESTINATION, build=True)
    assert not packets.DESTINATION.exists()


def test_cli_defaults_to_read_only_and_ignores_organizer_edits(calibration, monkeypatch, capsys):
    import sys

    out = packets.DESTINATION
    monkeypatch.setattr(sys, "argv", ["prepare"])
    with pytest.raises(SystemExit) as exc:
        packets.main()
    assert exc.value.code == 2 and not out.exists()
    hashes = packets.prepare_packets(out, build=True)
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in out.iterdir()}
    handbook = packets.ROOT / "docs/开发集盲标手册.md"
    with handbook.open("a", encoding="utf-8") as stream:
        stream.write("追加的组织者备注")
    packets.main()
    assert capsys.readouterr().out.splitlines() == [f"{digest}  {name}" for name, digest in hashes.items()]
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in out.iterdir()} == before


def test_packet_paths_cannot_alias_inputs_or_another_packet_location(calibration, tmp_path):
    out = packets.DESTINATION
    packets.prepare_packets(out, build=True)
    for target in (packets.RELEASE, calibration, out):
        alias = tmp_path / f"link-{target.name}"
        alias.symlink_to(target, target_is_directory=True)
        destination = alias if target == out else alias / "nested"
        with pytest.raises(ValueError, match="独立目录"):
            packets.prepare_packets(destination, build=True)
        assert not (target / "nested").exists()
    moved = tmp_path / "outside.zip"
    original = out / "ACRIN_dev_B.zip"
    original.rename(moved)
    original.symlink_to(moved)
    with pytest.raises(ValueError, match="ACRIN_dev_B.zip"):
        packets.prepare_packets(out, build=True)
    assert original.is_symlink() and moved.is_file()
