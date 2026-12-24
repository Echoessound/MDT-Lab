from copy import deepcopy
import hashlib
import json

import pytest

from mdt_demo.research.archived_scoring import derive_evidence_ablation_row, score_llm_archive
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest, load_cases
from mdt_demo.research.llm_benchmark import aggregate_usage_meters, evaluate_llm_ablation_matrix
from mdt_demo.research.provider import RunLLM
from test_research_plan_milestones import _make_llm_config, _public_resolver, _smart_llm_transport


@pytest.fixture(scope="module")
def shards():
    cases, dataset = load_cases("seed", None, 2)
    batches, references = [], []
    for case, trigger in ((cases[0], "E002"), (cases[1], "E003"), (cases[0], "E003")):
        matrix = evaluate_llm_ablation_matrix(case, trigger, lambda: RunLLM(
            _make_llm_config(), transport=_smart_llm_transport(), resolver=_public_resolver,
        ))
        frozen = freeze_context(case, trigger).model_dump(mode="json")
        matrix.update(frozen_case=frozen, frozen_input_sha256=digest(frozen), case_family_id=case.case_id)
        material = review_material(case, trigger)
        sid = material["scenario_id"]
        references.append({"scenario_id": sid, "input_sha256": material["input_sha256"],
                           "expected_decision": "READY_FOR_REVIEW", "required_agents": ["oncology"]})
        batches.append({
            "protocol_version": "llm-paired-batch-v2", "execution_mode": "llm", "execution_source": "injected_transport",
            "model": "fixture-model", "repeat_index": 1, "max_output_tokens_per_request": 600,
            "batch_status": "completed", "scenario_count": 1, "suite_metrics": matrix["suite_metrics"],
            "dataset": {**dataset, "split_filter": "dev", "scenario_filter": [sid], "selected_scenario_count": 1},
            "scenarios": [{"scenario_id": sid, "split": "dev"}], "matrices": {sid: matrix},
        })
    return batches, references


def write_sources(tmp_path, batches, references):
    paths = []
    for index, batch in enumerate(batches):
        path = tmp_path / f"shard-{index}.json"
        path.write_text(json.dumps(batch))
        paths.append(path)
    refs = tmp_path / "refs.jsonl"
    refs.write_text("".join(json.dumps(row) + "\n" for row in references))
    return paths, refs


def test_merged_scores_match_unified_archive_and_multi_family_a5(shards, tmp_path):
    batches, references = shards
    batches = deepcopy(batches[:2])
    batches[1]["batch_status"] = "completed_with_failures"
    batches[0]["suite_metrics"].update(prompt_tokens=None, raw_response="private-payload")
    batches[1]["dataset"]["api_key"] = "secret-config"
    batches[0]["role_models"] = {"oncology": {"model": "fixture-model", "api_key": "secret-config"}}
    batches[1]["role_models"] = {"oncology": {"model": "fixture-model"}}
    paths, refs = write_sources(tmp_path, batches, references)
    out = tmp_path / "merged"
    summary = score_llm_archive(paths, refs, out, include_evidence_ablation=True)
    assert summary["family_count"] == summary["scenario_count"] == 2
    stats = json.loads((out / "statistics_summary.json").read_bytes())
    prov = stats["provenance"]
    assert prov["merged_archive_count"] == 2
    hashes = [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]
    assert [entry["results_sha256"] for entry in prov["archives"]] == hashes
    assert [entry["scenario_ids"] for entry in prov["archives"]] == [list(b["matrices"]) for b in batches]
    assert prov["results_sha256"] == digest(hashes)
    assert prov["archive"]["batch_status"] == "completed_with_failures"
    assert prov["archive"]["scenario_count"] == 2
    meters = [b["suite_metrics"] for b in batches]
    assert prov["archive"]["suite_metrics"] == {
        **aggregate_usage_meters(meters), "wall_clock_ms": round(sum(m["wall_clock_ms"] for m in meters), 2),
    }
    assert prov["evidence_ablation"]["derived_scenarios"] == 2
    contrast = next(c for c in stats["paired_statistics"]["contrasts"] if c["contrast_id"] == "B3_vs_A5")
    assert contrast["eligible_family_count"] == contrast["paired_scenarios"] == 2
    assert contrast["ci_low"] == contrast["ci_high"] == 0
    assert "private-payload" not in json.dumps(prov)
    assert "secret-config" not in json.dumps(prov)

    merged_matrices = {sid: matrix for b in batches for sid, matrix in b["matrices"].items()}
    unified = {**batches[0], "scenario_count": 2, "matrices": merged_matrices,
               "scenarios": [row for b in batches for row in b["scenarios"]],
               "dataset": {**batches[0]["dataset"], "selected_scenario_count": 2,
                           "scenario_filter": list(merged_matrices)}}
    unified_path = tmp_path / "unified.json"
    unified_path.write_text(json.dumps(unified))
    export = tmp_path / "unified"
    score_llm_archive(unified_path, refs, export, include_evidence_ablation=True)
    for name in ("scores.csv", "ablation_table.tex", "error_analysis.csv"):
        assert (export / name).read_bytes() == (out / name).read_bytes()
    assert stats["paired_statistics"] == json.loads((export / "statistics_summary.json").read_bytes())["paired_statistics"]


