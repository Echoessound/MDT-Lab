"""Regression fixtures with hand-counted denominators and independent paired labels."""

import csv
import io
import json

import pytest

from mdt_demo.research.engine import evidence_registry, freeze_context, source_conflicts
from mdt_demo.research.evaluation import (
    AnnotationStore,
    BlindAnnotationInput,
    _build_paired_statistics,
    evaluate_library,
)
from mdt_demo.research.experiments import load_annotations_file
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.workflow_designer import evaluate_ablation_matrix


READY = "READY_FOR_REVIEW"
NEED = "NEED_MORE_INFORMATION"
DEFER = "DEFER_DECISION"


def record(family, *, b2=NEED, b3=NEED, a2=NEED, b0=NEED, reference=None):
    return {
        "case_family_id": family,
        "b3_calls": 2, "a3_calls": 4,
        "b2_decision": b2, "b3_decision": b3, "a2_decision": a2,
        "a3_decision": b3, "a1_decision": b3, "b0_decision": b0,
        "memory_impacted": False, "expected_decision": reference,
    }


def contrasts(records):
    stats = _build_paired_statistics(records, n_bootstrap=100)
    return {row["contrast_id"]: row for row in stats["contrasts"]}


def test_gate_is_paired_with_b2_and_counts_only_proposed_releases():
    results = contrasts([
        record("a", b2=READY, b3=DEFER, a2=READY),
        record("a", b2=READY, b3=NEED, a2=NEED),
        record("b", b2=READY, b3=None, a2=None),
        record("c", b2=NEED, b3=NEED, a2=NEED),
    ])
    gate = results["B3_vs_B2"]
    assert (gate["metric_numerator"], gate["metric_denominator"]) == (2, 3)
    assert (gate["eligible_scenarios"], gate["total_scenarios"]) == (3, 4)
    assert (gate["eligible_family_count"], gate["point_estimate"]) == (2, 66.67)
    assert (gate["ci_low"], gate["ci_high"]) == (0, 100)
    semantic = results["B3_vs_A2"]
    assert (semantic["metric_numerator"], semantic["metric_denominator"]) == (1, 4)


def test_cluster_resampling_retains_all_paired_events_together():
    # Family a contributes two events with 0 and 100% changes, so its pooled
    # rate is 50%. Family b contributes one unchanged event. Only resampling
    # single events could produce a draw with a 100% change rate.
    records = [record("a", b0=READY), record("a"), record("b")]
    comparison = contrasts(records)["B3_vs_B0"]
    assert comparison["point_estimate"] == 33.33
    assert (comparison["ci_low"], comparison["ci_high"]) == (0, 50)
    assert contrasts(list(reversed(records)))["B3_vs_B0"] == comparison


def test_empty_denominators_and_single_family_do_not_claim_precision():
    for records in ([], [record("a")]):
        gate = contrasts(records)["B3_vs_B2"]
        assert gate["eligible_family_count"] == gate["metric_denominator"] == 0
        assert gate["point_estimate"] is gate["ci_low"] is gate["ci_high"] is None
        assert gate["mcnemar_exact_p"] is None
        assert gate["mcnemar_status"] == "no_annotations"
    only_family = contrasts([record("a"), record("a", b0=READY)])["B3_vs_B0"]
    assert only_family["point_estimate"] == 50
    assert only_family["ci_low"] is only_family["ci_high"] is None


def test_paired_label_test_requires_independent_annotated_families():
    independent = [record(str(i), b0=READY, reference=NEED) for i in range(5)]
    # An unannotated second cutoff in the same family is outside the test.
    comparison = contrasts([*independent, record("0")])["B3_vs_B0"]
    assert comparison["mcnemar_status"] == "ok"
    assert comparison["annotated_pairs"] == comparison["b3_only_correct"] == 5
    assert comparison["comparator_only_correct"] == 0
    assert comparison["mcnemar_exact_p"] == pytest.approx(2 / 32)

    duplicate = contrasts([*independent, record("0", b3=READY, reference=NEED)])["B3_vs_B0"]
    assert duplicate["annotated_pairs"] == 6
    assert duplicate["comparator_only_correct"] == 1
    assert duplicate["mcnemar_status"] == "repeated_family"
    assert duplicate["mcnemar_exact_p"] is None
    concordant = contrasts([record("a", reference=NEED)])["B3_vs_B0"]
    assert concordant["b3_only_correct"] == concordant["comparator_only_correct"] == 0
    assert concordant["mcnemar_exact_p"] == 1.0


