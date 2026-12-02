"""Map selected fields of NLST IDC and locally supplied GENIE BPC clinical tables."""
import csv
import hashlib
import io
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path
from zipfile import ZipFile

from .schemas import ResearchCase

ORIGIN = date(2000, 1, 1)
NLST_SHA = "11d3d388315dbfd9757d1cb27f1ba385a537a2b5b9d07452987c780f09f344f1"
NLST = {
    "source_name": "nlst_idc", "dataset_version": "NLST IDC 2021-05-27",
    "source_url": "https://www.cancerimagingarchive.net/collection/nlst/",
    "license": "CC BY 4.0", "citation": "National Lung Screening Trial. TCIA. DOI: 10.7937/TCIA.HMQ8-J677",
    "mapping_version": "nlst-screen-diagnosis-v1", "synthetic": False,
}
GENIE = {
    "source_name": "genie_bpc_nsclc", "dataset_version": "GENIE BPC NSCLC 2.0-public",
    "source_url": "https://aacrprojectgenie.org/data/bpc-nsclc-v2-0-public/",
    "license": "AACR Project GENIE data use terms accepted through Synapse",
    "citation": "AACR Project GENIE BPC Core Team. Clin Cancer Res 2023. DOI: 10.1158/1078-0432.CCR-23-0580",
    "mapping_version": "genie-bpc-relative-v1", "synthetic": False,
}


def day_value(text):
    number = float(text)
    if not number.is_integer() or abs(number) > 60000:
        raise ValueError("无效的相对天数")
    return int(number)


STAGE_PREFIX = {
    "diagnosis": "10",
    "pathology": "20",
    "procedure": "22",
    "molecular_test": "25",
    "imaging": "30",
    "treatment": "50",
    "medication": "55",
    "follow_up": "60",
}


def event(source, table, line, key, kind, title, day, column, anchor, facts=None):
    facts = facts or {}
    # NLST's published v1 identifiers are referenced by existing cases and audits.
    event_id = f"{key}_{line}" if source["source_name"] == NLST["source_name"] else f"E{STAGE_PREFIX.get(kind, '90')}_{key}_{line:06d}"
    return {
        "event_id": event_id,
        "occurred_at": (ORIGIN + timedelta(days=day)).isoformat(),
        "event_type": kind, "title": title, "source": source["source_name"],
        "facts": {"offset_days": day, **facts}, "source_fields": {"offset_days": column, **{k: k for k in facts}},
        "source_record_id": f"{key}_{line}", "source_record_locator": f"{table}:line={line}",
        "original_timestamp": f"day {day:+d}", "time_note": f"以{anchor}为相对第 0 天，2000-01-01 仅用于回放。",
        "synthetic_extension": False, "confidence": "source_record",
    }


def unplaced(source, table, line, key, row, columns):
    facts = {column: row[column] for column in columns if row.get(column, "").strip() not in ("", "NA")}
    if not facts:
        return []
    return [{"record_id": f"{key}_{line}", "title": "无报告可用日期的来源字段", "facts": facts,
             "source": source["source_name"], "source_record_id": f"{key}_{line}",
             "source_record_locator": f"{table}:line={line}", "source_fields": {k: k for k in facts}}]


def clinical_case(case_id, title, patient, timeline, source, records):
    return ResearchCase.model_validate({
        "case_id": case_id, "case_kind": "public_research", "disease": title, "title": title,
        "patient": patient, "current_question": "截至当前截点，可以引用哪些记录，哪些资料仍需补充？",
        "timeline": timeline, "provenance": [source], "unplaced_records": records,
    }).model_dump(mode="json")


