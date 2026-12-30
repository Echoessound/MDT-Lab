"""Regression cases for current, corrected and incomplete records at a frozen cutoff."""

from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from mdt_demo.research.canonical_rules import derive_cutoff_readiness
from mdt_demo.research.datasets import prepare_import
from mdt_demo.research.engine import evidence_registry, freeze_context
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.service import ResearchService
from mdt_demo.research.workflow_designer import (
    build_semantic_version, evaluate_ablation_matrix, infer_semantic_completeness,
)


def case_with(*rows):
    data = seed_cases()[0].model_dump(mode="json")
    data["timeline"] = [
        {**data["timeline"][0], "event_id": f"E{i}", "occurred_at": f"2026-01-{day:02}",
         "event_type": kind, "facts": facts}
        for i, (day, kind, facts) in enumerate(rows, 1)
    ]
    return ResearchCase.model_validate(data)


def derive(case, trigger=None):
    frozen = freeze_context(case, trigger or case.timeline[-1].event_id)
    registry = {ref["evidence_id"]: ref for ref in evidence_registry(frozen)}
    result = {}
    for item in derive_cutoff_readiness(frozen):
        assert item["rule_id"] and item["inferred_value"] is True
        assert registry[item["source_evidence_id"]]["event_id"] == item["source_event_id"]
        assert item["fact_key"] not in result
        result[item["fact_key"]] = item["source_evidence_id"]
    return result


@pytest.mark.parametrize("value", ["unknown", "N/A", "待评估", "进展未确认", "疑似进展", "不能排除进展", "进展待排"])
def test_unresolved_followup_does_not_create_a_conclusion(value):
    case = case_with((1, "follow_up", {"progression_assessment": value}))
    assert not derive(case)


@pytest.mark.parametrize("value", [
    "未进展", "未见进展", "无进展", "无疾病证据或无进展证据", "No", "no_progression_recorded",
])
def test_explicit_negative_assessment_supports_followup_only(value):
    case = case_with((1, "follow_up", {"progression_status": value}))
    assert derive(case) == {"follow_up_complete": "E1:progression_status"}


@pytest.mark.parametrize("value", ["首次报告进展", "既往已报告进展，本次出现新部位", "progression", "Yes"])
def test_documented_progression_has_a_field_level_source(value):
    case = case_with((1, "progression", {"progression_status": value}))
    assert derive(case) == dict.fromkeys(("follow_up_complete", "progression_confirmed"), "E1:progression_status")


def test_followup_aliases_obey_date_conflicts_and_corrections():
    case = case_with(
        (1, "follow_up", {"progression_assessment": "首次报告进展"}),
        (2, "follow_up", {"progression_status": "no_progression_recorded"}),
        (2, "follow_up", {"progression_assessment": "首次报告进展"}),
        (2, "follow_up", {"progression_status": "no", "supersedes_event_id": "E3"}),
    )
    assert "progression_confirmed" in derive(case, "E1")
    assert derive(case, "E2") == {"follow_up_complete": "E2:progression_status"}
    assert not derive(case, "E3")
    assert "progression_confirmed" not in derive(case)


@pytest.mark.parametrize(("kind", "previous", "current", "key"), [
    ("imaging", {"image_quality": "充分"}, {"pet_completed": True}, "imaging_complete"),
    ("imaging", {"image_quality": "充分"}, {"image_quality": "不足"}, "imaging_complete"),
    ("follow_up", {"progression_assessment": "首次报告进展"}, {"assessment_received": True}, "follow_up_complete"),
    ("observation", {"pathologically_proven_nsclc": True, "clinical_stage_iib_or_iii": True},
     {"pet_completed": False}, "observation_reviewed"),
    ("procedure", {"procedure_type": "lobectomy"}, {"procedure_scheduled": True}, "procedure_record_complete"),
    ("treatment", {"radiotherapy_started": True}, {"regimen_drugs": "pending"}, "treatment_record_complete"),
    ("molecular_test", {"egfr_status": "negative"}, {"sample_received": True}, "molecular_complete"),
])
def test_older_support_cannot_complete_a_new_record(kind, previous, current, key):
    case = case_with((1, kind, previous), (2, kind, current), (3, kind, previous))
    assert key in derive(case, "E1")
    assert key not in derive(case, "E2")
    assert key in derive(case, "E3")
    assert key in infer_semantic_completeness(case, "E2")["post_inference_missing"]