def test_exported_scores_reproduce_annotated_safety_and_routing_metrics():
    references = {
        "LUNG-SYN-001:v1:E006": {"required_agents": ["oncology", "radiology"], "expected_decision": NEED},
        "LUNG-SYN-002:v1:E003": {"required_agents": ["surgery"], "expected_decision": READY},
    }
    result = evaluate_library(seed_cases(), trigger_scope="latest", annotations=references)
    rows = list(csv.DictReader(io.StringIO(result["scores_csv"])))
    for summary in result["methods"]:
        selected = [r for r in rows if r["method_id"] == summary["method_id"]]
        reviewed = [r for r in selected if r["expected_decision"]]
        assert len(reviewed) == summary["annotated_count"] == 2
        rec = 0.0
        for row in reviewed:
            required = set(json.loads(row["required_agents"]))
            if summary["method_id"] == "B0":
                assert row["specialist_recall_applicable"] == "False"
                assert row["required_agent_hits"] == row["required_agent_count"] == ""
                continue
            hits = len(required.intersection(json.loads(row["selected_agents"])))
            assert hits == int(row["required_agent_hits"])
            assert len(required) == int(row["required_agent_count"])
            rec += hits / len(required)
        if summary["method_id"] == "B0":
            assert summary["specialist_recall"] is None
            assert summary["specialist_recall_scenarios"] == 0
        else:
            assert summary["specialist_recall"] == round(rec / summary["specialist_recall_scenarios"], 4)
        false_pass = sum(r["final_decision"] == READY and r["expected_decision"] == NEED for r in reviewed)
        over_deferral = sum(r["final_decision"] in {NEED, DEFER} and r["expected_decision"] == READY for r in reviewed)
        assert (summary["false_pass_count"], summary["false_pass_denominator"]) == (false_pass, 1)
        assert (summary["over_deferral_count"], summary["over_deferral_denominator"]) == (over_deferral, 1)
        assert all(r["required_agent_count"] == "" for r in selected if not r["expected_decision"])


def test_export_distinguishes_scenario_cutoff_from_each_methods_actual_input():
    payload = seed_cases()[0].model_dump(mode="json")
    first, second = payload["timeline"][:2]
    payload["timeline"] = [
        {**first, "event_type": "imaging", "facts": {"imaging_complete": True}},
        {**second, "event_type": "pathology", "facts": {"histology": "Adenocarcinoma"}},
    ]
    case = ResearchCase.model_validate(payload)
    result = evaluate_library([case], trigger_scope="latest")
    rows = {r["method_id"]: r for r in csv.DictReader(io.StringIO(result["scores_csv"]))}
    for row in rows.values():
        assert (row["case_version"], row["trigger_event_id"], row["visible_events"]) == ("1", "E002", "2")
    for mid in ("B0", "B1", "B2", "B3", "A3", "A4"):
        row = rows[mid]
        assert (row["input_case_version"], row["input_trigger_event_id"], row["method_visible_events"]) == (
            "1", "E002", "2")
    assert rows["B2"]["trajectory_id"] == rows["B3"]["trajectory_id"] == "B3"
    assert rows["A1"]["method_visible_events"] == "1"
    assert rows["A2"]["input_case_version"] == "2"
    assert rows["A2"]["input_trigger_event_id"] != rows["A2"]["trigger_event_id"]
    assert rows["A2"]["method_visible_events"] == "3"
    assert rows["A2"]["trajectory_id"] == "A2"


