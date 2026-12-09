from copy import deepcopy
import json
import sys

import httpx
import pytest

from mdt_demo.research.archived_scoring import derive_evidence_ablation_row
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest
from mdt_demo.research.llm_benchmark import evaluate_llm_ablation_matrix
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
from scripts import build_repro_pack as pack
from test_research_provider import config, context, output, response, settings


@pytest.mark.parametrize("error_kind", ["invalid_role_or_evidence", "unsupported_claim"])
def test_candidate_log_records_only_sanitized_attempt_one_after_recovery(error_kind):
    rejected = output(summary="private attempt one narrative", decision="DEFER_DECISION",
                      confidence="low", missing_information=["histology_complete", "private missing field text"])
    if error_kind == "invalid_role_or_evidence":
        rejected["evidence_ids"].append("UNKNOWN:imaging_complete")
    else:
        rejected["claims"].append({"fact_key": "imaging_complete", "value": 1, "evidence_id": "E001:imaging_complete"})
        rejected["claims"].append({"fact_key": "imaging_complete", "value": "private proposed claim value",
                                   "evidence_id": "E001:imaging_complete"})
    recovered = output(summary="private attempt two narrative")
    replies = iter([rejected, recovered])

    with settings(lambda _: response(next(replies))).make_generator() as llm:
        assert llm.candidate_log is None
        llm.candidate_log = []
        llm.attempt_log = []
        assert llm(context())["model_info"]["attempts"] == 2
        assert [attempt["error_kind"] for attempt in llm.attempt_log] == [error_kind, None]
        assert llm.candidate_log == [{
            "schema_valid": True,
            "evidence_valid": False,
            "agent_id_matched": True,
            "decision": "DEFER_DECISION",
            "confidence": "low",
            "evidence_ids": rejected["evidence_ids"],
            "valid_evidence_ids": ["E001:imaging_complete"],
            "invalid_evidence_ids": ["UNKNOWN:imaging_complete"] if error_kind == "invalid_role_or_evidence" else [],
            "candidate_claim_count": len(rejected["claims"]),
            "valid_claim_count": 1,
            "unsupported_claim_keys": ["imaging_complete"] * 2 if error_kind == "unsupported_claim" else [],
            "missing_information": ["histology_complete"],
            "error_kind": error_kind,
            "finish_reason": "stop",
        }]
        assert "private" not in json.dumps(llm.candidate_log)


def test_candidate_log_excludes_http_body_and_keeps_first_transport_error():
    replies = iter([httpx.Response(503, text="private upstream body"), response()])
    with settings(lambda _: next(replies)).make_generator() as llm:
        llm.candidate_log = []
        assert llm(context())["model_info"]["attempts"] == 2
        candidate, = llm.candidate_log
        assert candidate["error_kind"] == "http_server_error"
        assert candidate["finish_reason"] is None
        assert candidate["schema_valid"] is candidate["evidence_valid"] is False
        assert candidate["decision"] is None
        assert "private upstream body" not in json.dumps(candidate)


def test_candidate_log_rejects_free_text_and_bounds_identifiers():
    fixture_key = config()["api_key"]
    ids = ["E001:imaging_complete", "private narrative evidence", "x" * 121, f"UNKNOWN:{fixture_key}"]
    ids.extend(f"UNKNOWN:{i}" for i in range(100))
    fields = ["private required field text", "x" * 81]
    fields.extend(f"field_{i}" for i in range(100))
    invalid = output(evidence_ids=ids, missing_information=fields,
                     claims=[{"fact_key": "private fact key text", "value": "private proposed claim value",
                              "evidence_id": "E001:imaging_complete"}, "private malformed claim"])
    replies = iter([invalid, output()])
    with settings(lambda _: response(next(replies))).make_generator() as llm:
        llm.candidate_log = []
        llm(context())
        candidate, = llm.candidate_log
        assert len(candidate["evidence_ids"]) <= 80
        assert len(candidate["missing_information"]) <= 80
        assert candidate["valid_evidence_ids"] == ["E001:imaging_complete"]
        assert all(len(eid) <= 120 for eid in candidate["evidence_ids"])
        assert all(len(field) <= 80 for field in candidate["missing_information"])
        assert candidate["unsupported_claim_keys"] == ["<invalid_fact_key>", "<invalid_claim>"]
        assert "private" not in json.dumps(candidate)
        assert fixture_key not in json.dumps(candidate)