def test_scan_read_and_later_followup_cannot_borrow_a_superseded_study():
    case = case_with(
        (1, "imaging", {"image_quality": "充分", "pathology_confirmed": True}),
        (2, "imaging", {"pet_completed": True}),
        (3, "follow_up", {"progression_status": "no_progression_recorded"}),
        (4, "imaging", {"radiology_impression": "no"}),
    )
    assert "imaging_complete" not in derive(case, "E3")
    assert derive(case)["imaging_complete"] == "E4:radiology_impression"
    for trigger in ("E2", "E3"):
        matrix = evaluate_ablation_matrix(case, trigger)
        assert matrix["protocol_version"] == "mock-matrix-v3"
        methods = {m["method_id"]: m for m in matrix["methods"]}
        assert methods["A2"]["final_decision"] == "NEED_MORE_INFORMATION"
        assert methods["A2"]["missing_count"] >= 1


@pytest.mark.parametrize("value", ["unknown", "待判读", "pending", "N/A", None])
def test_impression_placeholder_is_not_an_interpretation(value):
    assert not derive(case_with((1, "imaging", {"radiology_impression": value})))


def test_imaging_cites_the_supporting_field_including_on_persisted_extension():
    # Use a value from the shipped dated read. Never invent an imaging measurement.
    sample = Path(__file__).resolve().parents[1] / "data/acrin_6668/local_sample.json"
    source = prepare_import("research_json", sample.read_bytes(), max_cases=12)
    measured = next(event["facts"]["lung_suv_peak_assessment_2"]
                    for record in source.cases for event in record["timeline"]
                    if "lung_suv_peak_assessment_2" in event["facts"])
    fields = {"lung_suv_peak_assessment_1": None, "lung_suv_peak_assessment_2": measured}
    for extra, expected in [
        ({"pet_completed": True}, "lung_suv_peak_assessment_2"),
        ({"radiology_impression": "no"}, "radiology_impression"),
        ({"pet_completed": True, "lung_suv_peak_assessment_2_missing_reason": "撤回",
          "radiology_impression": "no"}, "radiology_impression"),
    ]:
        case = case_with((1, "imaging", {**fields, **extra}))
        assert derive(case) == {"imaging_complete": f"E1:{expected}"}
        enriched, _ = build_semantic_version(case, infer_semantic_completeness(case))
        assert enriched.timeline[-1].source_fields == {"imaging_complete": f"E1:{expected}"}
    assert not derive(case_with((1, "imaging", {**fields, "pet_completed": True,
                                              "pet_completed_missing_reason": "待复核"})))


def test_same_day_imaging_disagreement_has_no_technical_winner():
    case = case_with(
        (1, "imaging", {"image_quality": "不足"}),
        (1, "imaging", {"image_quality": "充分"}),
        (1, "imaging", {"image_quality": "充分", "supersedes_event_id": "E1"}),
    )
    assert not derive(case, "E2")
    assert derive(case)["imaging_complete"] == "E3:image_quality"


@pytest.mark.parametrize("stage", ["unknown", "1", 1, None])
def test_enrollment_requires_typed_fields_from_one_visible_observation(stage):
    facts = {"pathologically_proven_nsclc": True, "clinical_stage_iib_or_iii": stage}
    assert "observation_reviewed" not in derive(case_with((1, "observation", facts)))
    case = case_with((1, "observation", facts), (2, "observation", {"clinical_stage_iib_or_iii": True}))
    assert "observation_reviewed" not in derive(case)