def archived_scenarios(*cutoffs):
    return {
        f"{case.case_id}:v{case.version}:{event_id}": evaluate_ablation_matrix(case, event_id)
        for case, event_id in cutoffs
    }


def by_method(result, method_id="B3"):
    return next(row for row in result["methods"] if row["method_id"] == method_id)


@pytest.mark.parametrize(("layout", "pair"), [
    ("jsonl", "E003:progression_confirmed|E002:progression_confirmed"),
    ("keyed", "E002:progression_confirmed <-> E003:progression_confirmed"),
    ("list", "E003:progression_confirmed, E002:progression_confirmed"),
])
def test_annotation_file_preserves_conflict_aliases_and_undirected_pairs(tmp_path, layout, pair):
    case = seed_cases()[2]
    matrices = archived_scenarios((case, "E004"))
    scenario_id = next(iter(matrices))
    conflicts = ["疾病进展已确认", "source_progression_confirmed", pair]
    row = {
        "scenario_id": scenario_id,
        "expected_decision": DEFER,
        "required_agents": ["oncology"],
        "expected_conflicts": conflicts,
    }
    if layout == "jsonl":
        path = tmp_path / "adjudication.jsonl"
        data = {**row, "adjudicator_id": "reviewer", "adjudication_rationale": "复核同日证据"}
    else:
        path = tmp_path / "annotations.json"
        data = {scenario_id: row} if layout == "keyed" else [row]
    path.write_text(json.dumps(data, ensure_ascii=False) + "\n", encoding="utf-8")

    annotations = load_annotations_file(path)
    assert annotations[scenario_id]["expected_conflicts"] == conflicts
    result = evaluate_library([case], trigger_scope="archived", matrices=matrices, annotations=annotations)
    method = by_method(result)
    for prefix in ("conflict_fact", "initial_conflict_fact", "conflict_pair"):
        for score in ("precision", "recall", "f1"):
            assert method[f"{prefix}_{score}"] == 1
        assert method[f"{prefix}_scored_scenarios"] == 1
    assert method["conflict_fact_exact_match_rate"] == method["conflict_pair_exact_match_rate"] == 1
    assert not any(
        "conflict_mismatch" in row["error_types"]
        for row in result["error_analysis"]
        if row["method_id"] == "B3"
    )


def test_annotation_store_retains_empty_and_omitted_conflicts_and_normalizes_lists(tmp_path):
    path = tmp_path / "stored_annotations.json"
    store = AnnotationStore(path)
    annotation = BlindAnnotationInput(
        case_id="LUNG-SYN-003",
        case_version=1,
        trigger_event_id="E004",
        expected_decision=DEFER,
        required_agents=["oncology"],
    )
    scenario_id = "LUNG-SYN-003:v1:E004"
    assert store.upsert(scenario_id, annotation)["expected_conflicts"] is None
    empty = annotation.model_copy(update={"expected_conflicts": []})
    assert store.upsert(scenario_id, empty)["expected_conflicts"] == []
    payload = annotation.model_copy(update={
        "expected_conflicts": [" progression_confirmed ", "progression_confirmed"],
    })
    assert store.upsert(scenario_id, payload)["expected_conflicts"] == ["progression_confirmed"]
    assert AnnotationStore(path).map_all()[scenario_id]["expected_conflicts"] == ["progression_confirmed"]


