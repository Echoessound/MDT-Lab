"""Deterministic, source-traceable canonical readiness rules across public NSCLC cohorts.

Never reads `unplaced_records` or future events; every derived canonical boolean
records its exact `source_event_id`, `source_evidence_id`, and `rule_id`.
"""
from __future__ import annotations

from collections.abc import Callable
import math

from .engine import REQUIRED, current_fact_records, current_fact_values
from .schemas import ClinicalEvent, ResearchCase

CANONICAL_RULE_VERSION = "canonical-mdt-rules-v3"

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
_PLACEHOLDERS = {
    "", "-", "--", "unknown", "na", "n/a", "none", "null", "missing", "not tested", "not collected",
    "not available", "not reported", "not assessed", "not done", "pending", "indeterminate",
    "未知", "不详", "待定", "缺失", "未记录", "未检测", "待检测", "待判读", "待评估", "待报告", "未判读",
}
# Exact release vocabulary and unambiguous structured equivalents. Free-text
# substring matching cannot distinguish progression from an unresolved suspicion.
_PROGRESSION = {
    "首次报告进展", "既往已报告进展，本次出现新部位", "进展", "疾病进展", "确认进展", "已进展",
    "progression", "yes", "true", "progressed",
}
_NO_PROGRESSION = {
    "无疾病证据或无进展证据", "无进展", "未进展", "未见进展", "未见疾病进展", "无疾病进展",
    "no", "false", "no progression", "no_progression_recorded",
}
_PRIOR_PROGRESSION = {"既往已报告进展，本次无新部位"}
_ASSESSMENT_FIELDS = ("progression_assessment", "progression_status")
_ASSESSMENT_TYPES = {"follow_up", "progression", "recurrence"}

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


def _extension(event: ClinicalEvent) -> bool:
    return event.source == "research_scenario_generator" and bool(event.source_fields)


def _dependencies(key: str, field: str) -> tuple[str, ...]:
    if key == "imaging_complete" and field.startswith("lung_suv_peak_"):
        return ("pet_completed",)
    if key == "observation_reviewed" and field == "clinical_stage_iib_or_iii":
        return ("pathologically_proven_nsclc",)
    return ()


def expire_derived_markers(
    frozen: ResearchCase, groups: dict[str, list[ClinicalEvent]], *, replay_baseline: bool = False,
) -> None:
    """Recheck saved markers against the original facts, including those written by older releases."""
    if not any(_extension(event) for event in frozen.timeline):
        return
    pending = {}
    for key in sorted(FACT_LABELS_ZH.keys() & groups.keys()):
        markers = [event for event in groups[key] if _extension(event) and key in event.source_fields]
        if markers:
            pending[key] = markers
            direct = [event for event in groups[key] if event not in markers]
            if direct:
                groups[key] = direct
            else:
                del groups[key]
    if not pending:
        return

    # Never let a marker serve as its own justification. A new suggestion backed by a
    # different record may be offered separately, but it cannot validate the old one.
    support = {item["fact_key"]: item for item in _derive_from_records(frozen, groups, replay_baseline)}
    positions = {event.event_id: index for index, event in enumerate(frozen.timeline)}
    replaced = _superseded_ids(frozen)
    for key, markers in pending.items():
        item = support.get(key)
        if item is None:
            continue
        for marker in markers:
            if (marker.event_id not in replaced and marker.facts[key] is True
                    and marker.source_fields[key] == item["source_evidence_id"]
                    and positions[item["source_event_id"]] < positions[marker.event_id]):
                groups.setdefault(key, []).append(marker)


def _result_text(value: object) -> bool:
    return isinstance(value, str) and value.strip().casefold() not in _PLACEHOLDERS


def _assessment(value: object) -> str | None:
    if isinstance(value, str):
        normalized = value.strip().casefold()
        if normalized in _PROGRESSION:
            return "progression"
        if normalized in _NO_PROGRESSION:
            return "negative"
        if normalized in _PRIOR_PROGRESSION:
            return "prior"
    return None


