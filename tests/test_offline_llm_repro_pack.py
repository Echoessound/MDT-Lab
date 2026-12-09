import csv
import hashlib
import json
import socket
import sys

import pytest

from mdt_demo.api_schemas import APIError
from mdt_demo.research import evaluation
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.experiments import digest, load_cases
from mdt_demo.research.provider import RunLLM
from scripts import build_repro_pack as pack, run_llm_benchmark as batch
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


@pytest.fixture
def archived_batch(tmp_path, monkeypatch):
    case = load_cases("seed", None, 1)[0][0]
    refs = []
    for event in case.timeline:
        material = review_material(case, event.event_id)
        refs.append({"scenario_id": material["scenario_id"], "input_sha256": material["input_sha256"],
                     "expected_decision": "NEED_MORE_INFORMATION", "required_agents": ["oncology"]})
    monkeypatch.setenv("MDT_LLM_API_KEY", "test-credential")
    monkeypatch.setattr(batch, "RunLLM", lambda cfg, **kwargs: RunLLM(
        cfg, resolver=_public_resolver, transport=_smart_llm_transport(), **kwargs
    ))
    run_args = ["benchmark", "--mode", "paired", "--source", "seed", "--max-cases", "1", "--triggers", "all",
                "--base-url", "https://example.com/v1", "--model", "injected-model",
                "--sleep-seconds", "0", "--output-dir", str(tmp_path)]
    monkeypatch.setattr(sys, "argv", [*run_args, "--max-trajectories", "2"])
    assert batch.main() == 3
    archive_path = tmp_path / "llm_paired_results.json"
    assert not archive_path.exists()
    monkeypatch.setattr(sys, "argv", [*run_args, "--resume"])
    assert batch.main() == 0
    references = tmp_path / "adjudication.jsonl"
    references.write_text("".join(json.dumps(item) + "\n" for item in refs))
    return archive_path, references


def test_offline_export_is_deterministic_and_uses_independent_references(archived_batch, tmp_path, monkeypatch):
    archive, refs = archived_batch

    def forbidden(*args, **kwargs):
        pytest.fail("Offline scoring must never execute a matrix or contact a model")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(evaluation, "evaluate_ablation_matrix", forbidden)
    monkeypatch.setattr(RunLLM, "__init__", forbidden)
    outputs = []
    for name in ("first", "second"):
        out = tmp_path / name
        monkeypatch.setattr(sys, "argv", ["pack", "--llm-archive", str(archive), "--annotations", str(refs),
                                         "--output-dir", str(out)])
        assert pack.main() == 0
        outputs.append({p.name: p.read_bytes() for p in out.iterdir()})
    assert outputs[0] == outputs[1]
    assert outputs[0].keys() == {"scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json"}
    stats = json.loads(outputs[0]["statistics_summary.json"])
    assert stats["execution_mode"] == "llm" and stats["execution_source"] == "injected_transport"
    assert stats["family_count"] == 1 and stats["scenario_count"] == stats["annotated_scenario_count"] == 6
    methods = {m["method_id"]: m for m in stats["methods"]}
    assert set(methods) == {"B0", "B1", "B2", "B3", "A1", "A3", "A4"}
    assert methods["B0"]["specialist_recall"] is None
    a2 = next(x for x in stats["paired_statistics"]["contrasts"] if x["contrast_id"] == "B3_vs_A2")
    assert a2["status"] == "not_applicable" and a2["point_estimate"] is None
    prov = stats["provenance"]
    assert prov["results_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
    assert prov["annotations_sha256"] == hashlib.sha256(refs.read_bytes()).hexdigest()
    assert prov["archive"]["prompt_version"] == json.loads(archive.read_bytes())["prompt_version"] and prov["archive"]["model"] == "injected-model"
    with (tmp_path / "first" / "scores.csv").open(newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 42 and all(row["expected_decision"] == "NEED_MORE_INFORMATION" for row in rows)


def test_archived_inputs_and_reference_must_match_before_export(archived_batch, tmp_path):
    archive, refs = archived_batch
    out = tmp_path / "scores"
    data = json.loads(archive.read_bytes())
    ref = json.loads(refs.read_text().splitlines()[0])
    refs.write_text(json.dumps({**ref, "input_sha256": "0" * 64}) + "\n")
    with pytest.raises(APIError) as exc:
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    assert exc.value.code == "ANNOTATION_INPUT_MISMATCH"
    refs.write_text(json.dumps(ref) + "\n")
    matrix = next(iter(data["matrices"].values()))
    matrix["frozen_case"]["current_question"] += " changed"
    matrix["frozen_input_sha256"] = digest(matrix["frozen_case"])
    archive.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="同一病例版本"):
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    assert not out.exists()


def test_legacy_seed_archive_reconstructed_without_inventing_execution_source(archived_batch, tmp_path):
    archive, refs = archived_batch
    data = json.loads(archive.read_bytes())
    data["protocol_version"] = "llm-paired-batch-v1"
    for key in ("execution_mode", "execution_source", "batch_status"):
        data.pop(key)
    for matrix in data["matrices"].values():
        for key in ("frozen_case", "frozen_input_sha256", "case_family_id", "execution_source"):
            matrix.pop(key, None)
    archive.write_text(json.dumps(data))
    out = tmp_path / "scores"
    summary = pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    assert summary["execution_source"] == "unknown" and summary["scenario_count"] == 6
    data["dataset"]["dataset_version"] = "other-seed-version"
    archive.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="指纹与归档不符"):
        pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)


def test_archive_scoring_handles_legacy_attempts_without_finish_reason(archived_batch, tmp_path):
    archive, refs = archived_batch
    data = json.loads(archive.read_bytes())
    for matrix in data["matrices"].values():
        for traj in matrix["trajectories"].values():
            for mc in traj.get("model_calls", []):
                for att in mc.get("http_attempts", []):
                    att.pop("finish_reason", None)
                    att.pop("error_kind", None)
    archive.write_text(json.dumps(data))
    out = tmp_path / "legacy_attempts_scored"
    summary = pack.build_repro_pack(output_dir=out, llm_archive=archive, annotations_path=refs)
    assert summary["scenario_count"] == 6
    assert (out / "scores.csv").is_file()
    assert (out / "statistics_summary.json").is_file()
