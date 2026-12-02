"""Deterministic, source-traceable canonical readiness rules across public NSCLC cohorts.

Never reads `unplaced_records` or future events; every derived canonical boolean
records its exact `source_event_id`, `source_evidence_id`, and `rule_id`.
"""
from __future__ import annotations

import math

from .engine import current_fact_records, current_fact_values
from .schemas import ClinicalEvent, ResearchCase

CANONICAL_RULE_VERSION = "canonical-mdt-rules-v2"

PATHOLOGY_HISTOLOGIES = {
    "adenocarcinoma",
    "squamous cell carcinoma",
    "large cell carcinoma",
    "nsclc",
    "luad",
    "lusc",
    "肺腺癌",
    "腺癌",
    "肺鳞状细胞癌",
    "鳞状细胞癌",
    "肺大细胞癌",
    "大细胞癌",
    "非小细胞肺癌",
}
ADEQUATE_IMAGE_QUALITY = {"充分", "adequate", "diagnostic", "good", "pass"}

FACT_LABELS_ZH: dict[str, str] = {
    "imaging_complete": "影像资料齐备",
    "pathology_confirmed": "病理学已确诊",
    "molecular_complete": "分子检测齐备",
    "procedure_record_complete": "手术与操作记录齐备",
    "treatment_record_complete": "治疗方案记录齐备",
    "toxicity_assessed": "不良反应已评估",
    "follow_up_complete": "随访资料齐备",
    "progression_confirmed": "疾病进展已确认",
    "observation_reviewed": "临床观察已审阅",
}


def _superseded_ids(frozen: ResearchCase) -> set[str]:
    return {
        str(ev.facts["supersedes_event_id"])
        for ev in frozen.timeline
        if isinstance(ev.facts.get("supersedes_event_id"), str)
    }


def _has_newer_missing_reason(
    current: dict[str, list[ClinicalEvent]],
    field: str,
    source: ClinicalEvent,
) -> bool:
    return any(
        ev.facts.get(f"{field}_missing_reason") and ev.occurred_at >= source.occurred_at
        for ev in current.get(f"{field}_missing_reason", [])
    )


def _valid_active_source(
    frozen: ResearchCase,
    current: dict[str, list[ClinicalEvent]],
    superseded: set[str],
    field: str,
) -> ClinicalEvent | None:
    records = current.get(field)
    if not records:
        return None
    source = records[-1]
    if source.event_id in superseded:
        return None
    if _has_newer_missing_reason(current, field, source):
        return None
    return source