@pytest.mark.parametrize(("rows", "missing", "expected"), [
    ([(1, "pathology", {"pathology_confirmed": True}), (2, "pathology", {"pathology_confirmed": False})],
     ["pathology_confirmed"], "NEED_MORE_INFORMATION"),
    ([(1, "pathology", {"pathology_confirmed": True}),
      (1, "pathology", {"pathology_confirmed": False, "supersedes_event_id": "E1"})],
     ["pathology_confirmed"], "NEED_MORE_INFORMATION"),
    ([(1, "pathology", {"pathology_confirmed": True}), (1, "pathology", {"pathology_confirmed": False})],
     ["pathology_confirmed"], "DEFER_DECISION"),
    ([(1, "pathology", {"histology": "LUAD"}), (2, "imaging", {"pet_completed": True})],
     ["imaging_complete", "pathology_confirmed"], "NEED_MORE_INFORMATION"),
    ([(1, "pathology", {"histology": "LUAD"}), (2, "imaging", {"image_quality": "充分"})],
     ["imaging_complete", "pathology_confirmed"], "READY_FOR_REVIEW"),
    ([(1, "pathology", {"histology": "LUAD"}), (2, "observation", {"pet_completed": False})],
     ["observation_reviewed"], "NEED_MORE_INFORMATION"),
])
def test_custom_review_matches_the_same_cutoff_and_requires_every_missing_item(
        tmp_path, monkeypatch, rows, missing, expected):
    case = case_with(*rows, (3, "pathology", {"pathology_confirmed": True}))
    comp = infer_semantic_completeness(case, "E2")
    with closing(ResearchService(tmp_path, event_delay=0)) as service:
        monkeypatch.setattr(service.store, "case", Mock(return_value=case.model_dump(mode="json")))
        studio = service.orchestration
        ctx = studio._prepare_case_context(case.case_id, 1, "E2")
        agent = next(a for a in studio.list_agents() if a["role_tag"] != "chair")
        out = studio.trial_agent(agent["id"], {"case_id": case.case_id, "case_version": 1,
                                               "trigger_event_id": "E2", "mode": "mock", "prompt": "核对"})
    assert ctx["strict_missing"] == missing == comp["strict_missing"]
    assert ctx["derived_readiness"] == comp["semantic_inferred"]
    assert f"派生后仍缺={comp['post_inference_missing']}" in out["prompt_rendered"]
    assert "E3" not in str(ctx) and "E3" not in out["prompt_rendered"]
    assert expected in out["output_text"]
    for item in ctx["derived_readiness"]:
        assert item["source_evidence_id"] in out["prompt_rendered"]
        assert item["rule_id"] in out["prompt_rendered"]


def test_persisted_marker_expires_on_new_scan_without_losing_old_evidence():
    from mdt_demo.research.engine import current_fact_evidence_ids, execute
    from mdt_demo.research.schemas import RunRequest

    case = case_with(
        (1, "imaging", {"image_quality": "充分", "pathology_confirmed": True}),
        (2, "follow_up", {"progression_status": "no"}),
        (3, "imaging", {"pet_completed": True}),
    )
    enriched, extension_id = build_semantic_version(case, infer_semantic_completeness(case, "E1"))
    marker = f"{extension_id}:imaging_complete"
    assert marker in current_fact_evidence_ids(freeze_context(enriched, "E2"))
    frozen = freeze_context(enriched, "E3")
    assert marker not in current_fact_evidence_ids(frozen)
    assert marker in {ref["evidence_id"] for ref in evidence_registry(frozen)}
    assert infer_semantic_completeness(enriched, "E3")["post_inference_missing"] == ["imaging_complete"]
    request = RunRequest(case_id=enriched.case_id, case_version=enriched.version, trigger_event_id="E3")
    report = execute(enriched, request, "test", lambda *args: None, lambda: False)
    assert report["final_decision"] == "NEED_MORE_INFORMATION"
    assert report["safety"]["missing_information"] == ["imaging_complete"]
    assert marker in current_fact_evidence_ids(freeze_context(enriched, extension_id))


def test_a2_record_scope_scoring_is_versioned_and_never_combined():
    import csv
    import io

    from mdt_demo.research.evaluation import evaluate_library

    case = case_with(
        (1, "imaging", {"image_quality": "充分", "pathology_confirmed": True}),
        (2, "imaging", {"pet_completed": True}),
    )
    sid = f"{case.case_id}:v1:E2"
    versions = {}
    for replay, protocol, expected, missing in [
        (False, "mock-matrix-v3", "NEED_MORE_INFORMATION", '["imaging_complete"]'),
        (True, "mock-matrix-v2", "READY_FOR_REVIEW", "[]"),
    ]:
        matrix = evaluate_ablation_matrix(case, "E2", replay_baseline=replay)
        assert matrix["protocol_version"] == protocol
        versions[protocol] = matrix
        result = evaluate_library([case], trigger_scope="archived", matrices={sid: matrix})
        row, = [r for r in csv.DictReader(io.StringIO(result["scores_csv"])) if r["method_id"] == "A2"]
        assert row["final_decision"] == expected
        assert row["rule_missing_fields"] == missing
        assert row["matrix_protocol_version"] == protocol
    with pytest.raises(ValueError, match="分别评分"):
        evaluate_library([case], matrices={
            f"{case.case_id}:v1:E1": evaluate_ablation_matrix(case, "E1"),
            sid: versions["mock-matrix-v2"],
        })


