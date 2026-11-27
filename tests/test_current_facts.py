import pytest

from mdt_demo.research.consensus_metrics import compute_run_consensus_metrics
from mdt_demo.research.engine import current_fact_evidence_ids, detect_conflicts, execute, route_case
from mdt_demo.research.schemas import ResearchCase, RunRequest
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.temporal_audit import audit_temporal_boundary
from mdt_demo.research.workflow_designer import infer_semantic_completeness


def case_with_events(*rows):
    data = seed_cases()[0].model_dump(mode="json")
    template = data["timeline"][0]
    data["timeline"] = [
        {**template, "event_id": eid, "event_type": kind, "facts": facts}
        for eid, kind, facts in rows
    ]
    return ResearchCase.model_validate(data)


def review(case, trigger):
    request = RunRequest(case_id=case.case_id, case_version=case.version, trigger_event_id=trigger)
    return execute(case, request, "run_test", lambda *args: None, lambda: False)


@pytest.mark.parametrize("replacement_id,original_id", [("A", "B"), ("B", "A")])
def test_correction_controls_gate_citations_and_specialist_selection(replacement_id, original_id):
    case = case_with_events(
        (replacement_id, "pathology", {"pathology_confirmed": False, "supersedes_event_id": original_id}),
        (original_id, "pathology", {"pathology_confirmed": True}),
        ("C", "treatment", {"treatment_record_complete": True}),
    )
    report = review(case, "C")
    assert report["final_decision"] == "NEED_MORE_INFORMATION"
    assert report["safety"]["missing_information"] == ["pathology_confirmed"]
    assert not report["unresolved_conflicts"]
    assert f"{original_id}:pathology_confirmed" in {ref["evidence_id"] for ref in report["evidence_registry"]}
    for op in report["final_opinions"]:
        assert f"{replacement_id}:pathology_confirmed" in op["evidence_ids"]
        assert f"{original_id}:pathology_confirmed" not in op["evidence_ids"]
    assert infer_semantic_completeness(case, "C")["strict_missing"] == ["pathology_confirmed"]
    assert "pathology" in route_case(case, "C", "adaptive")["selected_agents"]
    if original_id == "A":
        assert review(case, original_id)["final_decision"] == "READY_FOR_REVIEW"


def test_correction_chain_and_unresolved_cycle():
    case = case_with_events(
        ("A", "pathology", {"histology": "Adenocarcinoma", "supersedes_event_id": "B"}),
        ("B", "pathology", {"histology": "pending", "supersedes_event_id": "C"}),
        ("C", "pathology", {"histology": "pending"}),
    )
    inferred, = infer_semantic_completeness(case, "C")["semantic_inferred"]
    assert inferred["source_evidence_id"] == "A:histology"
    case = case_with_events(
        ("A", "pathology", {"pathology_confirmed": False, "supersedes_event_id": "B"}),
        ("B", "pathology", {"pathology_confirmed": True, "supersedes_event_id": "A"}),
    )
    assert review(case, "B")["final_decision"] == "DEFER_DECISION"


@pytest.mark.parametrize("corrected", [False, True])
def test_conflicting_agent_claims_require_two_effective_records(corrected):
    # This field is outside the source-conflict allowlist. Only the two
    # specialists' validated citations can trigger a structured disagreement.
    replacement = {"review_flag": 1, "pathology_confirmed": True}
    if corrected:
        replacement["supersedes_event_id"] = "A"
    case = case_with_events(
        ("A", "pathology", {"review_flag": True}),
        ("B", "pathology", replacement),
    )
    request = RunRequest(case_id=case.case_id, case_version=case.version, trigger_event_id="B", mode="llm")

    def reviewer(context):
        role = context["agent_id"]
        source_event = "A" if role == "oncology" else "B"
        ref = next(ref for ref in context["evidence_registry"] if ref["evidence_id"] == f"{source_event}:review_flag")
        return {
            "agent_id": role, "decision": "READY_FOR_REVIEW", "summary": "核对引用记录。",
            "evidence_ids": [ref["evidence_id"]],
            "claims": [{key: ref[key] for key in ("evidence_id", "fact_key", "value")}],
            "missing_information": [], "confidence": "high",
            "model_info": {"provider": "fixture", "model": "offline", "prompt_version": "test", "attempts": 1},
        }

    report = execute(case, request, "run_same_day", lambda *args: None, lambda: False, llm=reviewer)
    assert report["status"] == "completed"
    assert report["initial_opinions"][0]["evidence_ids"] == ["A:review_flag"]
    if corrected:
        assert report["final_decision"] == "READY_FOR_REVIEW"
        assert report["discussion_rounds"] == 0 and not report["unresolved_conflicts"]
    else:
        assert report["final_decision"] == "DEFER_DECISION"
        assert report["discussion_rounds"] == 1
        conflict, = report["unresolved_conflicts"]
        assert conflict["dimension"] == "structured_fact_difference"
        assert conflict["evidence_ids"] == ["A:review_flag", "B:review_flag"]


