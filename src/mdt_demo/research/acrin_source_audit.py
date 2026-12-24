"""Check supplied ACRIN dev cases directly against the pinned TCIA forms.

This is a source reconciliation, not a prompt builder. The caller binds the dev
scope. No patient records, source rows or newly reconstructed cases are returned.
"""

from collections import Counter
import csv
from datetime import date
import hashlib
from io import BytesIO, TextIOWrapper
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .schemas import ResearchCase


# Independent pins and column rules. Do not generate expectations using the adapter.
_ZIP_SHA256 = {
    1: "f788dd16488900a3aab35b2c24699e5c2841aa8031e928a8fced9d8edf0ab8ee",
    2: "308918c4b6eb1b619cb82019c792bccbf8539a50d7f1e4b4cd5587dabeff8035",
}
_COLUMNS = {
    "A0": "cn A0e17d entryage a0e11 a0e34 a0e36",
    "IM": "cn rec ime1 ime5 IMe10d IMe11d ime12 ime18 ime43",
    "T1": "cn rec t1e1 T1e2d T1e3d",
    "F1": "cn rec F1e1d f1e8",
}
_YES_NO = {"1": False, "2": True, "": None}
_PHASE = {"1": "治疗前", "2": "治疗后", "": None}
_QUALITY = {"1": "充分", "2": "欠佳", "3": "充分", "4": "欠佳", "5": "不足", "": None}
_PROGRESSION = {
    "1": "无疾病证据或无进展证据", "2": "首次报告进展",
    "3": "既往已报告进展，本次无新部位", "4": "既往已报告进展，本次出现新部位", "": None,
}


def _requirements(form, row):
    """Each selected row must account for its dated event(s) and only their own fields."""
    if form == "A0":
        yield "register", "observation", "试验入组登记", "A0e17d", {
            "pathologically_proven_nsclc": ("a0e34", _YES_NO[row["a0e34"]]),
            "clinical_stage_iib_or_iii": ("a0e36", _YES_NO[row["a0e36"]]),
        }
    elif form == "IM":
        if row["ime1"] == "1":
            yield "receipt", "observation", "收到 PET 未完成记录", "rec", {"pet_completed": ("ime1", False)}
            return
        if row["ime1"] != "2" or int(row["IMe10d"]) > int(row["IMe11d"]):
            raise ValueError
        phase = _PHASE[row["ime5"]]
        scan = {"pet_completed": ("ime1", True), "pet_phase": ("ime5", phase)}
        yield "1_scan", "imaging", f"{phase or ''} FDG-PET 检查".strip(), "IMe10d", scan
        yield "2_read", "imaging", f"{phase or ''} PET 本地判读".strip(), "IMe11d", {
            **scan, "image_quality": ("ime12", _QUALITY[row["ime12"]]),
            "lung_suv_peak_assessment_1": ("ime18", float(row["ime18"]) if row["ime18"] else None),
            "lung_suv_peak_assessment_2": ("ime43", float(row["ime43"]) if row["ime43"] else None),
        }
    elif form == "T1":
        if row["t1e1"] == "1":
            yield "receipt", "observation", "收到放疗未开始记录", "rec", {"radiotherapy_started": ("t1e1", False)}
            return
        if row["t1e1"] != "2":
            raise ValueError
        started = {"radiotherapy_started": ("t1e1", True)}
        yield "first", "treatment", "首次放疗", "T1e2d", started
        yield "last", "treatment", "末次放疗", "T1e3d", started
    elif form == "F1":
        if int(row["F1e1d"]) > int(row["rec"]):
            raise ValueError
        yield "receipt", "follow_up", "收到临床随访表", "rec", {
            "assessment_offset_days": ("F1e1d", int(row["F1e1d"])),
            "progression_assessment": ("f1e8", _PROGRESSION[row["f1e8"]]),
        }


def _check_row(case, pending, number, form, line, row, counts):
    if form == "A0":
        if (type(case.patient.age) is not int or case.patient.age != int(row["entryage"])
                or case.patient.sex != {"1": "male", "2": "female"}[row["a0e11"]]):
            raise ValueError
    record = f"{form}_{line:05d}"
    for suffix, kind, title, column, fields in _requirements(form, row):
        event = pending.pop(f"{record}_{suffix}")
        day = int(row[column])
        expected = {name: pair for name, pair in fields.items() if pair[1] is not None}
        expected["offset_days"] = (column, day)
        if (event.source != "tcia_acrin_6668" or event.source_record_id != record
                or event.source_record_locator != f"file-set-{number}!{form}.csv:line={line}"
                or event.confidence != "source_record" or event.synthetic_extension is not False
                or type(event.introduced_in_version) is not int or event.introduced_in_version != 1
                or event.title != title or event.event_type != kind
                or (event.occurred_at - date(1960, 1, 1)).days != day
                or event.original_timestamp != f"day {day:+d}"
                or event.time_note != f"{form}.{column} 相对 TCIA 去标识基准日的天数，仅精确到日。"
                or event.source_fields != {name: pair[0] for name, pair in expected.items()}
                or event.facts.keys() != expected.keys()
                or any(type(event.facts[k]) is not type(v) or event.facts[k] != v
                       for k, (_, v) in expected.items())):
            raise ValueError
        counts[f"{form}.{suffix}"] += 1


