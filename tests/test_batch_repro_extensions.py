"""Offline acceptance checks for the opt-in nine-file LLM archive pack."""

import hashlib
import json
from pathlib import Path
import shlex
import socket
import sys

import pytest

from mdt_demo.research import evaluation
from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.schemas import ResearchCase
from scripts import build_repro_pack as pack
from test_offline_llm_repro_pack import archived_batch


PAPER_FILES = {"scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json"}
FULL_FILES = {
    *PAPER_FILES, "dataset_manifest.json", "scenario_manifest.jsonl", "run_index.jsonl",
    "experiment_config.json", "reproduce.md",
}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _jsonl(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_full_pack_requires_an_archive(tmp_path):
    with pytest.raises(ValueError, match="--llm-archive"):
        pack.build_repro_pack(output_dir=tmp_path, full_repro_pack=True)
    assert not list(tmp_path.iterdir())


def test_full_pack_for_single_archive_preserves_unspecified_split_and_protects_inputs(archived_batch, tmp_path):
    archive, refs = archived_batch
    out = tmp_path / "score"
    pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    assert {p.name for p in out.iterdir()} == PAPER_FILES
    result = pack.build_repro_pack(output_dir=out, llm_archive=[archive], annotations_path=refs, full_repro_pack=True)
    assert set(result["artifacts"]) == FULL_FILES
    assert {s["split"] for s in _jsonl(out / "scenario_manifest.jsonl")} == {"unspecified"}
    assert {r["source_archive_sha256"] for r in _jsonl(out / "run_index.jsonl")} == {_sha(archive)}

    # Input guarding covers the five additional output filenames too.
    alias = out / "run_index.jsonl"
    alias.unlink()
    alias.symlink_to(archive)
    original = _sha(archive)
    with pytest.raises(ValueError, match="冲突"):
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs, full_repro_pack=True)
    assert _sha(archive) == original