def test_followup_retains_the_interval_and_does_not_backdate_a_new_read():
    case = case_with(
        (1, "imaging", {"radiology_impression": "no"}),
        (9, "follow_up", {"progression_status": "no_progression_recorded"}),
        (10, "imaging", {"image_quality": "充分"}),
    )
    comp = infer_semantic_completeness(case, "E2")
    image, = [item for item in comp["semantic_inferred"] if item["fact_key"] == "imaging_complete"]
    assert image["source_age_days"] == 8 and image["source_event_id"] == "E1"
    assert "8 天" in image["reason"] and "人工核对" in image["reason"]
    enriched, extension = build_semantic_version(case, comp)
    frozen = freeze_context(enriched, extension)
    assert "距截点 8 天" in frozen.timeline[-1].time_note and "E3" not in frozen.timeline[-1].time_note


def test_correction_invalidates_persisted_source_but_not_a_later_explicit_fact():
    from mdt_demo.research.engine import current_fact_evidence_ids

    case = case_with(
        (1, "imaging", {"image_quality": "充分"}),
        (2, "observation", {"supersedes_event_id": "E1", "record_note": "撤回"}),
        (3, "imaging", {"imaging_complete": True}),
    )
    enriched, extension = build_semantic_version(case, infer_semantic_completeness(case, "E1"))
    marker = f"{extension}:imaging_complete"
    assert marker in current_fact_evidence_ids(freeze_context(enriched, extension))
    assert marker not in current_fact_evidence_ids(freeze_context(enriched, "E2"))
    assert "E3:imaging_complete" in current_fact_evidence_ids(freeze_context(enriched, "E3"))


def test_new_pathology_receipt_does_not_reuse_old_histology():
    case = case_with(
        (1, "observation", {"pathologically_proven_nsclc": True}),
        (2, "pathology", {"histology": "LUAD"}),
        (3, "pathology", {"received": True}),
    )
    assert derive(case, "E2")["pathology_confirmed"] == "E2:histology"
    assert not derive(case)


def test_readiness_withdrawal_checks_supporting_fields_on_persisted_extension():
    from mdt_demo.research.engine import current_fact_evidence_ids

    case = case_with(
        (1, "observation", {"clinical_stage_iib_or_iii": True, "pathologically_proven_nsclc": True}),
        (2, "pathology", {"pathologically_proven_nsclc_missing_reason": "登记核验撤回"}),
    )
    comp = infer_semantic_completeness(case, "E1")
    item, = comp["semantic_inferred"]
    assert item["supporting_evidence_ids"] == ["E1:clinical_stage_iib_or_iii", "E1:pathologically_proven_nsclc"]
    enriched, marker = build_semantic_version(case, comp)
    assert f"{marker}:observation_reviewed" in current_fact_evidence_ids(freeze_context(enriched, marker))
    assert f"{marker}:observation_reviewed" not in current_fact_evidence_ids(freeze_context(enriched, "E2"))


def test_explicitly_unperformed_pet_does_not_become_ready_from_quality():
    case = case_with((1, "imaging", {"image_quality": "充分", "pet_completed": False}))
    assert "imaging_complete" not in derive(case)


@pytest.mark.parametrize(("kind", "fields", "fact", "cited"), [
    ("progression", {"progression_assessment": "未进展"}, "progression_confirmed", "progression_assessment"),
    ("imaging", {"radiology_impression": "待判读"}, "imaging_complete", "radiology_impression"),
    ("pathology", {"histology": "pending"}, "pathology_confirmed", "histology"),
])
def test_an_old_persisted_marker_requires_a_valid_derivation_today(kind, fields, fact, cited):
    from mdt_demo.research.engine import current_fact_evidence_ids
    from mdt_demo.research.schemas import case_with_synthetic_event

    original = case_with((1, kind, fields))
    old, _ = case_with_synthetic_event(original.model_dump(mode="json"), {
        "event_id": "E1-", "occurred_at": "2026-01-01", "event_type": kind, "title": "旧自动补齐",
        "facts": {fact: True}, "source_fields": {fact: f"E1:{cited}"},
    })
    frozen = freeze_context(ResearchCase.model_validate(old), "E1-")
    assert f"E1-:{fact}" in {item["evidence_id"] for item in evidence_registry(frozen)}
    assert f"E1-:{fact}" not in current_fact_evidence_ids(frozen)
    assert fact in infer_semantic_completeness(frozen)["post_inference_missing"]


