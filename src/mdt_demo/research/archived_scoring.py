"""Offline scoring of recorded LLM matrices against a separate reference export."""

from collections import Counter
import hashlib
import json
from pathlib import Path

from pydantic import ValidationError

from . import blind_review, evaluation
from .cohort_freeze import inside_frozen_cohort, replay_frozen_split
from .cohort_split import scenario_manifest_lines
from .engine import WorkflowError, _review_input, detect_conflicts, freeze_context, route_case, source_conflicts
from .experiments import SCENARIO_ID, digest, export_paper_artifacts, load_cases, parse_annotations_text
from .llm_benchmark import _extract_conflict_keys, _plurality
from .schemas import ResearchCase


def _unique_archive_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"归档 JSON 含有重复键 {key!r}。")
        result[key] = value
    return result


def _original_cases(dataset, matrices, frozen_cohort, inputs):
    """Reconstruct earlier batches, which did not embed their input snapshots."""
    source = dataset.get("source")
    if source == "frozen_cohort":
        if frozen_cohort is None:
            raise ValueError("这份旧归档需用 --frozen-cohort 和原始 --cohort-input 复核冻结材料。")
        cases, manifest, rows = replay_frozen_split(frozen_cohort, inputs, dataset.get("split_filter"))
        manifest_hash = hashlib.sha256((frozen_cohort / "dataset_manifest.json").read_bytes()).hexdigest()
        selected_hash = hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()
        if (manifest_hash != dataset.get("dataset_manifest_sha256")
                or manifest["scenario_manifest_sha256"] != dataset.get("scenario_manifest_sha256")
                or selected_hash != dataset.get("selected_scenario_manifest_sha256")
                or {row["scenario_id"] for row in rows} != matrices.keys()):
            raise ValueError("提供的冻结队列或截点清单与归档指纹不一致。")
        for row in rows:
            matrix = matrices[row["scenario_id"]]
            if any(matrix.get(key) != row[key] for key in ("case_family_id", "frozen_input_sha256")):
                raise ValueError("归档的病例族或输入指纹与冻结队列不一致。")
    else:
        if frozen_cohort is not None or len(inputs) != (0 if source == "seed" else 1):
            raise ValueError("重建旧归档时，seed 使用内置病例；单个外部来源需要原始 --cohort-input。")
        if source not in {"seed", "research_json", "tcia_nsclc_csv", "tcga_cbioportal_tsv", "synthea_csv"}:
            raise ValueError("旧批次的病例来源未知。")
        limit = dataset.get("requested_limit")
        if type(limit) is not int or limit < 1:
            raise ValueError("旧归档缺少有效的病例上限。")
        cases, summary = load_cases(source, inputs[0] if inputs else None, limit)
        if summary != dataset:
            raise ValueError("重建的病例来源、版本或文件指纹与归档不符。")
    return {(case.case_id, case.version): case for case in cases}