@pytest.mark.parametrize(("field", "new_value"), [
    ("execution_source", "provider_http"), ("model", "another-model"), ("repeat_index", 2),
    ("max_output_tokens_per_request", 700), ("rule_hints_mode", "off"), ("interleave_methods", True),
    ("role_models", {"oncology": {"model": "another-model"}}),
])
def test_merge_rejects_different_conditions(shards, tmp_path, field, new_value):
    batches, references = shards
    batches = deepcopy(batches[:2])
    batches[1][field] = new_value
    if field == "execution_source":
        next(iter(batches[1]["matrices"].values()))["execution_source"] = new_value
    paths, refs = write_sources(tmp_path, batches, references)
    with pytest.raises(ValueError, match="不一致"):
        score_llm_archive(paths, refs, tmp_path / "invalid")
    assert not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("split_location", ["dataset", "scenarios", "matrix"])
@pytest.mark.parametrize("enable_a5", [True, False])
def test_holdout_label_rejected_at_every_level(shards, tmp_path, split_location, enable_a5):
    batches, references = shards
    batches = deepcopy(batches[:2])
    if split_location == "dataset":
        batches[1]["dataset"]["split_filter"] = "test"
    elif split_location == "scenarios":
        batches[1]["scenarios"][0]["split"] = "test"
    else:
        next(iter(batches[1]["matrices"].values()))["split"] = "test"
    paths, refs = write_sources(tmp_path, batches, references)
    for archives in (paths, paths[1]):
        with pytest.raises(ValueError, match="test|dev"):
            score_llm_archive(archives, refs, tmp_path / "invalid", include_evidence_ablation=enable_a5)
    assert not (tmp_path / "invalid").exists()


def test_merge_rejects_duplicate_ids_manifest_families_and_conflicting_revisions(shards, tmp_path):
    batches, references = shards
    pair = deepcopy([batches[0], batches[2]])
    paths, refs = write_sources(tmp_path, pair, references)
    out = tmp_path / "invalid"
    with pytest.raises(ValueError, match="重复"):
        score_llm_archive([paths[0], paths[0]], refs, out)
    for i, batch in enumerate(pair):
        batch["dataset"].update(source="frozen_cohort", dataset_manifest_sha256=str(i) * 64)
    paths, _ = write_sources(tmp_path, pair, references)
    with pytest.raises(ValueError, match="清单不一致"):
        score_llm_archive(paths, refs, out)
    pair[1]["dataset"]["dataset_manifest_sha256"] = pair[0]["dataset"]["dataset_manifest_sha256"]
    later = next(iter(pair[1]["matrices"].values()))
    family = later["case_family_id"]
    later["case_family_id"] += "-other"
    paths, _ = write_sources(tmp_path, pair, references)
    with pytest.raises(ValueError, match="病例族"):
        score_llm_archive(paths, refs, out)
    later["case_family_id"] = family
    later["frozen_case"]["current_question"] += " changed"
    later["frozen_input_sha256"] = digest(later["frozen_case"])
    paths, _ = write_sources(tmp_path, pair, references)
    with pytest.raises(ValueError, match="同一病例版本"):
        score_llm_archive(paths, refs, out)
    assert not out.exists()


def test_merge_filtered_v1_with_embedded_v2_and_reject_missing_a5_routing(shards, tmp_path):
    batches, references = shards
    pair = deepcopy([batches[0], batches[2]])
    pair[0]["protocol_version"] = "llm-paired-batch-v1"
    del next(iter(pair[0]["matrices"].values()))["frozen_case"]
    paths, refs = write_sources(tmp_path, pair, references)
    summary = score_llm_archive(paths, refs, tmp_path / "scores")
    assert summary["scenario_count"] == 2
    assert summary["family_count"] == 1
    matrix = next(iter(pair[1]["matrices"].values()))
    b3 = matrix["trajectories"]["B3"]
    b3.pop("selected_agents", None)
    b3["report"]["routing"] = None
    row = derive_evidence_ablation_row(matrix)
    assert row["status"] == "not_applicable" and row["reason"] == "missing_archived_call_context"