def _evaluate_matrix(case, trigger, handler):
    return evaluate_llm_ablation_matrix(case, trigger, lambda: settings(handler).make_generator())


def _request_context(request):
    messages = json.loads(request.content)["messages"]
    return json.loads(messages[1]["content"]), len(messages) > 2


def _opinion_for(ctx, decision, *, confidence="high", invalid=False):
    ref = ctx["evidence_registry"][-1]
    ids = [ref["evidence_id"]]
    if invalid:
        ids.append("UNKNOWN:imaging_complete")
    return output(agent_id=ctx["agent_id"], decision=decision, confidence=confidence,
                  evidence_ids=ids, claims=[{key: ref[key] for key in ("evidence_id", "fact_key", "value")}])


def test_matrix_aligns_candidates_for_general_reviewer_and_discussion_calls():
    case = next(case for case in seed_cases() if case.case_id == "LUNG-SYN-003")

    def handle(request):
        ctx, retry = _request_context(request)
        invalid = ctx["phase"] == "initial" and not retry
        opinion = _opinion_for(ctx, "READY_FOR_REVIEW", confidence="low" if invalid else "high", invalid=invalid)
        if invalid and ctx["agent_id"] == "general_reviewer":
            opinion["agent_id"] = "oncology"
        return response(opinion)

    matrix = _evaluate_matrix(case, "E004", handle)
    b0, b3 = (matrix["trajectories"][key] for key in ("B0", "B3"))
    assert b0["selected_agents"] == ["general_reviewer"]
    assert b3["discussion_rounds"] == 1
    for trace in (b0, b3):
        assert trace["conflict_fact_keys"] == ["progression_confirmed", "source_fact_conflict"]
        assert trace["cited_evidence_ids"] == sorted({
            eid for opinion in trace["report"]["final_opinions"] for eid in opinion["evidence_ids"]
        })
        assert "UNKNOWN:imaging_complete" not in trace["cited_evidence_ids"]
        for call in trace["model_calls"]:
            candidate = call["first_attempt_candidate"]
            is_initial = call["phase"] == "initial"
            role_matches = trace is not b0
            assert len(call["http_attempts"]) == (2 if is_initial else 1)
            assert candidate["schema_valid"] is candidate["agent_id_matched"] is role_matches
            assert candidate["evidence_valid"] == (not is_initial)
            assert candidate["confidence"] == ("low" if is_initial else "high")
            assert candidate["error_kind"] == call["http_attempts"][0]["error_kind"]
            assert candidate["valid_evidence_ids"] == [call["input"]["evidence_registry"][-1]["evidence_id"]]
            assert "summary" not in candidate

    a5 = derive_evidence_ablation_row(matrix)
    assert a5["status"] == "derived"
    assert a5["pre_gate_decision"] == "READY_FOR_REVIEW"
    assert a5["final_decision"] == "DEFER_DECISION"
    assert a5["conflict_fact_keys"] == b3["conflict_fact_keys"]


@pytest.fixture(params=[True, False], ids=["retry_recovers", "retry_fails"])
def divergence_matrix(request):
    case = next(case for case in seed_cases() if case.case_id == "LUNG-SYN-001")
    trigger = "E003"
    recovers = request.param

    def handle(request):
        ctx, retry = _request_context(request)
        decision = "DEFER_DECISION" if recovers and not retry else "READY_FOR_REVIEW"
        return response(_opinion_for(ctx, decision, invalid=not (retry and recovers)))

    matrix = _evaluate_matrix(case, trigger, handle)
    frozen = freeze_context(case, trigger).model_dump(mode="json")
    matrix.update(frozen_case=frozen, frozen_input_sha256=digest(frozen), case_family_id=case.case_id)
    return matrix, review_material(case, trigger), recovers