def derive_evidence_ablation_row(matrix: dict) -> dict:
    """Replay the observed B3 call schedule with first-attempt evidence checks disabled.

    Retain recorded recoveries for schema and role failures. When only evidence
    validation blocked a candidate, its decision and sanitized missing fields
    can be replayed. The archive omits claim values and responses to alternative
    discussion prompts, so only observable conflicts enter the replay gate.
    """
    row = {"method_id": "A5", "evidence_check": "off", "gate_applied": True, "status": "not_applicable"}
    trajectories = matrix.get("trajectories")
    b3 = trajectories.get("B3") if isinstance(trajectories, dict) else None
    calls = b3.get("model_calls") if isinstance(b3, dict) else None
    if not isinstance(calls, list) or not calls or any(
        not isinstance(call, dict) or not isinstance(call.get("first_attempt_candidate"), dict) for call in calls
    ):
        return {**row, "reason": "missing_first_attempt_candidate"}

    report = b3.get("report")
    if not isinstance(report, dict):
        return {**row, "reason": "missing_archived_call_context"}
    snapshot = matrix.get("frozen_case") or report.get("case_snapshot")
    trigger_id = matrix.get("trigger_event_id")
    try:
        frozen = freeze_context(ResearchCase.model_validate(snapshot), trigger_id)
    except (ValidationError, WorkflowError):
        return {**row, "reason": "missing_frozen_gate_input"}

    selected = route_case(frozen, trigger_id, routing_mode="event")["selected_agents"]
    recorded_selected = b3.get("selected_agents") or report.get("routing", {}).get("selected_agents")
    discussions = report.get("discussion_records", [])
    if (recorded_selected != selected or not isinstance(discussions, list)
            or any(not isinstance(record, dict) or "after" not in record for record in discussions)):
        return {**row, "reason": "missing_archived_call_context"}
    participants = [record.get("agent_id") for record in discussions]
    call_schedule = [(call.get("phase"), call.get("agent_id")) for call in calls]
    expected_schedule = [("initial", role) for role in selected] + [("discussion", role) for role in participants]
    if participants != [role for role in selected if role in participants] or call_schedule != expected_schedule:
        return {**row, "reason": "missing_archived_call_context"}

    review_input = _review_input(frozen)
    registry = review_input["evidence_registry"]
    evidence_ids = {item["evidence_id"] for item in registry}
    recorded_opinions = {
        **{("initial", op["agent_id"]): op for op in report.get("initial_opinions", [])},
        **{("discussion", rec["agent_id"]): rec["after"] for rec in discussions},
    }
    final: dict[str, dict] = {}
    accepted_without_evidence_check = failed_calls = 0
    for call in calls:
        role, phase = call["agent_id"], call["phase"]
        candidate = call["first_attempt_candidate"]
        opinion = recorded_opinions.get((phase, role))
        if (candidate.get("schema_valid") is True and candidate.get("agent_id_matched") is True
                and candidate.get("error_kind") in ("invalid_role_or_evidence", "unsupported_claim")
                and candidate.get("decision") in evaluation.THREE_CLASSES):
            opinion = {
                "agent_id": role,
                "decision": candidate["decision"],
                "evidence_ids": sorted(evidence_ids.intersection(candidate.get("valid_evidence_ids", []))),
                "claims": [],
                "missing_information": candidate.get("missing_information", []),
            }
            accepted_without_evidence_check += 1
        if opinion is None:
            failed_calls += 1
            final.pop(role, None)
        else:
            final[role] = opinion

    opinions = [final[role] for role in selected if role in final]
    conflicts = detect_conflicts(opinions, source_conflicts(frozen, selected), frozen=frozen)
    missing = set(review_input["missing_information"]) | {
        field for opinion in opinions for field in opinion["missing_information"]
    }
    decisions = {opinion["decision"] for opinion in opinions}
    complete = len(opinions) == len(selected) and not failed_calls
    if not complete or conflicts or "DEFER_DECISION" in decisions:
        final_decision = "DEFER_DECISION"
    elif missing or "NEED_MORE_INFORMATION" in decisions:
        final_decision = "NEED_MORE_INFORMATION"
    else:
        final_decision = "READY_FOR_REVIEW"

    cited = {key for opinion in opinions for key in opinion["evidence_ids"]} & evidence_ids
    b3_cited = {key for opinion in report.get("final_opinions", []) for key in opinion["evidence_ids"]} & evidence_ids
    conflict_keys = _extract_conflict_keys({"unresolved_conflicts": conflicts, "evidence_registry": registry})
    b3_conflict_keys = _extract_conflict_keys(report)
    b3_decision = b3.get("final_decision", report.get("final_decision"))
    return {
        **row,
        "status": "derived",
        "pre_gate_decision": _plurality(opinions),
        "final_decision": final_decision,
        "b3_decision": b3_decision,
        "decision_diverged": final_decision != b3_decision,
        "cited_evidence_ids": sorted(cited),
        "cited_evidence_diverged": cited != b3_cited,
        "conflict_fact_keys": conflict_keys,
        "conflict_fact_keys_diverged": conflict_keys != b3_conflict_keys,
        "missing_count": len(missing),
        "unresolved_conflicts": len(conflicts),
        "valid_opinions": len(opinions),
        "failed_calls": failed_calls,
        "accepted_without_evidence_check": accepted_without_evidence_check,
    }