def test_cross_specialty_comparisons_require_measured_pairs():
    case = case_with_events(("A", "observation", {"observation_reviewed": True}))
    report = review(case, "A")
    # 1 valid opinion -> zero comparable specialty pairs -> None (not applicable)
    metrics = compute_run_consensus_metrics(report)
    assert metrics["converged"] is metrics["claim_agreement_rate"] is metrics["evidence_jaccard_mean"] is None
    assert metrics["historical_trajectory_claim_agreement_rate"] is None
    assert metrics["historical_trajectory_evidence_jaccard_mean"] is None
    assert metrics["evidence_pair_count"] == metrics["comparable_claim_pairs"] == 0

    # 0 valid opinions (all failed) -> zero denominator -> None (not applicable)
    empty_report = {**report, "final_opinions": [], "status": "failed", "final_decision": "DEFER_DECISION"}
    empty_metrics = compute_run_consensus_metrics(empty_report)
    assert empty_metrics["converged"] is None
    assert empty_metrics["evidence_jaccard_mean"] is None
    assert empty_metrics["claim_agreement_rate"] is None
    assert empty_metrics["historical_trajectory_evidence_jaccard_mean"] is None
    assert empty_metrics["historical_trajectory_claim_agreement_rate"] is None
    assert empty_metrics["safety_veto_applied"] is True
    assert empty_metrics["consensus_score"] == 0.0

    # 2 valid opinions citing disjoint current fields -> Jaccard defined (0.0), claim agreement None
    report["final_opinions"].append({
        **report["final_opinions"][0], "agent_id": "radiology", "evidence_ids": ["B:other"],
        "claims": [{"fact_key": "other", "value": True, "evidence_id": "B:other"}],
    })
    metrics = compute_run_consensus_metrics(report)
    assert metrics["evidence_pair_count"] == 1 and metrics["evidence_jaccard_mean"] == 0
    assert metrics["comparable_claim_pairs"] == 0 and metrics["claim_agreement_rate"] is None


def test_superseded_only_shared_claims_yield_none_in_current_scope():
    # A (2026-01-05) is superseded by B (2026-01-12) on pathology_confirmed.
    # Both agents cite only historical A:pathology_confirmed plus disjoint current fields -> 0 current comparable pairs.
    template = seed_cases()[0].model_dump(mode="json")["timeline"][0]
    data = seed_cases()[0].model_dump(mode="json")
    data["timeline"] = [
        {**template, "event_id": "A", "occurred_at": "2026-01-05", "event_type": "pathology",
         "facts": {"pathology_confirmed": False, "disease_label": "待核验"}},
        {**template, "event_id": "B", "occurred_at": "2026-01-12", "event_type": "pathology",
         "facts": {"pathology_confirmed": True, "histology": "腺癌"}},
    ]
    case = ResearchCase.model_validate(data)
    request = RunRequest(case_id=case.case_id, case_version=1, trigger_event_id="B", mode="llm")

    def historical_only_reviewer(context):
        role = context["agent_id"]
        current_key = "disease_label" if role == "oncology" else "histology"
        current_eid = f"{'A' if role == 'oncology' else 'B'}:{current_key}"
        hist_ref = next(ref for ref in context["evidence_registry"] if ref["evidence_id"] == "A:pathology_confirmed")
        cur_ref = next(ref for ref in context["evidence_registry"] if ref["evidence_id"] == current_eid)
        return {
            "agent_id": role, "decision": "READY_FOR_REVIEW", "summary": "仅引用历史共享字段与各自独立字段。",
            "evidence_ids": [hist_ref["evidence_id"], cur_ref["evidence_id"]],
            "claims": [
                {key: hist_ref[key] for key in ("evidence_id", "fact_key", "value")},
                {key: cur_ref[key] for key in ("evidence_id", "fact_key", "value")},
            ],
            "missing_information": [], "confidence": "high",
            "model_info": {"provider": "fixture", "model": "offline", "prompt_version": "test", "attempts": 1},
        }

    report = execute(case, request, "run_hist_only_zero_denom", lambda *args: None, lambda: False, llm=historical_only_reviewer)
    assert report["final_decision"] == "READY_FOR_REVIEW"
    metrics = compute_run_consensus_metrics(report)
    assert metrics["comparable_claim_pairs"] == 0
    assert metrics["claim_agreement_rate"] is None
    assert metrics["evidence_pair_count"] == 1
    assert metrics["evidence_jaccard_mean"] == 0.0
    assert metrics["historical_trajectory_comparable_claim_pairs"] == 1
    assert metrics["historical_trajectory_claim_agreement_rate"] == 1.0