def _check_archive(raw, number, cases, counts, radiotherapy):
    pending = {cid: {event.event_id: event for event in case.timeline} for cid, case in cases.items()}
    if any(len(pending[cid]) != len(case.timeline) for cid, case in cases.items()):
        raise ValueError
    registered = set()
    prefix = "6668" if number == 1 else "6668HB"
    directory = f"ACRIN {prefix} NSCLC FDG PET - ACRIN Data TCIA Anonymized"
    with ZipFile(BytesIO(raw)) as archive:
        for form, columns in _COLUMNS.items():
            name = f"{directory}/{form}.csv"
            if archive.namelist().count(name) != 1:
                raise ValueError
            with archive.open(name) as stream:
                reader = csv.DictReader(TextIOWrapper(stream, encoding="latin1", newline=""), strict=True)
                header = reader.fieldnames or []
                if len(set(header)) != len(header) or not set(columns.split()).issubset(header):
                    raise ValueError
                for row in reader:
                    cid = f"ACRIN-6668-{int(row['cn']):03d}"
                    if cid not in cases:
                        continue
                    if None in row or None in row.values():
                        raise ValueError
                    if form == "A0":
                        if cid in registered:
                            raise ValueError
                        registered.add(cid)
                    _check_row(cases[cid], pending[cid], number, form, reader.line_num, row, counts)
                    if form == "T1" and row["t1e1"] == "2":
                        # A faithful transcription can still contain a reversed source pair.
                        days = int(row["T1e3d"]) - int(row["T1e2d"])
                        radiotherapy["reversed" if days < 0 else "same_day" if days == 0 else "ordered"] += 1
    if registered != cases.keys() or any(pending.values()):
        raise ValueError


def audit_source_events(cases: list[ResearchCase], cache_dir: Path) -> dict:
    """Reconcile the v1 dev release. Fail closed for missing paired dates or unknown codes."""
    groups = {1: {}, 2: {}}
    versions = {f"ACRIN 6668 v2 / clinical file set {n}": n for n in groups}
    if not cases or len({case.case_id for case in cases}) != len(cases):
        raise ValueError("ACRIN 原表核验需要非空且不重复的开发病例。")
    for case in cases:
        if (type(case.version) is not int or case.version != 1 or case.case_kind != "public_research"
                or case.unplaced_records or len(case.provenance) != 1
                or case.provenance[0].source_name != "tcia_acrin_6668" or case.provenance[0].synthetic is not False
                or case.provenance[0].dataset_version not in versions):
            raise ValueError("ACRIN 原表核验仅接受原始文件集的初始公开病例版本。")
        groups[versions[case.provenance[0].dataset_version]][case.case_id] = case
    counts = Counter()
    radiotherapy = dict.fromkeys(("reversed", "same_day", "ordered"), 0)
    fingerprints = {}
    for number, group in groups.items():
        filename = f"acrin_6668_set{number}.zip"
        try:
            raw = (cache_dir / filename).read_bytes()
        except OSError:
            raise ValueError("ACRIN 临床原包缺失或不可读。") from None
        fingerprints[filename] = hashlib.sha256(raw).hexdigest()
        if fingerprints[filename] != _ZIP_SHA256[number]:
            raise ValueError("ACRIN 临床原包 SHA-256 不符。")
        if group:
            try:
                _check_archive(raw, number, group, counts, radiotherapy)
            except (BadZipFile, OSError, csv.Error, ValueError, KeyError, TypeError, OverflowError):
                raise ValueError("ACRIN 原表与开发病例的登记、事件、日期、来源或事实不一致。") from None
    return {
        "zip_sha256": fingerprints,
        "families_by_file_set": {str(n): len(group) for n, group in groups.items()},
        "families": len(cases), "events": sum(counts.values()),
        "demographics_verified": counts["A0.register"], "events_by_kind": dict(sorted(counts.items())),
        "radiotherapy_pairs": {"total": sum(radiotherapy.values()), **radiotherapy},
    }
