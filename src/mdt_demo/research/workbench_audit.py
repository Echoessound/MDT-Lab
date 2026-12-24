"""Read-only checks on persisted workbench reports, separate from frozen batch audits."""

from .acrin_timing import registration_event
from .engine import freeze_context
from .schemas import ResearchCase
from .temporal_audit import _same_value, audit_temporal_boundary


def _failure(audit: dict, code: str, location: str, message: str) -> None:
    audit["checks"].append({"code": code, "status": "failed", "message": message})
    audit["leaked_items"].append({
        "check_code": code, "location": location, "item_id": location.split(".")[-1], "detail": message,
    })
    audit["passed"] = False
    audit["leaked_count"] = len(audit["leaked_items"])


def audit_workbench_report(original: ResearchCase, report: dict, *, run_id: str, trigger_event_id: str) -> dict:
    """Use the stored request as the cutoff, even if the report names a different one."""
    audit = audit_temporal_boundary(original, {**report, "trigger_event_id": trigger_event_id})
    expected = {
        "run_id": run_id, "case_id": original.case_id, "case_version": original.version,
        "trigger_event_id": trigger_event_id,
    }
    if any(not _same_value(report.get(key), value) for key, value in expected.items()):
        _failure(audit, "run_request_binding", "report",
                 "报告的运行编号、病例版本或触发事件与原请求不一致。已按原请求重建截点。")

    # The independent timeline check above also catches missing or altered A0 rows
    # in the report. A report cannot establish its own registration date.
    problems = []
    try:
        registration = registration_event(original)
    except ValueError:
        problems.append("原病例的 ACRIN 入组登记来源或日期无法核验。")
    else:
        if registration is None:
            return audit
        frozen = freeze_context(original, trigger_event_id)
        allowed = original.timeline[:audit["allowed_event_count"]]
        if registration not in allowed or registration not in frozen.timeline:
            problems.append("原请求截点尚不可见 ACRIN 入组登记，无法在该时点使用登记年龄和性别。")

    snapshot = report.get("case_snapshot")
    patient = snapshot.get("patient") if isinstance(snapshot, dict) else None
    if not _same_value(patient, original.patient.model_dump(mode="json")):
        problems.append("报告快照中的患者字段缺失，或其内容、类型与原病例版本不一致。")

    audit["audit_version"] += "+acrin-registration-v1"
    code = "acrin_registration_snapshot"
    if problems:
        _failure(audit, code, "case_snapshot.patient",
                 "".join(problems) + "本项仅核验报告快照，不能据此判断模型是否收到这些字段。")
    else:
        audit["checks"].append({
            "code": code, "status": "passed",
            "message": "按截点排序可见 ACRIN 入组登记，报告快照中的年龄和性别与原病例版本一致。",
        })
    return audit