def test_conflict_and_consensus_share_effective_fact_selection_across_days():
    case = seed_cases()[0]
    request = RunRequest(case_id=case.case_id, case_version=1, trigger_event_id="E003", mode="llm")

    def longitudinal_reviewer(context):
        role = context["agent_id"]
        eids = (
            ["E001:imaging_complete", "E002:imaging_complete", "E003:pathology_confirmed"]
            if role == "oncology"
            else ["E001:pathology_confirmed", "E002:imaging_complete", "E003:pathology_confirmed"]
        )
        registry = {item["evidence_id"]: item for item in context["evidence_registry"]}
        return {
            "agent_id": role, "decision": "READY_FOR_REVIEW", "summary": "保留历史演进但仅对当前事实形成共识。",
            "evidence_ids": eids,
            "claims": [{key: registry[eid][key] for key in ("evidence_id", "fact_key", "value")} for eid in eids],
            "missing_information": [], "confidence": "high",
            "model_info": {"provider": "fixture", "model": "offline", "prompt_version": "test", "attempts": 1},
        }

    report = execute(case, request, "run_shared_selector", lambda *args: None, lambda: False, llm=longitudinal_reviewer)
    current_ids = current_fact_evidence_ids(case.model_copy(update={"timeline": case.timeline[:3]}))
    assert detect_conflicts(report["final_opinions"], [], current_evidence_ids=current_ids) == []
    assert report["final_decision"] == "READY_FOR_REVIEW"
    metrics = compute_run_consensus_metrics(report)
    assert metrics["comparable_claim_pairs"] == 2
    assert metrics["matched_claim_pairs"] == 2
    assert metrics["claim_agreement_rate"] == 1.0
    assert metrics["evidence_jaccard_mean"] == 1.0
    assert metrics["historical_trajectory_claim_agreement_rate"] < 1.0


@pytest.mark.parametrize("cite_both_same_day", [False, True])
def test_same_day_real_contradiction_and_ordering_warning_preserved(cite_both_same_day):
    case = seed_cases()[2]  # LUNG-SYN-003: E002 & E003 on 2026-04-03 oppose on progression_confirmed without supersedes_event_id
    request = RunRequest(case_id=case.case_id, case_version=1, trigger_event_id="E004", mode="llm")

    def same_day_conflict_reviewer(context):
        role = context["agent_id"]
        registry = {item["evidence_id"]: item for item in context["evidence_registry"]}
        if cite_both_same_day:
            eids = ["E002:progression_confirmed", "E003:progression_confirmed"]
        else:
            eids = ["E002:progression_confirmed"] if role in {"oncology", "radiology"} else ["E003:progression_confirmed"]
        return {
            "agent_id": role, "decision": "DEFER_DECISION", "summary": "存在同日相反记录，建议暂缓人工核验。",
            "evidence_ids": eids,
            "claims": [{key: registry[eid][key] for key in ("evidence_id", "fact_key", "value")} for eid in eids],
            "missing_information": ["progression_confirmed"], "confidence": "high",
            "model_info": {"provider": "fixture", "model": "offline", "prompt_version": "test", "attempts": 1},
        }

    report = execute(case, request, "run_real_same_day_conflict", lambda *args: None, lambda: False, llm=same_day_conflict_reviewer)
    assert report["final_decision"] == "DEFER_DECISION"
    assert report["safety"]["status"] == "blocked"
    dimensions = {item["dimension"] for item in report["unresolved_conflicts"]}
    assert {"source_fact_conflict", "structured_fact_difference"} <= dimensions

    metrics = compute_run_consensus_metrics(report)
    assert metrics["safety_veto_applied"] is True
    assert metrics["consensus_score"] == 0.0
    assert metrics["claim_agreement_rate"] == (0.5 if cite_both_same_day else round(1 / 3, 4))

    # Cutoff on the multi-event day (E002 / E003) keeps the same-day ordering warning notice.
    cutoff_report = review(case, "E002")
    audit = audit_temporal_boundary(case, cutoff_report)
    assert audit["passed"] is True
    assert audit["same_day_events_on_cutoff"] == ["E002", "E003"]
    assert any(
        chk["code"] == "same_day_ordering_notice" and chk["status"] == "warning"
        for chk in audit["checks"]
    )