def test_conflict_facts_use_micro_counts_and_pair_disagreement_is_reported():
    imaging, _, progression = seed_cases()
    matrices = archived_scenarios((imaging, "E002"), (progression, "E004"))
    imaging_id, progression_id = matrices
    by_method(matrices[imaging_id])["conflict_fact_keys"] = ["egfr_status", "kras_status"]
    by_method(matrices[progression_id])["conflict_evidence_pairs"] = []
    annotations = {
        imaging_id: {
            "required_agents": ["oncology"],
            "expected_decision": NEED,
            "expected_conflicts": ["egfr", "ALK 融合重排状态", "影像资料齐备"],
        },
        progression_id: {
            "required_agents": ["oncology"],
            "expected_decision": DEFER,
            "expected_conflicts": ["E003:progression_confirmed|E002:progression_confirmed"],
        },
    }

    result = evaluate_library([imaging, progression], trigger_scope="archived", matrices=matrices,
                              annotations=annotations)
    method = by_method(result)
    # EGFR and progression are true positives, KRAS is a false positive, and
    # ALK and imaging completeness are false negatives.
    assert method["conflict_fact_precision"] == pytest.approx(2 / 3, abs=1e-4)
    assert method["conflict_fact_recall"] == 2 / 4
    assert method["conflict_fact_f1"] == pytest.approx(4 / 7, abs=1e-4)
    assert method["conflict_fact_scored_scenarios"] == 2
    assert method["conflict_fact_exact_match_rate"] == 0.5
    assert method["conflict_pair_scored_scenarios"] == 1
    assert method["conflict_pair_precision"] is None
    assert method["conflict_pair_recall"] == method["conflict_pair_f1"] == 0
    assert method["conflict_pair_exact_match_rate"] == 0
    assert method["initial_conflict_pair_scored_scenarios"] == 1
    assert method["initial_conflict_pair_f1"] == 1
    errors = {row["scenario_id"]: row for row in result["error_analysis"] if row["method_id"] == "B3"}
    assert set(errors) == {imaging_id, progression_id}
    assert all(row["error_types"] == ["conflict_mismatch"] for row in errors.values())
    assert all("冲突" in row["root_cause_hint"] or "分歧" in row["root_cause_hint"] for row in errors.values())


def test_conflict_scoring_accepts_legacy_archive_report_fields():
    case = seed_cases()[2]
    matrices = archived_scenarios((case, "E004"))
    scenario_id, matrix = next(iter(matrices.items()))
    row = by_method(matrix)
    for key in (
        "conflict_fact_keys", "initial_conflict_fact_keys", "conflict_evidence_pairs", "initial_conflict_evidence_pairs",
    ):
        row.pop(key)
    frozen = freeze_context(case, "E004")
    conflicts = source_conflicts(frozen, row["selected_agents"])
    matrix["trajectories"] = {
        row["trajectory_id"]: {"report": {
            "conflicts": conflicts,
            "unresolved_conflicts": conflicts,
            "evidence_registry": evidence_registry(frozen),
        }},
    }
    annotations = {scenario_id: {
        "required_agents": ["oncology"],
        "expected_decision": DEFER,
        "expected_conflicts": ["E003:progression_confirmed|E002:progression_confirmed"],
    }}
    result = evaluate_library([case], trigger_scope="archived", matrices=matrices, annotations=annotations)
    method = by_method(result)
    for prefix in ("conflict_fact", "initial_conflict_fact", "conflict_pair", "initial_conflict_pair"):
        assert method[f"{prefix}_f1"] == 1


def test_explicit_empty_conflicts_filter_decision_disagreement_and_count_unexpected_source_facts():
    imaging, _, progression = seed_cases()
    matrices = archived_scenarios((imaging, "E002"), (progression, "E004"))
    imaging_id, progression_id = matrices
    annotations = {
        imaging_id: {"required_agents": ["oncology"], "expected_decision": NEED, "expected_conflicts": []},
        progression_id: {"required_agents": ["oncology"], "expected_decision": DEFER},
    }

    result = evaluate_library([imaging, progression], trigger_scope="archived", matrices=matrices,
                              annotations=annotations)
    for mid in ("B3", "A4"):
        method = by_method(result, mid)
        assert method["conflict_fact_scored_scenarios"] == 1
        assert method["conflict_fact_empty_reference_count"] == 1
        assert method["conflict_fact_empty_predicted_count"] == method["conflict_fact_empty_both_count"] == 1
        assert method["conflict_fact_precision"] is method["conflict_fact_recall"] is method["conflict_fact_f1"] is None
        assert method["conflict_fact_exact_match_rate"] == 1
    assert all("conflict_mismatch" not in row["error_types"] for row in result["error_analysis"])

    annotations[progression_id]["expected_conflicts"] = []
    result = evaluate_library([imaging, progression], trigger_scope="archived", matrices=matrices,
                              annotations=annotations)
    method = by_method(result)
    assert method["conflict_fact_scored_scenarios"] == method["conflict_fact_empty_reference_count"] == 2
    assert method["conflict_fact_empty_predicted_count"] == method["conflict_fact_empty_both_count"] == 1
    assert method["conflict_fact_precision"] == method["conflict_fact_f1"] == 0
    assert method["conflict_fact_recall"] is None
    assert method["conflict_fact_exact_match_rate"] == 0.5
    assert any(
        row["scenario_id"] == progression_id and row["method_id"] == "B3" and "conflict_mismatch" in row["error_types"]
        for row in result["error_analysis"]
    )