def test_a5_derives_divergence_from_rejected_candidates_and_handles_legacy(divergence_matrix):
    matrix, _, recovers = divergence_matrix
    b3 = matrix["trajectories"]["B3"]
    assert b3["status"] == ("completed" if recovers else "failed")
    assert all(call["first_attempt_candidate"]["invalid_evidence_ids"] for call in b3["model_calls"])
    row = derive_evidence_ablation_row(matrix)
    assert row["status"] == "derived"
    assert row["b3_decision"] == ("READY_FOR_REVIEW" if recovers else "DEFER_DECISION")
    assert row["final_decision"] == ("DEFER_DECISION" if recovers else "READY_FOR_REVIEW")
    assert row["decision_diverged"] is True

    legacy = deepcopy(matrix)
    for call in legacy["trajectories"]["B3"]["model_calls"]:
        del call["first_attempt_candidate"]
    assert derive_evidence_ablation_row(legacy)["status"] == "not_applicable"
    assert derive_evidence_ablation_row({})["status"] == "not_applicable"


def test_repro_pack_uses_optional_offline_ablation_without_extra_artifacts(divergence_matrix, tmp_path, monkeypatch):
    matrix, material, _ = divergence_matrix
    sid = material["scenario_id"]
    archive = {
        "protocol_version": "llm-paired-batch-v2", "execution_mode": "llm",
        "execution_source": "injected_transport", "batch_status": "completed_with_failures",
        "scenario_count": 1, "dataset": {"source": "seed"}, "matrices": {sid: matrix},
    }
    archive_path = tmp_path / "archive.json"
    annotations_path = tmp_path / "annotations.jsonl"
    annotations_path.write_text(json.dumps({
        "scenario_id": sid, "input_sha256": material["input_sha256"],
        "expected_decision": "READY_FOR_REVIEW", "required_agents": ["oncology"],
    }) + "\n")

    def forbidden(*args, **kwargs):
        pytest.fail("Archived A5 replay must run without constructing a model client")

    monkeypatch.setattr(RunLLM, "__init__", forbidden)
    artifacts = {"scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json"}

    def export(name, **flags):
        folder = tmp_path / name
        original = archive_path.read_bytes()
        summary = pack.build_repro_pack(output_dir=folder, llm_archive=archive_path,
                                        annotations_path=annotations_path, **flags)
        assert archive_path.read_bytes() == original
        assert set(summary["artifacts"]) == {file.name for file in folder.iterdir()} == artifacts
        return json.loads((folder / "statistics_summary.json").read_bytes())

    def has_a5_contrast(stats):
        return any(contrast["contrast_id"] == "B3_vs_A5" for contrast in stats["paired_statistics"]["contrasts"])

    archive_path.write_text(json.dumps(archive))
    default = export("default")
    assert "evidence_ablation" not in default["provenance"]
    assert not has_a5_contrast(default)

    enabled = export("enabled", include_evidence_ablation=True)
    ablation = enabled["provenance"]["evidence_ablation"]
    assert ablation["status"] == "derived"
    assert ablation["derived_scenarios"] == ablation["decision_divergences"] == 1
    assert has_a5_contrast(enabled)
    for filename in artifacts - {"statistics_summary.json"}:
        assert (tmp_path / "default" / filename).read_bytes() == (tmp_path / "enabled" / filename).read_bytes()

    cli_output = tmp_path / "cli"
    monkeypatch.setattr(sys, "argv", ["pack", "--llm-archive", str(archive_path), "--annotations", str(annotations_path),
                                      "--output-dir", str(cli_output), "--include-evidence-ablation"])
    assert pack.main() == 0
    assert {file.name for file in cli_output.iterdir()} == artifacts
    assert json.loads((cli_output / "statistics_summary.json").read_bytes()) == enabled

    for call in matrix["trajectories"]["B3"]["model_calls"]:
        del call["first_attempt_candidate"]
    archive_path.write_text(json.dumps(archive))
    legacy = export("legacy", include_evidence_ablation=True)
    assert legacy["provenance"]["evidence_ablation"]["status"] == "not_applicable"
    assert not has_a5_contrast(legacy)