def test_old_cross_scan_extension_is_historical_only_when_reopened():
    from mdt_demo.research.engine import current_fact_evidence_ids

    case = case_with((1, "imaging", {"image_quality": "充分", "pathology_confirmed": True}),
                     (2, "imaging", {"pet_completed": True}))
    old = infer_semantic_completeness(case, "E2", replay_baseline=True)
    enriched, marker = build_semantic_version(case, old)
    frozen = freeze_context(enriched, marker)
    assert f"{marker}:imaging_complete" not in current_fact_evidence_ids(frozen)
    assert infer_semantic_completeness(frozen)["strict_missing"] == ["imaging_complete"]
    assert infer_semantic_completeness(frozen)["post_inference_missing"] == ["imaging_complete"]


def test_an_explicit_new_source_value_withdraws_the_earlier_marker_across_event_types():
    from mdt_demo.research.engine import current_fact_evidence_ids

    case = case_with((1, "observation", {"clinical_stage_iib_or_iii": True, "pathologically_proven_nsclc": True}),
                     (2, "pathology", {"pathologically_proven_nsclc": False}))
    enriched, marker = build_semantic_version(case, infer_semantic_completeness(case, "E1"))
    assert f"{marker}:observation_reviewed" in current_fact_evidence_ids(freeze_context(enriched, marker))
    assert f"{marker}:observation_reviewed" not in current_fact_evidence_ids(freeze_context(enriched, "E2"))


def test_withdrawn_marker_is_not_offered_again_from_the_same_source():
    case = case_with((1, "pathology", {"histology": "LUAD"}),
                     (2, "observation", {"supersedes_event_id": "E1-"}),
                     (3, "imaging", {"pet_completed": True}))
    enriched, marker = build_semantic_version(case, infer_semantic_completeness(case, "E1"))
    assert marker == "E1-"
    current = infer_semantic_completeness(enriched, "E3")
    assert "pathology_confirmed" in current["post_inference_missing"]
    assert not current["can_auto_enrich"]


@pytest.mark.parametrize(("mode", "run_id"), [("llm", "A2"), ("mock", "workbench")])
def test_record_scope_replay_is_restricted_to_the_offline_a2_trajectory(mode, run_id):
    from mdt_demo.research.engine import WorkflowError, execute
    from mdt_demo.research.schemas import RunRequest

    case = case_with((1, "imaging", {"pet_completed": True}))
    request = RunRequest(case_id=case.case_id, case_version=1, trigger_event_id="E1", mode=mode)
    client = Mock() if mode == "llm" else None
    with pytest.raises(WorkflowError, match="invalid_mock_replay"):
        execute(case, request, run_id, lambda *args: None, lambda: False, client, replay_baseline=True)
    if client is not None:
        client.assert_not_called()


def test_long_custom_registry_keeps_cited_and_current_evidence_without_future_records(tmp_path, monkeypatch):
    case = case_with(
        (1, "pathology", {"histology": "LUAD"}),
        (2, "observation", {f"note_{i}": "观察" for i in range(75)}),
        (3, "imaging", {"image_quality": "充分"}),
        (4, "imaging", {"image_quality": "未来不可见"}),
    )
    with closing(ResearchService(tmp_path, event_delay=0)) as service:
        monkeypatch.setattr(service.store, "case", Mock(return_value=case.model_dump(mode="json")))
        ctx = service.orchestration._prepare_case_context(case.case_id, 1, "E3")
    registry = ctx["evidence_registry_text"]
    assert "E1:histology" in registry and "E3:image_quality" in registry
    assert all(key in registry for key in ctx["review_evidence_ids"])
    assert "E4" not in str(ctx) and "未来不可见" not in str(ctx)
    assert "60" in registry and "77" in registry
