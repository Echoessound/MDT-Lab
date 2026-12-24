"""Availability of registration-derived demographics in the ACRIN 6668 adapter."""

from datetime import date
import re

from .engine import freeze_context
from .schemas import ClinicalEvent, ResearchCase


SOURCE = "tcia_acrin_6668"
_ORIGIN = date(1960, 1, 1)
_RECORD = re.compile(r"A0_([0-9]{5})_register")
_VERSION = re.compile(r"ACRIN 6668 v2 / clinical file set ([12])")


def registration_event(case: ResearchCase) -> ClinicalEvent | None:
    """Resolve the A0 record from adapter provenance, never from a case-name prefix."""
    sources = [item for item in case.provenance if item.source_name.casefold() == SOURCE
               or _VERSION.fullmatch(item.dataset_version)]
    if not sources:
        return None
    if len(sources) != 1 or sources[0].source_name != SOURCE:
        raise ValueError("ACRIN 入组登记的来源声明不一致。")
    source = sources[0]
    version = _VERSION.fullmatch(source.dataset_version)
    if not version:
        raise ValueError("ACRIN 入组登记的来源文件集版本无法核验。")
    candidates = [e for e in case.timeline if e.source == SOURCE and
                  (e.event_id.startswith("A0_") or e.source_fields.get("offset_days") == "A0e17d")]
    if len(candidates) != 1 or source.synthetic:
        raise ValueError("ACRIN 缺少唯一的原始入组登记记录，无法核验资料可见时间。")
    event = candidates[0]
    match = _RECORD.fullmatch(event.event_id)
    day = event.facts.get("offset_days")
    if (not match or int(match[1]) < 2 or event.source_record_id != f"A0_{match[1]}"
            or event.event_type != "observation" or event.synthetic_extension
            or event.confidence != "source_record" or event.introduced_in_version != 1
            or event.source_fields.get("offset_days") != "A0e17d"
            or type(day) is not int or day != (event.occurred_at - _ORIGIN).days
            or event.original_timestamp not in (None, f"day {day:+d}")
            or event.source_record_locator != f"file-set-{version[1]}!A0.csv:line={int(match[1])}"):
        raise ValueError("ACRIN 入组登记的来源、行号或日期无法核验。")
    return event


def require_visible_registration(case: ResearchCase, trigger_event_id: str) -> None:
    """Do not create a new patient-bearing report before its source record is visible."""
    registration = registration_event(case)
    if registration is None:
        return
    frozen = freeze_context(case, trigger_event_id)
    if registration not in frozen.timeline:
        raise ValueError("ACRIN 截点尚不可见入组登记。报告包含登记年龄和性别，请选择登记已可见的截点。")