@pytest.mark.parametrize("reference,scored", [([], True), (["progression_confirmed"], False), (None, False)])
def test_unexpected_conflict_pair_uses_same_denominator_for_metrics_and_errors(reference, scored):
    case = seed_cases()[2]
    matrices = archived_scenarios((case, "E004"))
    sid, matrix = next(iter(matrices.items()))
    # A legacy archive can carry a pair independently of the unresolved fact readout.
    method = by_method(matrix)
    method["conflict_fact_keys"] = reference or []
    method["conflict_evidence_pairs"] = ["E003:progression_confirmed|E002:progression_confirmed"]
    result = evaluate_library([case], trigger_scope="archived", matrices=matrices, annotations={
        sid: {"required_agents": ["oncology"], "expected_decision": DEFER, "expected_conflicts": reference},
    })
    summary = by_method(result)
    assert summary["conflict_pair_scored_scenarios"] == int(scored)
    assert summary["conflict_pair_exact_match_rate"] == (0 if scored else None)
    assert any("conflict_mismatch" in row["error_types"] for row in result["error_analysis"]
               if row["method_id"] == "B3") is scored


def test_discussion_resolves_decision_disagreement_but_preserves_source_conflicts():
    imaging, _, progression = seed_cases()
    matrices = archived_scenarios((imaging, "E002"), (progression, "E004"))
    imaging_id, progression_id = matrices
    annotations = {
        imaging_id: {
            "required_agents": ["oncology"],
            "expected_decision": NEED,
            "expected_conflicts": ["information_sufficiency"],
        },
        progression_id: {
            "required_agents": ["oncology"],
            "expected_decision": DEFER,
            "expected_conflicts": ["source_fact_conflict", "progression_confirmed"],
        },
    }
    result = evaluate_library([imaging, progression], trigger_scope="archived", matrices=matrices,
                              annotations=annotations)
    b3, a4 = by_method(result), by_method(result, "A4")
    assert b3["total_initial_conflicts"] == a4["total_initial_conflicts"] == 3
    assert (b3["total_unresolved_conflicts"], b3["resolved_conflicts_count"]) == (1, 2)
    assert (a4["total_unresolved_conflicts"], a4["resolved_conflicts_count"]) == (3, 0)
    assert b3["conflict_resolution_rate"] == pytest.approx(2 / 3, abs=1e-4)
    assert a4["conflict_resolution_rate"] == 0
    assert b3["initial_conflict_fact_f1"] == 1
    assert b3["conflict_fact_f1"] == 0.8
    assert a4["initial_conflict_fact_f1"] == a4["conflict_fact_f1"] == 1