def score_llm_archive(archive_path: Path, annotations_path: Path, output_dir: Path, *,
                      frozen_cohort: Path | None = None, cohort_inputs: list[Path] | None = None,
                      include_evidence_ablation: bool = False) -> dict:
    """Validate cutoffs and references before emitting the four deterministic paper artifacts."""
    archive_bytes = archive_path.read_bytes()
    archive = json.loads(archive_bytes, object_pairs_hook=_unique_archive_keys)
    if not isinstance(archive, dict) or archive.get("protocol_version") not in {
        "llm-paired-batch-v1", "llm-paired-batch-v2",
    }:
        raise ValueError("请提供配对批次归档 llm_paired_results.json。")
    matrices = archive.get("matrices")
    dataset = archive.get("dataset")
    if (not isinstance(matrices, dict) or not matrices or not all(isinstance(m, dict) for m in matrices.values())
            or archive.get("scenario_count") != len(matrices) or not isinstance(dataset, dict)
            or dataset.get("selected_scenario_count", len(matrices)) != len(matrices)):
        raise ValueError("归档的计划截点数、结果矩阵或队列记录不完整。")
    if archive.get("batch_status", "completed") not in {"completed", "completed_with_failures"}:
        raise ValueError("归档尚有未到达终态的计划轨迹，请先恢复批次。")
    if include_evidence_ablation and (
        dataset.get("split_filter") == "test"
        or (dataset.get("source") == "frozen_cohort" and dataset.get("split_filter") != "dev")
    ):
        raise ValueError("A5 证据消融只允许对冻结队列的 dev 划分评分。")

    embedded = all("frozen_case" in m for m in matrices.values())
    if embedded:
        if frozen_cohort or cohort_inputs:
            raise ValueError("该归档已保存每个截点的冻结病例，无需另外传入来源文件。")
        cases = {}
    else:
        if archive["protocol_version"] != "llm-paired-batch-v1" or any("frozen_case" in m for m in matrices.values()):
            raise ValueError("归档缺失部分或全部计划截点的冻结材料。")
        cases = _original_cases(dataset, matrices, frozen_cohort, cohort_inputs or [])

    family_map = {}
    execution_source = archive.get("execution_source", "unknown")
    if execution_source not in {"provider_http", "injected_transport", "unknown"}:
        raise ValueError("归档的模型执行来源未知。")
    for sid, matrix in matrices.items():
        match = SCENARIO_ID.fullmatch(sid)
        if not match:
            raise ValueError(f"归档场景编号无效：{sid}。")
        case_id, version, trigger = match.groups()
        revision = (case_id, int(version))
        if (matrix.get("case_id"), matrix.get("case_version"), matrix.get("trigger_event_id")) != (*revision, trigger):
            raise ValueError(f"{sid} 的矩阵身份与归档索引不一致。")
        if (matrix.get("execution_mode") != "llm" or archive.get("execution_mode", "llm") != "llm"
                or matrix.get("execution_source", execution_source) != execution_source):
            raise ValueError(f"{sid} 的执行来源与归档不一致。")
        matrix["execution_source"] = execution_source
        if embedded:
            try:
                frozen = ResearchCase.model_validate(matrix["frozen_case"])
            except ValidationError:
                raise ValueError(f"{sid} 的冻结病例格式无效。") from None
            if (frozen.case_id, frozen.version, frozen.timeline[-1].event_id) != (*revision, trigger):
                raise ValueError(f"{sid} 的冻结病例身份或截点不符。")
            if digest(frozen.model_dump(mode="json")) != matrix.get("frozen_input_sha256"):
                raise ValueError(f"{sid} 的冻结输入指纹不符。")
            if revision not in cases or len(cases[revision].timeline) < len(frozen.timeline):
                cases[revision] = frozen
        family = matrix.get("case_family_id", case_id)
        if not isinstance(family, str) or not family or family_map.setdefault(case_id, family) != family:
            raise ValueError(f"{sid} 的病例族定义不一致。")

    a5_rows = {}
    for sid, matrix in matrices.items():
        case = cases.get((matrix["case_id"], matrix["case_version"]))
        trigger = matrix["trigger_event_id"]
        if case is None or not any(e.event_id == trigger for e in case.timeline):
            raise ValueError(f"材料中缺少归档截点 {sid}。")
        frozen = freeze_context(case, trigger)
        if (matrix.get("visible_events") != len(frozen.timeline)
                or ("frozen_input_sha256" in matrix and
                    matrix["frozen_input_sha256"] != digest(frozen.model_dump(mode="json")))):
            raise ValueError(f"{sid} 的冻结输入与同一病例版本的可见材料不一致。")
        if include_evidence_ablation:
            row = derive_evidence_ablation_row({**matrix, "frozen_case": frozen})
            if row["status"] == "derived":
                a5_rows[sid] = row

    # Older workbench exports can include annotations for the entire library.
    reference_bytes = annotations_path.read_bytes()
    annotations = parse_annotations_text(reference_bytes.decode("utf-8"), jsonl=annotations_path.suffix.lower() == ".jsonl")
    selected = {sid: item for sid, item in annotations.items() if sid in matrices}
    if not selected:
        raise ValueError("独立标注文件中没有与本批次匹配的截点。")
    scores = evaluation.evaluate_library(
        list(cases.values()), annotations=selected, matrices=matrices, case_family_map=family_map,
        trigger_scope="archived",
        evidence_ablation_decisions={sid: row["final_decision"] for sid, row in a5_rows.items()},
    )
    source_fields = ("protocol_version", "batch_status", "plan_sha256", "code_commit", "implementation_sha256",
                     "model", "provider", "base_url", "response_format_mode", "thinking_mode", "prompt_version",
                     "max_output_tokens_per_request", "temperature", "dataset", "suite_metrics")
    provenance = {
        "archive": {key: archive[key] for key in source_fields if key in archive},
        "execution_source": execution_source,
        "results_sha256": hashlib.sha256(archive_bytes).hexdigest(),
        "annotations_sha256": hashlib.sha256(reference_bytes).hexdigest(),
        "scored_annotations_sha256": digest(selected),
        "annotations_outside_scope": len(annotations) - len(selected),
        "annotations_with_input_sha256": sum(item["input_sha256"] is not None for item in selected.values()),
        "evaluator_sha256": hashlib.sha256(Path(evaluation.__file__).read_bytes()).hexdigest(),
        "reference_validation_sha256": hashlib.sha256(Path(blind_review.__file__).read_bytes()).hexdigest(),
        "archive_reader_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    if include_evidence_ablation:
        provenance["evidence_ablation"] = {
            "status": "derived" if a5_rows else "not_applicable",
            "method_id": "A5",
            "evidence_check": "off",
            "replay_scope": "archived_b3_call_schedule",
            "limitations": "只使用已记录的 B3 讨论调用与脱敏首轮字段，无法重算替代提示词的响应或被省略的断言取值。",
            "derived_scenarios": len(a5_rows),
            "not_applicable_scenarios": len(matrices) - len(a5_rows),
            "decision_counts": dict(Counter(row["final_decision"] for row in a5_rows.values())),
            "no_valid_opinion_scenarios": sum(row["valid_opinions"] == 0 for row in a5_rows.values()),
            "decision_divergences": sum(row["decision_diverged"] for row in a5_rows.values()),
            "citation_divergences": sum(row["cited_evidence_diverged"] for row in a5_rows.values()),
            "conflict_divergences": sum(row["conflict_fact_keys_diverged"] for row in a5_rows.values()),
            "accepted_without_evidence_check": sum(row["accepted_without_evidence_check"] for row in a5_rows.values()),
        }
    targets = ("scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json")
    if inside_frozen_cohort(output_dir) or {archive_path.resolve(), annotations_path.resolve()}.intersection(
        (output_dir / name).resolve() for name in targets
    ):
        raise ValueError("评分输出目录与冻结队列或输入文件冲突。")
    output_dir.mkdir(parents=True, exist_ok=True)
    paper_files = export_paper_artifacts(output_dir, scores, provenance)
    return {
        "output_dir": str(output_dir), "scenario_count": scores["scenario_count"],
        "family_count": scores["family_count"], "annotated_scenario_count": len(selected),
        "execution_source": execution_source, "artifacts": [Path(p).name for p in paper_files.values()],
    }
