"""G05 diagnostics and report publication must protect private review originals."""

import json
import stat
import sys

import pytest

from scripts.plan_formal_experiment import main
from test_pilot_endpoints_integration import referenced_pilot
from test_pilot_planning import pilot_batch


@pytest.fixture
def private_plan(referenced_pilot, tmp_path, monkeypatch, capsys):
    cohort, archive, original, data = referenced_pilot
    references = original.rename(tmp_path / "private_review.jsonl")
    rows = [json.loads(line) for line in references.read_text().splitlines()]
    for row in rows:
        row.update(annotator_id="private_reader", rationale="private_reason")
    references.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def run(output, expected, *, check_diagnostics=True):
        monkeypatch.setattr(sys, "argv", [
            "plan", "--cohort", str(cohort), "--archives", str(archive),
            "--annotations", str(references), "--output-dir", str(output),
        ])
        capsys.readouterr()
        if expected == 2:
            with pytest.raises(SystemExit) as error:
                main()
            assert error.value.code == 2
        else:
            assert main() == expected
        capture = capsys.readouterr()
        if not check_diagnostics:
            return
        text = capture.out + capture.err
        assert text.strip()
        for marker in (str(tmp_path), "private_", "Traceback", *(s["scenario_id"] for s in data["scenarios"])):
            assert marker not in text

    return references, run


@pytest.mark.parametrize("fault", ["missing", "fingerprint", "evidence", "archive"])
def test_reference_diagnostics_omit_identifiers_paths_and_content(private_plan, tmp_path, pilot_batch, fault):
    references, run = private_plan
    if fault == "missing":
        references.unlink()
    elif fault == "archive":
        _, archive = pilot_batch
        data = json.loads(archive.read_bytes())
        next(iter(data["matrices"].values()))["trigger_event_id"] = "E999"
        archive.write_text(json.dumps(data))
    else:
        first, *remaining = references.read_text().splitlines()
        row = json.loads(first)
        if fault == "fingerprint":
            row["input_sha256"] = "0" * 64
        else:
            row["evidence_ids"] = ["E999:private_fact"]
        references.write_text("\n".join([json.dumps(row), *remaining]) + "\n")
    output = tmp_path / "unused"
    run(output, 2)
    assert not output.exists()


def test_successful_plan_is_owner_only_and_does_not_print_private_paths(private_plan, tmp_path):
    references, run = private_plan
    original = references.read_bytes()
    output = tmp_path / "private_output"
    run(output, 0)
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    assert {p.name for p in output.iterdir()} == {"pilot_plan.json", "pilot_report.md"}
    for path in output.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert b"private_" not in path.read_bytes()
    assert references.read_bytes() == original


@pytest.mark.parametrize("alias", ["directory", "files", "loop"])
def test_symlinked_reports_cannot_count_as_idempotent_republication(private_plan, tmp_path, alias):
    _, run = private_plan
    output = tmp_path / "plan"
    run(output, 0, check_diagnostics=False)
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir()}
    target = tmp_path / "alias"
    if alias == "files":
        target.mkdir()
        for name in before:
            (target / name).symlink_to(output / name)
    else:
        target.symlink_to(output if alias == "directory" else target, target_is_directory=True)
    run(target, 2)
    assert before == {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in output.iterdir()}
    if alias == "files":
        assert all((target / name).is_symlink() for name in before)
    else:
        assert target.is_symlink()


@pytest.mark.parametrize("location", ["original_file", "existing_directory"])
def test_publication_preserves_review_originals(private_plan, tmp_path, location):
    references, run = private_plan
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
    run(references if location == "original_file" else tmp_path, 2)
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.rglob("*") if p.is_file()}