def read_nlst(raw, digest, limit, warnings, rejected, table_counts):
    # This release has nested ZIPs and dictionaries. Only the pinned release is expanded.
    if hashlib.sha256(raw).hexdigest() != NLST_SHA:
        raise ValueError("NLST 公开包 SHA-256 与 2021-05-27 版不符")
    source = {**NLST, "artifact_sha256": digest, "artifact_name": "nlst_idc_20210527.zip"}
    with ZipFile(io.BytesIO(raw)) as outer:
        delivery = outer.read("nlst_780/nlst780.idc.delivery.052821.zip")
    with ZipFile(io.BytesIO(delivery)) as archive:
        def rows(name):
            with ZipFile(io.BytesIO(archive.read(name + ".zip"))) as inner, inner.open(name) as raw_table:
                reader = csv.DictReader(io.TextIOWrapper(raw_table, encoding="utf-8-sig"))
                for row in reader:
                    table_counts[name] = table_counts.get(name, 0) + 1
                    yield reader.line_num, row
        cancers = defaultdict(list)
        cancer_table = "nlst_780_canc_idc_20210527.csv"
        for line, row in rows(cancer_table):
            cancers[row["pid"]].append((line, row))
        patients = "nlst_780_prsn_idc_20210527.csv"
        results = []
        for line, row in rows(patients):
            pid = row["pid"]
            if pid not in cancers or len(results) >= limit:
                continue
            case_id = f"NLST-{pid}"
            try:
                timeline = []
                records = unplaced(source, patients, line, "screens", row, ["scr_res0", "scr_res1", "scr_res2"])
                for index in range(3):
                    col = f"scr_days{index}"
                    if row[col]:
                        timeline.append(event(source, patients, line, f"screen{index}", "imaging",
                                              f"第 {index + 1} 轮肺癌筛查", day_value(row[col]), col, "随机入组日"))
                for number, diagnosis in cancers[pid]:
                    if diagnosis["candx_days"]:
                        timeline.append(event(source, cancer_table, number, "dx", "diagnosis", "肺癌诊断记录",
                                              day_value(diagnosis["candx_days"]), "candx_days", "随机入组日"))
                    records.extend(unplaced(source, cancer_table, number, "cancer", diagnosis,
                                            ["lc_morph", "clinical_stag", "path_stag", "stage_sum"]))
                patient = {"age": int(row["age"]), "sex": {"1": "male", "2": "female"}.get(row["gender"], "unknown")}
                results.append(clinical_case(case_id, "肺部筛查研究", patient, timeline, source, records))
            except ValueError as exc:
                rejected.append({"case_id": case_id, "reason": str(exc).splitlines()[0]})
        table_counts["cancer_patient_ids"] = len(cancers)
    return results


GENIE_PATIENT = "patient_level_dataset.csv"
GENIE_INDEX = "cancer_level_dataset_index.csv"
# (file, date column, event key, type, title, context columns available at the event).
GENIE_EVENTS = (
    ("imaging_level_dataset.csv", "dx_scan_days", "scan", "imaging", "影像检查", ("image_scan_type",)),
    ("pathology_report_level_dataset.csv", "dx_path_proc_days", "proc", "procedure", "病理取材", ("path_proc_type",)),
    ("med_onc_note_level_dataset.csv", "dx_md_visit_days", "visit", "follow_up", "肿瘤科就诊", ()),
    ("regimen_cancer_level_dataset.csv", "dx_reg_start_int", "reg", "treatment", "治疗方案开始", ()),
    ("cancer_panel_test_level_dataset.csv", "dx_cpt_rep_days", "panel", "molecular_test", "测序报告记录", ()),
)