def _image_field(event: ClinicalEvent, active: Callable[[str], bool]) -> str | None:
    """Choose the exact supporting field, including dependencies for a PET read."""
    facts = event.facts
    if facts.get("pet_completed") is False:
        return None
    quality = facts.get("image_quality")
    if (isinstance(quality, str) and quality.strip().casefold() in ADEQUATE_IMAGE_QUALITY
            and active("image_quality")):
        return "image_quality"
    if facts.get("pet_completed") is True and active("pet_completed"):
        for field in ("lung_suv_peak_assessment_1", "lung_suv_peak_assessment_2"):
            value = facts.get(field)
            if (type(value) is int or (type(value) is float and math.isfinite(value))) and active(field):
                return field
    if _result_text(facts.get("radiology_impression")) and active("radiology_impression"):
        return "radiology_impression"
    return None


def derive_cutoff_readiness(frozen: ResearchCase, *, replay_baseline: bool = False) -> list[dict]:
    """Derive supported booleans from a frozen prefix. Only pinned Mock replay uses v2 record scope."""
    return _derive_from_records(frozen, current_fact_records(frozen), replay_baseline)


def _derive_from_records(
    frozen: ResearchCase, current: dict[str, list[ClinicalEvent]], replay_baseline: bool,
) -> list[dict]:
    latest = current_fact_values(current)
    superseded = _superseded_ids(frozen)
    derived: dict[str, dict] = {}

    def active(event: ClinicalEvent, field: str) -> bool:
        return (field in latest and event in current[field] and event.event_id not in superseded
                and not _has_newer_missing_reason(current, field, event))

    def newest(kinds: set[str]) -> ClinicalEvent | None:
        # Do not fall through to a previous date after withdrawal of the latest record.
        day = None
        for event in reversed(frozen.timeline):
            if event.event_type in kinds and not _extension(event):
                if day is not None and event.occurred_at != day:
                    break
                day = event.occurred_at
                if event.event_id not in superseded:
                    return event
        return None

    def register(key: str, rule: str, source: ClinicalEvent, field: str, reason: str) -> None:
        if key in current or f"{key}_missing_reason" in current:
            return
        refs = [f"{source.event_id}:{name}" for name in (field, *_dependencies(key, field))]
        if superseded and any(
            event.event_id in superseded and _extension(event) and event.source_fields.get(key) == refs[0]
            for event in frozen.timeline
        ):
            return
        days = (frozen.timeline[-1].occurred_at - source.occurred_at).days
        timing = ""
        if key == "imaging_complete" and frozen.timeline[-1].event_type == "follow_up":
            timing = f"该影像记录距随访截点 {days} 天，是否适用于本次随访仍需人工核对。"
        derived[key] = {
            "fact_key": key,
            "fact_label": FACT_LABELS_ZH.get(key, key),
            "inferred_value": True,
            "confidence": "derived",
            "rule_id": rule,
            "source_event_id": source.event_id,
            "source_evidence_id": refs[0],
            "supporting_evidence_ids": refs,
            "source_age_days": days,
            "reason": f"{source.occurred_at} {reason}（{'、'.join(refs)}）。{timing}",
        }

    pathology = newest({"pathology"})
    hist = latest.get("histology")
    if isinstance(hist, str) and hist.strip().casefold() in PATHOLOGY_HISTOLOGIES:
        source = current["histology"][-1]
        if active(source, "histology"):
            if source is pathology:
                register("pathology_confirmed", "dated_pathology_histology_v1", source, "histology",
                         "病理事件载有明确组织学分型")
            elif source.event_type == "diagnosis" and pathology is None:
                register("pathology_confirmed", "dated_nsclc_histology_dx_v1", source, "histology",
                         "诊断事件载有明确组织学分型")

    proven = "pathologically_proven_nsclc"
    stage = "clinical_stage_iib_or_iii"
    if latest.get(proven) is True:
        source = current[proven][-1]
        if source.event_type == "observation" and active(source, proven):
            if pathology is None and "pathology_confirmed" not in derived:
                register("pathology_confirmed", "acrin_a0_path_proven_v1", source, proven,
                         "入组登记已核验组织学确诊 NSCLC")
            if ((replay_baseline or source is newest({"observation"}))
                    and type(source.facts.get(stage)) is bool and active(source, stage)):
                register("observation_reviewed", "baseline_enrollment_verified_v2", source, stage,
                         "同一入组记录载有明确分期核验项及病理确认")

    # The published extension searched the visible history for a qualifying
    # interpretation. A new scan or an inadequate new read now stops that search.
    if replay_baseline:
        images = [event for event in reversed(frozen.timeline)
                  if event.event_type == "imaging" and event.event_id not in superseded]
    else:
        latest_image = newest({"imaging"})
        images = [latest_image] if latest_image else []

    def eligible(image: ClinicalEvent, field: str) -> bool:
        if replay_baseline:
            return not _has_newer_missing_reason(current, field, image)
        return active(image, field)

    for image in images:
        field = _image_field(image, lambda key: eligible(image, key))
        if field:
            register("imaging_complete", "dated_imaging_interpretation_v2", image, field,
                     "该次影像有可核验的质量记录、定量结果或判读结论")
            break

    molecular = newest({"molecular_test"})
    if molecular:
        for field in ("egfr_status", "kras_status", "alk_status"):
            value = molecular.facts.get(field)
            if active(molecular, field) and (_result_text(value) or type(value) is bool):
                register("molecular_complete", "dated_molecular_panel_v2", molecular, field,
                         "本次分子检测载有可追溯位点结果")
                break

    procedure = newest({"procedure"})
    if procedure:
        for field in ("procedure_type", "path_proc_type", "surgery_site"):
            if _result_text(procedure.facts.get(field)) and active(procedure, field):
                register("procedure_record_complete", "dated_procedure_record_v2", procedure, field,
                         "本次手术或有创操作有明确记录")
                break

    treatment = newest({"treatment", "medication"})
    if treatment:
        if treatment.facts.get("radiotherapy_started") is True and active(treatment, "radiotherapy_started"):
            register("treatment_record_complete", "dated_treatment_record_v2", treatment, "radiotherapy_started",
                     "本次放疗执行记录已定位")
        else:
            for field in ("agent_name", "regimen_drugs"):
                if _result_text(treatment.facts.get(field)) and active(treatment, field):
                    register("treatment_record_complete", "dated_treatment_record_v2", treatment, field,
                             "本次系统治疗方案记录已定位")
                    break

    assessment = newest(_ASSESSMENT_TYPES)
    if replay_baseline and "progression_assessment" in current:
        assessment = current["progression_assessment"][-1]
    if assessment and assessment.event_type in _ASSESSMENT_TYPES:
        # Two aliases on the same day must agree. The event ID cannot resolve a contradiction.
        readings = {
            _assessment(event.facts[field])
            for field in _ASSESSMENT_FIELDS for event in current.get(field, ())
            if event.occurred_at == assessment.occurred_at and event.event_id not in superseded
            and event.event_type in _ASSESSMENT_TYPES
        }
        for field in _ASSESSMENT_FIELDS:
            result = _assessment(assessment.facts.get(field))
            if result and readings == {result} and active(assessment, field):
                register("follow_up_complete", "dated_followup_assessment_v2", assessment, field,
                         "随访评估记录含明确结论")
                if result == "progression":
                    register("progression_confirmed", "dated_progression_documented_v2", assessment, field,
                             "评估记录明确提示进展")
                break

    return [derived[key] for key in sorted(derived)]


def cutoff_requirements(frozen: ResearchCase, *, replay_baseline: bool = False) -> tuple[list[str], list[dict]]:
    """Use the same current facts and required fields for the workbench and custom workflows."""
    latest = current_fact_values(current_fact_records(frozen))
    missing = [key for key in REQUIRED[frozen.timeline[-1].event_type] if latest.get(key) is not True]
    inferred = derive_cutoff_readiness(frozen, replay_baseline=replay_baseline) if missing else []
    return missing, [item for item in inferred if item["fact_key"] in missing]
