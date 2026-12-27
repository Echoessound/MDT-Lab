"""Render two separate reviewer ZIPs from audited, cutoff-only ACRIN development materials."""

import csv
from datetime import date
import io
import json
from pathlib import Path
import re

from mdt_demo.research import blind_csv
from scripts import prepare_acrin_calibration as calibration
from scripts.build_acrin_6668_sample import PROGRESSION, QUALITY


_HANDBOOK = Path(__file__).resolve().parents[1] / "docs/开发集盲标手册.md"
_TASKS = "dev_tasks.jsonl"
_EVENT_KEYS = {"event_id", "occurred_at", "event_type", "title", "facts"}
# ACRIN v1 has no open-ended clinical text fields. Never pass arbitrary new
# columns (such as reviewer notes or model outputs) through to the guide.
_FACT_TYPES = {
    "offset_days": int, "assessment_offset_days": int,
    "pathologically_proven_nsclc": bool, "clinical_stage_iib_or_iii": bool,
    "pet_completed": bool, "radiotherapy_started": bool,
    "lung_suv_peak_assessment_1": float, "lung_suv_peak_assessment_2": float,
}
_CATEGORIES = {
    "pet_phase": {"治疗前", "治疗后"}, "image_quality": set(QUALITY.values()),
    "progression_assessment": set(PROGRESSION.values()),
}
ACRIN_FACT_KEYS = frozenset(_FACT_TYPES) | frozenset(_CATEGORIES)


def _validate_events(events):
    previous = None
    for event in events:
        if (event.keys() != _EVENT_KEYS or event["event_type"] not in calibration.TRIGGERS
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", event["event_id"])
                or not re.fullmatch(r"[\w ()（）-]+", event["title"])):
            raise ValueError("盲标事件包含未经审核的字段或格式。")
        day = date.fromisoformat(event["occurred_at"])
        key = day, event["event_id"]
        if day.isoformat() != event["occurred_at"] or (previous and key <= previous):
            raise ValueError("盲标事件顺序与冻结时间线不符。")
        previous = key
        facts = event["facts"]
        if ("offset_days" not in facts or not facts.keys() <= ACRIN_FACT_KEYS
                or any(type(facts[k]) is not _FACT_TYPES[k] for k in facts.keys() & _FACT_TYPES.keys())
                or any(facts[k] not in _CATEGORIES[k] for k in facts.keys() & _CATEGORIES.keys())):
            raise ValueError("盲标事实不属于已审核的 ACRIN 映射。")


def review_packets(tasks: list[dict]) -> dict[str, bytes]:
    """The caller binds the dev split, family allocation and frozen input hashes before rendering."""
    if not isinstance(tasks, list):
        raise ValueError("独立评阅需要一批已核验的开发任务。")
    try:
        raw = "".join(json.dumps(task, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
                      for task in tasks).encode()
        # Use precisely the bytes the downstream adjudicator will parse, including task order.
        checked = blind_csv._parse_blind_tasks(blind_csv._Input(_TASKS, raw))
        for task in checked.values():
            _validate_events(task["events"])
    except (ValueError, TypeError):
        raise ValueError("开发盲标任务的字段、编号、事件或材料指纹无效。") from None

    guide = calibration._instructions(checked, _HANDBOOK.read_text(encoding="utf-8"))
    csv_text = io.StringIO(newline="")
    writer = csv.DictWriter(csv_text, fieldnames=blind_csv.BLANK_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for sid, task in checked.items():
        writer.writerow({"scenario_id": sid, "input_sha256": task["input_sha256"]})
    blank = csv_text.getvalue().encode()
    return {
        _TASKS: raw,
        **{f"ACRIN_pilot_{label}.zip": calibration._review_zip(label, _TASKS, raw, guide, blank)
           for label in ("A", "B")},
    }