def derive_cutoff_readiness(frozen: ResearchCase) -> list[dict]:
    """Derive canonical REQUIRED readiness items strictly from dated facts in `frozen`."""
    current = current_fact_records(frozen)
    latest = current_fact_values(current)
    superseded = _superseded_ids(frozen)
    derived: dict[str, dict] = {}

    def register(key: str, rule_id: str, source: ClinicalEvent, field: str, reason: str) -> None:
        if key in current or f"{key}_missing_reason" in current:
            return
        derived[key] = {
            "fact_key": key,
            "fact_label": FACT_LABELS_ZH.get(key, key),
            "inferred_value": True,
            "confidence": "derived",
            "rule_id": rule_id,
            "source_event_id": source.event_id,
            "source_evidence_id": f"{source.event_id}:{field}",
            "reason": reason,
        }

    # 1. pathology_confirmed
    hist_val = latest.get("histology")
    if isinstance(hist_val, str) and hist_val.strip().casefold() in PATHOLOGY_HISTOLOGIES:
        src = _valid_active_source(frozen, current, superseded, "histology")
        if src is not None and src.event_type == "pathology":
            register(
                "pathology_confirmed",
                "dated_pathology_histology_v1",
                src,
                "histology",
                f"{src.occurred_at} 的病理事件载有明确组织学分型，依据 {src.event_id}:histology 映射研究资料标记。",
            )
        elif src is not None and src.event_type == "diagnosis":
            register(
                "pathology_confirmed",
                "dated_nsclc_histology_dx_v1",
                src,
                "histology",
                f"{src.occurred_at} 带时间戳诊断事件载有明确组织学分型（{hist_val}），依据 {src.event_id}:histology 映射病理确诊标记。",
            )
    if "pathology_confirmed" not in derived and latest.get("pathologically_proven_nsclc") is True:
        src = _valid_active_source(frozen, current, superseded, "pathologically_proven_nsclc")
        if src is not None:
            register(
                "pathology_confirmed",
                "acrin_a0_path_proven_v1",
                src,
                "pathologically_proven_nsclc",
                f"{src.occurred_at} 入组登记已核验组织学确诊 NSCLC，依据 {src.event_id}:pathologically_proven_nsclc 映射病理确诊标记。",
            )

    # 2. imaging_complete (requires image quality / quantitative read or explicit radiology impression; mere scan registration is insufficient)
    for ev in reversed(frozen.timeline):
        if ev.event_type != "imaging" or ev.event_id in superseded:
            continue
        if ev.facts.get("imaging_complete") is False:
            break
        quality = ev.facts.get("image_quality")
        quality_ok = isinstance(quality, str) and quality.strip().casefold() in ADEQUATE_IMAGE_QUALITY
        has_suv = any(
            isinstance(ev.facts.get(k), (int, float)) and not isinstance(ev.facts.get(k), bool) and math.isfinite(ev.facts.get(k))
            for k in ("lung_suv_peak_assessment_1", "lung_suv_peak_assessment_2")
        )
        has_impression = isinstance(ev.facts.get("radiology_impression"), str) and bool(ev.facts["radiology_impression"].strip())
        if quality_ok or (ev.facts.get("pet_completed") is True and has_suv) or has_impression:
            field = "image_quality" if quality_ok else ("lung_suv_peak_assessment_1" if "lung_suv_peak_assessment_1" in ev.facts else ("lung_suv_peak_assessment_2" if "lung_suv_peak_assessment_2" in ev.facts else "radiology_impression"))
            if not _has_newer_missing_reason(current, field, ev):
                register(
                    "imaging_complete",
                    "dated_imaging_interpretation_v1",
                    ev,
                    field,
                    f"{ev.occurred_at} 影像判读已归档且质量/定量指标可核验（{ev.event_id}:{field}）。",
                )
            break

    # 3. molecular_complete
    for field in ("egfr_status", "kras_status", "alk_status"):
        val = latest.get(field)
        if val is None or (isinstance(val, str) and val.strip().casefold() in {"", "unknown", "na", "n/a", "not tested", "not collected"}):
            continue
        src = _valid_active_source(frozen, current, superseded, field)
        if src is not None and src.event_type == "molecular_test":
            register(
                "molecular_complete",
                "dated_molecular_panel_v1",
                src,
                field,
                f"{src.occurred_at} 分子检测事件载有可追溯位点结果（{src.event_id}:{field}）。",
            )
            break

    # 4. procedure_record_complete
    for field in ("procedure_type", "path_proc_type", "surgery_site"):
        val = latest.get(field)
        if isinstance(val, str) and val.strip():
            src = _valid_active_source(frozen, current, superseded, field)
            if src is not None and src.event_type == "procedure":
                register(
                    "procedure_record_complete",
                    "dated_procedure_record_v1",
                    src,
                    field,
                    f"{src.occurred_at} 外科手术/有创操作记录已归档（{src.event_id}:{field}）。",
                )
                break

    # 5. treatment_record_complete
    if latest.get("radiotherapy_started") is True:
        src = _valid_active_source(frozen, current, superseded, "radiotherapy_started")
        if src is not None and src.event_type in {"treatment", "medication"}:
            register(
                "treatment_record_complete",
                "dated_treatment_record_v1",
                src,
                "radiotherapy_started",
                f"{src.occurred_at} 抗肿瘤放疗执行记录已定位（{src.event_id}:radiotherapy_started）。",
            )
    else:
        for field in ("agent_name", "regimen_drugs"):
            val = latest.get(field)
            if isinstance(val, str) and val.strip():
                src = _valid_active_source(frozen, current, superseded, field)
                if src is not None and src.event_type in {"treatment", "medication"}:
                    register(
                        "treatment_record_complete",
                        "dated_treatment_record_v1",
                        src,
                        field,
                        f"{src.occurred_at} 系统抗肿瘤治疗方案记录已定位（{src.event_id}:{field}）。",
                    )
                    break

    # 6. follow_up_complete & progression_confirmed
    for field in ("progression_assessment", "progression_status"):
        val = latest.get(field)
        if isinstance(val, str) and val.strip():
            src = _valid_active_source(frozen, current, superseded, field)
            if src is not None and src.event_type in {"follow_up", "progression", "recurrence"}:
                register(
                    "follow_up_complete",
                    "dated_followup_assessment_v1",
                    src,
                    field,
                    f"{src.occurred_at} 随访评估表含明确疗效/进展结论（{src.event_id}:{field}）。",
                )
                low = val.strip().casefold()
                if ("进展" in val and "无进展" not in val and "未见进展" not in val) or low in {"progression", "yes", "true", "progressed"}:
                    register(
                        "progression_confirmed",
                        "dated_progression_documented_v1",
                        src,
                        field,
                        f"{src.occurred_at} 随访/复发评估记录明确提示疾病进展（{src.event_id}:{field}）。",
                    )
                break

    # 7. observation_reviewed
    if latest.get("pathologically_proven_nsclc") is True and latest.get("clinical_stage_iib_or_iii") is not None:
        src = _valid_active_source(frozen, current, superseded, "clinical_stage_iib_or_iii")
        if src is not None and src.event_type == "observation":
            register(
                "observation_reviewed",
                "baseline_enrollment_verified_v1",
                src,
                "clinical_stage_iib_or_iii",
                f"{src.occurred_at} 入组基线分期与病理核验项已完整登记（{src.event_id}:clinical_stage_iib_or_iii）。",
            )

    return [derived[k] for k in sorted(derived)]
