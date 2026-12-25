"""An independent reader can replay a G05 package without the organizer's originals."""

import csv
import json
import subprocess
import sys

import pytest

from mdt_demo.research.experiments import digest
from scripts.build_repro_pack import build_repro_pack
from scripts.verify_repro_integrity import CONFIG_HASHES, SUMMARY_HASHES, _check_pack
from test_batch_repro_extensions import FULL_FILES, _jsonl
from test_pilot_score_binding import pilot_batch, reviewed_archive
from test_review_replay import _sha, _tree


@pytest.fixture
def pack(reviewed_archive, tmp_path):
    target = tmp_path / "independent copy"
    build_repro_pack(output_dir=target, full_repro_pack=True, **reviewed_archive)
    assert {entry.name for entry in target.iterdir()} == FULL_FILES
    # Invalidate every path embedded in reproduce.md, including the blind consensus.
    for path in reviewed_archive.values():
        path.rename(path.with_suffix(".unavailable"))
    return target


def _run(pack, *args, code=0):
    before = _tree(pack.parent)
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "scripts/replay_pilot_pack.py", "--pack", str(pack), *args],
        capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == code, result.stderr
    assert _tree(pack.parent) == before
    for token in ("private_reader_", "private_reason", "LUNG-SYN-", "pilot-offline-fixture",
                  "private-invalid", str(pack.parent), "Traceback"):
        assert token not in result.stdout + result.stderr
    if code:
        assert result.stderr.strip() and not result.stdout
        return
    assert not result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("pilot_batch", [None, "incomplete", "failed"], indirect=True)
def test_detached_pack_replays_complete_partial_and_failed_pairs(pack, pilot_batch):
    published = json.loads((pack / "statistics_summary.json").read_bytes())["reference_analysis"]
    anchor = _sha(pack / "reproduce.md")
    result = _run(pack, "--expected-reproduce-sha256", anchor)
    assert result["passed"] is True and result["reproduce_sha256"] == anchor
    assert result["scenario_count"] == 3 and result["family_count"] == 2
    assert result["reference_analysis_sha256"] == digest(published)
    assert result["overall"] == published["overall"]
    safety = result["overall"]["false_pass"]
    assert safety["paired_scenarios"] == (3 if "completed" in safety["status_counts"] else 0)
    assert safety["B3"]["observed_outputs"] == (0 if "failed" in safety["status_counts"] else 3)


def test_externally_retained_digest_detects_regenerated_manifest(pack):
    manifest = pack / "reproduce.md"
    anchor = _sha(manifest)
    manifest.write_bytes(manifest.read_bytes() + b"\n")
    assert _run(pack)["reproduce_sha256"] != anchor
    for invalid in (anchor, "", "private-invalid"):
        _run(pack, "--expected-reproduce-sha256", invalid, code=2)


def test_unbound_pack_is_not_a_pilot(pack, reviewed_archive, tmp_path):
    # Restore this fixture's inputs to emit an ordinary, structurally valid nine-file pack.
    for path in reviewed_archive.values():
        path.with_suffix(".unavailable").rename(path)
    directory = tmp_path / "unbound"
    inputs = {key: value for key, value in reviewed_archive.items() if key != "pilot_plan_path"}
    build_repro_pack(output_dir=directory, full_repro_pack=True, **inputs)
    assert _check_pack(directory) == _sha(directory / "reproduce.md")
    assert "g05-reader.pyz" not in (directory / "reproduce.md").read_text()
    assert "scripts/build_pilot_reader.py" not in json.loads(
        (directory / "experiment_config.json").read_bytes())["implementation_sha256"]
    _run(directory, code=2)


def test_derived_a5_has_coverage_but_no_independent_method_rows(reviewed_archive, tmp_path):
    directory = tmp_path / "with A5"
    build_repro_pack(output_dir=directory, full_repro_pack=True, include_evidence_ablation=True, **reviewed_archive)
    result = _run(directory)
    assert "B3_vs_A5" not in result["paired_contrasts"]
    summary = json.loads((directory / "statistics_summary.json").read_bytes())
    assert summary["provenance"]["evidence_ablation"]["derived_scenarios"] == 3
    summary["provenance"]["evidence_ablation"]["derived_scenarios"] -= 1
    _refresh_hashes(directory, summary)
    _run(directory, code=2)


def _refresh_hashes(pack, summary):
    """Keep the ordinary file-integrity envelope valid after changing the contents."""
    dataset = pack / "dataset_manifest.json"
    config = pack / "experiment_config.json"
    data = json.loads(dataset.read_bytes())
    data["scenario_manifest_sha256"] = _sha(pack / "scenario_manifest.jsonl")
    dataset.write_text(json.dumps(data))
    settings = json.loads(config.read_bytes())
    analysis_sha = digest(summary["reference_analysis"])
    settings["reference_analysis_sha256"] = analysis_sha
    settings.update({key: _sha(pack / name) for key, name in CONFIG_HASHES.items()})
    config.write_text(json.dumps(settings))
    summary["provenance"]["reference_analysis_sha256"] = analysis_sha
    summary["provenance"].update({key: _sha(pack / name) for key, name in SUMMARY_HASHES.items()})
    (pack / "statistics_summary.json").write_text(json.dumps(summary))
    manifest = pack / "reproduce.md"
    lines = manifest.read_text().splitlines(keepends=True)
    for name in FULL_FILES - {"reproduce.md"}:
        index, = [i for i, line in enumerate(lines) if line.startswith(f"| `{name}` |")]
        lines[index] = f"| `{name}` | `{_sha(pack / name)}` |\n"
    manifest.write_text("".join(lines))
    assert _check_pack(pack) == _sha(manifest)


@pytest.mark.parametrize("fault", [
    "split", "audit", "calls", "family", "missing_method", "duplicate", "hits", "selected",
    "overall", "stratum",
])
def test_replay_rejects_inconsistent_records_even_if_all_hashes_match(pack, fault):
    summary = json.loads((pack / "statistics_summary.json").read_bytes())
    if fault in {"split", "audit", "calls", "family"}:
        path = pack / ("scenario_manifest.jsonl" if fault == "split" else "run_index.jsonl")
        rows = _jsonl(path)
        if fault == "split":
            rows[0]["split"] = "test"
        elif fault == "audit":
            rows[0]["b3_temporal_audit_passed"] = False
        elif fault == "calls":
            rows[0]["fixed_calls"] += 1
        else:
            rows[0]["case_family_id"] = "private-invalid"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    elif fault in {"overall", "stratum"}:
        report = summary["reference_analysis"]
        group = report["overall"] if fault == "overall" else next(iter(report["by_source"].values()))
        group["false_pass"]["B3"]["observed_outputs"] -= 1
    else:
        path = pack / "scores.csv"
        with path.open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        if fault == "missing_method":
            rows.remove(next(row for row in rows if row["method_id"] == "B0"))
        elif fault == "duplicate":
            rows.append(rows[0])
        elif fault == "hits":
            b3 = next(row for row in rows if row["method_id"] == "B3")
            b3["required_agent_hits"] = str(1 - int(b3["required_agent_hits"]))
        else:
            # Keep the published count intact but change which specialist was selected.
            for row in rows:
                if row["method_id"] in {"B2", "B3"} and row["required_agent_hits"] == "0":
                    row["selected_agents"] = json.dumps(["oncology", "surgery"])
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
            writer.writeheader()
            writer.writerows(rows)
    _refresh_hashes(pack, summary)
    _run(pack, code=2)
