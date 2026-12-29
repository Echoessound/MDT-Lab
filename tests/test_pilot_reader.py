"""The single-file reader must work without the repository or installed packages."""

import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from zipfile import ZipFile

import pytest

from mdt_demo.research.pilot_endpoints import DECISIONS
from mdt_demo.schemas import Decision
from scripts.build_pilot_reader import build_reader, publish_reader
from test_pilot_pack_replay import _refresh_hashes, _run, pack, pilot_batch, reviewed_archive
from test_review_replay import _sha, _tree


def test_bound_pack_records_the_reader_and_the_external_digest_command(pack):
    implementation = json.loads((pack / "experiment_config.json").read_bytes())["implementation_sha256"]
    paths = [
        "scripts/replay_pilot_pack.py", "scripts/verify_repro_integrity.py", "scripts/pilot_table_checks.py",
        "scripts/build_pilot_reader.py", "src/mdt_demo/research/pilot_endpoints.py",
        "src/mdt_demo/research/pilot_run_audit.py",
        "src/mdt_demo/research/pilot_execution.py",
    ]
    for path in paths:
        assert implementation[path] == _sha(Path(path))
    command, = [shlex.split(line) for line in (pack / "reproduce.md").read_text().splitlines()
                if line.startswith("python3 -I")]
    assert command[:-1] == ["python3", "-I", "-B", "-S", "../g05-reader.pyz", "--pack", ".",
                           "--expected-reproduce-sha256"]
    assert command[-1].startswith("${saved_sha256:?")


def test_reader_contains_only_review_code(tmp_path):
    assert DECISIONS == set(Decision)
    raw = build_reader()
    with ZipFile(io.BytesIO(raw)) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == {
            "__main__.py", "scripts/__init__.py", "scripts/replay_pilot_pack.py",
            "scripts/verify_repro_integrity.py", "scripts/pilot_table_checks.py",
            "mdt_demo/__init__.py", "mdt_demo/research/__init__.py", "mdt_demo/research/pilot_endpoints.py",
            "mdt_demo/research/pilot_run_audit.py",
            "mdt_demo/research/pilot_execution.py",
        }
    target = tmp_path / "standalone" / "reader.pyz"
    assert publish_reader(target) == _sha(target)
    assert target.read_bytes() == raw
    before = _tree(tmp_path)
    with pytest.raises(FileExistsError):
        publish_reader(target)
    assert _tree(tmp_path) == before


@pytest.mark.parametrize("marker", ["dataset_manifest.json", "SHA256SUMS", "SHA256SUMS_ALL", "reproduce.md"])
def test_reader_stays_outside_existing_releases(tmp_path, marker):
    (tmp_path / marker).touch()
    with pytest.raises(ValueError):
        publish_reader(tmp_path / "nested" / "reader.pyz")
    assert not (tmp_path / "nested").exists()


@pytest.mark.parametrize("pilot_batch", [None, "incomplete", "failed"], indirect=True)
def test_reader_and_source_agree_without_originals(tmp_path, pack, pilot_batch):
    directory = tmp_path / "独立 复核"
    reader = directory / "reader.pyz"
    publish_reader(reader)
    expected = _run(pack, "--expected-reproduce-sha256", _sha(pack / "reproduce.md"))
    detached = directory / "开发九文件"
    pack.rename(detached)
    # Neither the invoking directory nor the pack should supply executable dependencies.
    for folder in (directory, detached):
        (folder / "scripts.py").write_text("raise RuntimeError('untrusted module')\n")

    def run(digest, code):
        before = _tree(directory)
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-S", reader.name, "--pack", detached.name,
             "--expected-reproduce-sha256", digest], cwd=directory, timeout=20, capture_output=True,
            env={**os.environ, "PYTHONPATH": str(detached)},
        )
        assert process.returncode == code, process.stderr
        assert _tree(directory) == before
        if code:
            assert not process.stdout and process.stderr and b"Traceback" not in process.stderr
        else:
            assert not process.stderr and json.loads(process.stdout) == expected

    anchor = _sha(detached / "reproduce.md")
    run(anchor, 0)
    run("0" * 64, 2)
    summary = json.loads((detached / "statistics_summary.json").read_bytes())
    summary["methods"][0]["total_calls"] += 1
    _refresh_hashes(detached, summary)
    run(_sha(detached / "reproduce.md"), 2)


def test_cli_does_not_follow_or_replace_output_links(tmp_path):
    path = tmp_path / "output.pyz"
    path.symlink_to(tmp_path / "missing")
    before = _tree(tmp_path)
    process = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "scripts/build_pilot_reader.py", "--output", str(path)],
        capture_output=True, timeout=10,
    )
    assert process.returncode == 2 and not process.stdout and b"Traceback" not in process.stderr
    assert path.is_symlink() and _tree(tmp_path) == before