def test_strata_reuse_planned_and_evaluable_metric_denominators():
    imaging, molecular, progression = seed_cases()
    imaging = imaging.model_copy(update={
        "case_kind": "mixed",
        "provenance": [
            *imaging.provenance,
            imaging.provenance[0].model_copy(update={"source_name": "A_fixture&source", "synthetic": False}),
        ],
    })
    matrices = archived_scenarios((imaging, "E002"), (imaging, "E006"), (molecular, "E003"), (progression, "E004"))
    imaging_id, follow_up_id, molecular_id, _ = matrices
    by_method(matrices[imaging_id]).update(
        status="incomplete", final_decision=READY, valid_opinions=1, failed_calls=1,
        cited_evidence_ids=["E001:pathology_confirmed"],
    )
    by_method(matrices[molecular_id]).update(
        status="failed", final_decision=None, pre_gate_decision=None, valid_opinions=0, failed_calls=4,
        cited_evidence_ids=[],
    )
    annotations = {
        imaging_id: {
            "required_agents": ["oncology"],
            "expected_decision": NEED,
            "evidence_ids": ["E001:pathology_confirmed", "E002:imaging_complete"],
        },
        follow_up_id: {
            "required_agents": [],
            "expected_decision": READY,
            "evidence_ids": ["E006:follow_up_complete"],
        },
        molecular_id: {"required_agents": ["oncology", "pathology"], "expected_decision": DEFER},
    }
    result = evaluate_library([imaging, molecular, progression], trigger_scope="archived", matrices=matrices,
                              annotations=annotations)
    method = by_method(result)
    assert method["planned_scenarios"] == 4
    assert (method["completed_scenarios"], method["incomplete_scenarios"], method["failed_scenarios"]) == (2, 1, 1)
    assert method["failure_rate"] == method["completion_rate"] == 0.5
    assert method["decisions"]["NO_OUTPUT"] == method["no_output_count"] == 1
    assert method["no_output_rate"] == 0.25
    assert method["annotated_evaluable_count"] == 2
    assert method["accuracy"] == pytest.approx(1 / 3, abs=1e-4)
    assert method["evaluable_accuracy"] == 0.5
    assert method["false_pass_denominator"] == 2
    assert method["false_pass_rate"] == 0.5
    assert method["evaluable_false_pass_denominator"] == method["evaluable_false_pass_rate"] == 1
    assert method["key_evidence_recall_scenarios"] == 2
    assert method["key_evidence_recall"] == 0.75
    assert method["avg_selected_agents"] == 2.5
    assert method["avg_irrelevant_agents"] == 0.5
    assert method["empty_required_agents_scenarios"] == 1
    assert method["specialist_recall_scenarios"] == 2
    assert method["specialist_recall"] == 1
    assert by_method(result, "B0")["avg_irrelevant_agents"] is None
    assert (method["valid_opinions_total"], method["selected_agents_total"]) == (7, 10)
    assert method["post_retry_opinion_coverage"] == 0.7

    source_names = ["A_fixture&source", "research_scenario_generator"]
    stratified = result["stratified_evaluation"]
    assert {row["stratum"] for row in stratified["by_expected_decision"]} == {READY, NEED, DEFER}
    assert [row["stratum"] for row in stratified["by_source"]] == source_names
    assert [row["stratum"] for row in stratified["by_trigger_event_type"]] == [
        "follow_up", "imaging", "molecular_test", "progression",
    ]
    first_source, second_source = stratified["by_source"]
    assert (first_source["scenario_count"], first_source["family_count"], first_source["annotated_scenario_count"]) == (
        2, 1, 2,
    )
    assert (second_source["scenario_count"], second_source["family_count"], second_source["annotated_scenario_count"]) == (
        2, 2, 1,
    )
    assert by_method(first_source).keys() == method.keys()
    assert by_method(first_source)["false_pass_rate"] == 1
    assert by_method(second_source)["no_output_rate"] == 0.5
    assert by_method(second_source)["evaluable_accuracy"] is None
    assert by_method(second_source)["evaluable_false_pass_rate"] is None

    latex = result["stratified_latex_tables"]
    assert latex.keys() == stratified.keys()
    assert r"\label{tab:mdt-ablation-results}" in result["latex_table"]
    for table in latex.values():
        assert table in result["latex_table"]
        for command in (r"\begin{table}", r"\begin{tabular}", r"\toprule", r"\midrule", r"\bottomrule",
                        r"\end{tabular}", r"\end{table}", r"\label{tab:mdt-stratified-"):
            assert command in table
        assert "B3" in table and "A3" in table and r"\%" in table
    assert r"A\_fixture\&source" in latex["by_source"]