def test_merged_full_pack_rescores_dev_offline_with_verifiable_hashes(archived_batch, tmp_path, monkeypatch):
    archive, refs = archived_batch
    data = json.loads(archive.read_bytes())
    scenario_ids = sorted(data["matrices"])
    paths, expected_sources = [], {}
    for index, ids in enumerate([scenario_ids[::2], scenario_ids[1::2]]):
        path = tmp_path / f"batch {index}.json"
        selected_matrices = {sid: data["matrices"][sid] for sid in ids}
        for matrix in selected_matrices.values():
            matrix["trajectories"]["B3"]["raw_http_body"] = "PRIVATE-HTTP-BODY"
        payload = {
            **data, "scenario_count": len(ids), "matrices": selected_matrices,
            "dataset": {**data["dataset"], "split_filter": "dev", "selected_scenario_count": len(ids)},
            "scenarios": [s for s in data["scenarios"] if s["scenario_id"] in ids],
            "api_key": "PRIVATE-API-CREDENTIAL",
            "suite_metrics": {**data["suite_metrics"], "body": "PRIVATE-HTTP-BODY"},
        }
        path.write_text(json.dumps(payload))
        paths.append(path)
        expected_sources.update({sid: _sha(path) for sid in ids})

    def forbidden(*args, **kwargs):
        pytest.fail("Archive pack contacted a provider or regenerated a matrix")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(evaluation, "evaluate_ablation_matrix", forbidden)
    out = tmp_path / "first"
    args = [
        "pack", "--llm-archive", str(paths[0]), "--llm-archive", str(paths[1]), "--annotations", str(refs),
        "--include-evidence-ablation", "--full-repro-pack", "--output-dir", str(out),
    ]
    monkeypatch.setattr(sys, "argv", args)
    assert pack.main() == 0
    assert {p.name for p in out.iterdir()} == FULL_FILES
    config = json.loads((out / "experiment_config.json").read_bytes())
    stats = json.loads((out / "statistics_summary.json").read_bytes())
    prov = stats["provenance"]
    dataset = json.loads((out / "dataset_manifest.json").read_bytes())
    assert dataset["dev_scenario_count"] == dataset["temporal_audit_summary"]["passed_scenarios"] == len(scenario_ids)
    assert dataset["test_scenario_count"] == dataset["unspecified_scenario_count"] == 0
    assert config["execution_source"] == "injected_transport" and config["execution_mode"] == "llm"
    assert config["annotations_sha256"] == _sha(refs) and config["scored_annotations_sha256"] == prov["scored_annotations_sha256"]
    assert config["include_evidence_ablation"] and prov["evidence_ablation"]["derived_scenarios"] == len(scenario_ids)
    assert [a["results_sha256"] for a in config["source_archives"]] == [_sha(p) for p in paths]
    expected_hashes = {
        "dataset_manifest_sha256": "dataset_manifest.json", "scenario_manifest_sha256": "scenario_manifest.jsonl",
        "run_index_sha256": "run_index.jsonl", "experiment_config_sha256": "experiment_config.json",
        "scores_csv_sha256": "scores.csv", "latex_table_sha256": "ablation_table.tex",
        "error_analysis_csv_sha256": "error_analysis.csv",
    }
    for key, name in expected_hashes.items():
        assert prov[key] == _sha(out / name)
    assert dataset["scenario_manifest_sha256"] == prov["scenario_manifest_sha256"]
    for key in ("dataset_manifest_sha256", "scenario_manifest_sha256", "run_index_sha256"):
        assert config[key] == prov[key]
    scenarios = _jsonl(out / "scenario_manifest.jsonl")
    runs = _jsonl(out / "run_index.jsonl")
    assert [s["scenario_id"] for s in scenarios] == [r["scenario_id"] for r in runs] == scenario_ids
    for s, r in zip(scenarios, runs):
        sid = s["scenario_id"]
        matrix = data["matrices"][sid]
        material = material_from_frozen(ResearchCase.model_validate(matrix["frozen_case"]))
        assert s["blind_material_sha256"] == material["input_sha256"]
        assert s["frozen_input_sha256"] == matrix["frozen_input_sha256"]
        assert s["split"] == r["split"] == "dev" and r["source_archive_sha256"] == expected_sources[sid]
        b3 = matrix["trajectories"]["B3"]
        assert r["b3_llm_calls"] == b3["llm_calls"] and r["b3_retry_count"] == b3["retry_count"]
        assert r["b3_error_code"] == b3["error_code"] and r["temporal_audit_passed"] is True
        assert r["trajectory_statuses"] == {k: v["status"] for k, v in matrix["trajectories"].items()}
    contents = {p.name: p.read_text() for p in out.iterdir()}
    assert all("PRIVATE-" not in text and "test-credential" not in text for text in contents.values())
    md = contents["reproduce.md"]
    assert all(_sha(out / name) in md for name in FULL_FILES - {"reproduce.md"})
    assert all(_sha(path) in md for path in paths)
    replay = next(shlex.split(line) for line in md.splitlines() if "scripts/build_repro_pack.py" in line)
    assert replay.count("--llm-archive") == 2 and "--full-repro-pack" in replay and "--include-evidence-ablation" in replay
    # Exercise the actual command's argument list, including shell-quoted archive filenames.
    replay[replay.index("--output-dir") + 1] = str(tmp_path / "replay")
    monkeypatch.setenv("SOURCE_DATE_EPOCH", replay[1].split("=", 1)[1])
    monkeypatch.setattr(sys, "argv", replay[3:])
    assert pack.main() == 0
    assert {p.name: p.read_text() for p in (tmp_path / "replay").iterdir()} == contents


@pytest.mark.parametrize("existing", [False, True])
def test_interrupted_pack_publication_restores_existing_outputs(archived_batch, tmp_path, monkeypatch, existing):
    archive, refs = archived_batch
    out = tmp_path / "score"
    if existing:
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    previous = {p.name: p.read_bytes() for p in out.iterdir()} if existing else {}
    replace = Path.replace

    def interrupt(source, target):
        if target == out / "statistics_summary.json":
            raise OSError("simulated publication interruption")
        return replace(source, target)

    monkeypatch.setattr(Path, "replace", interrupt)
    with pytest.raises(OSError, match="simulated publication"):
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs, full_repro_pack=True)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == previous