def read_genie(directory: Path):
    """Read the user's licensed export, using the first index diagnosis as the time origin."""
    required = {GENIE_PATIENT, GENIE_INDEX}
    optional = {spec[0] for spec in GENIE_EVENTS}
    tables, hashes = {}, {}
    for name in sorted(required | optional):
        path = directory / name
        if not path.is_file() and name in optional:
            continue
        raw = path.read_bytes()
        hashes[name] = hashlib.sha256(raw).hexdigest()
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        needed = {"record_id", "cohort"}
        if name == GENIE_INDEX:
            needed.update(("first_index_ca_days", "ca_seq", "age_dx"))
        if name == GENIE_PATIENT:
            needed.add("naaccr_sex_code")
        for filename, col, *_ in GENIE_EVENTS:
            if name == filename:
                needed.add(col)
                if filename in ("regimen_cancer_level_dataset.csv", "cancer_panel_test_level_dataset.csv"):
                    needed.add("ca_seq")
        if not needed <= set(reader.fieldnames or ()):
            raise ValueError(f"GENIE v2.0 {name} 缺少列 {sorted(needed - set(reader.fieldnames or ()))!r}")
        tables[name] = []
        for row in reader:
            if row["cohort"] != "NSCLC" or not row["record_id"]:
                raise ValueError(f"GENIE {name} 第 {reader.line_num} 行缺少 NSCLC 队列或患者编号")
            tables[name].append((reader.line_num, row))
    digest = hashlib.sha256("".join(f"{n}:{h}\n" for n, h in hashes.items()).encode()).hexdigest()
    source = {**GENIE, "artifact_sha256": digest, "artifact_name": "GENIE BPC NSCLC clinical CSV manifest"}
    patients = {}
    for _, row in tables[GENIE_PATIENT]:
        if not row["record_id"] or row["record_id"] in patients:
            raise ValueError("GENIE 患者编号为空或重复")
        patients[row["record_id"]] = row
    timelines, unplaced_rows, index = defaultdict(list), defaultdict(list), {}
    for line, row in tables[GENIE_INDEX]:
        raw_first_days = row["first_index_ca_days"].strip()
        # The official v2 dictionary leaves this field blank for the first index
        # cancer. Some exports encode day zero explicitly for a single primary.
        # A zero interval alone could describe a different same-day tumour.
        if raw_first_days and not (raw_first_days in ("0", "0.0") and row["ca_seq"] in ("0", "0.0")):
            continue
        pid = row["record_id"]
        if pid in index or pid not in patients:
            raise ValueError("GENIE 首次索引肿瘤无法唯一关联患者")
        index[pid] = row
        timelines[pid].append(event(source, GENIE_INDEX, line, "dx", "diagnosis", "索引肿瘤诊断",
                                    0, "first_index_ca_days", "首次索引肿瘤诊断"))
        unplaced_rows[pid].extend(unplaced(source, GENIE_INDEX, line, "dx", row, ["stage_dx", "naaccr_histology_cd"]))
    skipped_dates = 0
    for name, col, key, kind, title, fields in GENIE_EVENTS:
        for line, row in tables.get(name, ()):
            pid = row["record_id"]
            if pid not in index:
                continue
            if key in ("reg", "panel") and row.get("ca_seq") != index[pid]["ca_seq"]:
                continue
            if row[col].strip() in ("", "NA"):
                skipped_dates += 1
                continue
            values = {k: row[k] for k in fields if row.get(k) and row[k] != "NA"}
            timelines[pid].append(event(source, name, line, key, kind, title, day_value(row[col]),
                                        col, "首次索引肿瘤诊断", values))
    accepted, rejected = [], []
    for pid in sorted(patients):
        case_id = f"GENIE-BPC-{pid}"
        try:
            if pid not in index:
                raise ValueError("缺少首次索引肿瘤")
            age = float(index[pid]["age_dx"])
            if not age.is_integer():
                raise ValueError("诊断年龄未提供整岁")
            sex = patients[pid]["naaccr_sex_code"].lower()
            patient = {"age": int(age), "sex": sex if sex in ("male", "female") else "unknown"}
            accepted.append(clinical_case(case_id, "非小细胞肺癌", patient, timelines[pid], source, unplaced_rows[pid]))
        except ValueError as exc:
            rejected.append({"case_id": case_id, "reason": str(exc).splitlines()[0]})
    return accepted, rejected, hashes, {**{n: len(r) for n, r in tables.items()}, "undated_event_rows": skipped_dates}
