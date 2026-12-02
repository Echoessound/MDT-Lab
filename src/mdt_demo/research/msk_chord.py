"""Deterministic rule-based adapter for MSK-CHORD (cBioPortal longitudinal timeline ZIP)."""
from __future__ import annotations

from collections import defaultdict
import csv
from datetime import date, timedelta
import hashlib
import io
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from ..api_schemas import APIError
from .schemas import ResearchCase

MSK_ORIGIN = date(2000, 1, 1)
STAGE_ORDER = {
    "diagnosis": "10",
    "pathology": "20",
    "molecular_test": "25",
    "imaging": "30",
    "procedure": "40",
    "treatment": "50",
    "medication": "55",
    "follow_up": "60",
    "progression": "70",
}
MSK_MISSING = {"", "na", "n/a", "nan", "none", "null", "unknown", "not available", "not collected"}

MSK_PROVENANCE = {
    "source_name": "msk_chord_2024",
    "source_url": "https://www.cbioportal.org/study/summary?id=msk_chord_2024",
    "dataset_version": "MSK-CHORD-2024-v1",
    "license": "CC BY-NC-ND 4.0 (https://creativecommons.org/licenses/by-nc-nd/4.0/)",
    "synthetic": False,
    "mapping_version": "msk-chord-longitudinal-v2",
    "citation": "Jee et al. Automated real-world data integration improves cancer outcome prediction. Nature 2024.",
}


def _read_cbio_tsv(raw: bytes, required_cols: set[str]) -> list[tuple[int, dict[str, str]]]:
    stream = io.StringIO(raw.decode("utf-8-sig"), newline="")
    header_line_no = 0
    header: list[str] | None = None
    for line_no, line in enumerate(stream, 1):
        if line.strip() and not line.lstrip().startswith("#"):
            header_line_no = line_no
            header = [col.strip() for col in next(csv.reader([line], delimiter="\t"))]
            break
    if not header or not required_cols <= set(header):
        missing = sorted(required_cols - set(header or ()))
        raise ValueError(f"cBioPortal 表缺少必要列: {missing}")
    rows: list[tuple[int, dict[str, str]]] = []
    reader = csv.reader(stream, delimiter="\t")
    for values in reader:
        phys_line = header_line_no + reader.line_num
        if not values or (len(values) == 1 and not values[0].strip()) or values[0].lstrip().startswith("#"):
            continue
        if len(rows) >= 200_000 or len(values) > len(header):
            raise ValueError("MSK-CHORD 表格行数超限或列数不一致")
        padded = [v.strip() for v in values] + [""] * (len(header) - len(values))
        record = dict(zip(header, padded))
        if any(len(v) > 2000 for v in record.values()):
            raise ValueError("单个字段超过 2000 字符")
        rows.append((phys_line, record))
    return rows


def _offset_days(raw_val: str) -> int:
    num = float(raw_val)
    if not num.is_integer() or abs(num) > 40_000:
        raise ValueError(f"非法相对天数: {raw_val}")
    return int(num)


def build_msk_chord_sample_zip() -> bytes:
    """Build a compact, spec-compliant MSK-CHORD longitudinal ZIP template for testing & download."""
    buf = io.BytesIO()
    patient_tsv = "\n".join([
        "#Patient Identifier\tGender\tCurrent Age\tOverall Survival (Months)\tOverall Survival Status\tHighest Stage",
        "PATIENT_ID\tGENDER\tCURRENT_AGE_DEID\tOS_MONTHS\tOS_STATUS\tSTAGE_HIGHEST_RECORDED\tMDT_TEMPLATE_SYNTHETIC",
        "P-MSK-DEMO-001\tFemale\t63\t18.4\t0:LIVING\tStage IIIA\ttrue",
        "P-MSK-DEMO-002\tMale\t71\t11.2\t1:DECEASED\tStage IV\ttrue",
    ]) + "\n"
    sample_tsv = "\n".join([
        "PATIENT_ID\tSAMPLE_ID\tCANCER_TYPE\tCANCER_TYPE_DETAILED",
        "P-MSK-DEMO-001\tS-MSK-001\tNon-Small Cell Lung Cancer\tLUAD",
        "P-MSK-DEMO-002\tS-MSK-002\tNon-Small Cell Lung Cancer\tLUSC",
    ]) + "\n"
    diag_tsv = "\n".join([
        "PATIENT_ID\tSTART_DATE\tDX_DESCRIPTION\tSTAGE_CDM_DERIVED",
        "P-MSK-DEMO-001\t0\tAdenocarcinoma\tStage IIIA",
        "P-MSK-DEMO-002\t0\tSquamous cell carcinoma\tStage IV",
    ]) + "\n"
    specimen_tsv = "\n".join([
        "PATIENT_ID\tSTART_DATE\tSAMPLE_ID\tCVR_TUMOR_TYPE",
        "P-MSK-DEMO-001\t5\tS-MSK-001\tMSK-IMPACT",
        "P-MSK-DEMO-002\t3\tS-MSK-002\tMSK-IMPACT",
    ]) + "\n"
    surgery_tsv = "\n".join([
        "PATIENT_ID\tSTART_DATE\tSUBTYPE",
        "P-MSK-DEMO-001\t14\tLobectomy",
    ]) + "\n"
    treatment_tsv = "\n".join([
        "PATIENT_ID\tSTART_DATE\tAGENT\tSUBTYPE",
        "P-MSK-DEMO-001\t35\tOsimertinib\tTargeted",
        "P-MSK-DEMO-002\t18\tCarboplatin/Paclitaxel\tChemotherapy",
    ]) + "\n"
    progression_tsv = "\n".join([
        "PATIENT_ID\tSTART_DATE\tPROCEDURE_TYPE\tPROGRESSION",
        "P-MSK-DEMO-001\t120\tCT\tN",
        "P-MSK-DEMO-002\t95\tPET-CT\tY",
    ]) + "\n"
    with ZipFile(buf, "w") as zf:
        zf.writestr("msk_chord_2024/data_clinical_patient.txt", patient_tsv)
        zf.writestr("msk_chord_2024/data_clinical_sample.txt", sample_tsv)
        zf.writestr("msk_chord_2024/data_timeline_diagnosis.txt", diag_tsv)
        zf.writestr("msk_chord_2024/data_timeline_specimen.txt", specimen_tsv)
        zf.writestr("msk_chord_2024/data_timeline_surgery.txt", surgery_tsv)
        zf.writestr("msk_chord_2024/data_timeline_treatment.txt", treatment_tsv)
        zf.writestr("msk_chord_2024/data_timeline_progression.txt", progression_tsv)
    return buf.getvalue()


def read_msk_chord_zip(
    raw: bytes,
    digest: str,
    max_cases: int,
    warnings,
    rejected: list[dict],
    table_counts: dict[str, int],
) -> list[dict]:
    """Parse MSK-CHORD NSCLC longitudinal timelines with strict temporal isolation."""
    allowed_files = {
        "data_clinical_patient.txt",
        "data_clinical_sample.txt",
        "data_timeline_diagnosis.txt",
        "data_timeline_treatment.txt",
        "data_timeline_surgery.txt",
        "data_timeline_progression.txt",
        "data_timeline_specimen.txt",
    }
    raw_tables: dict[str, bytes] = {}
    try:
        with ZipFile(io.BytesIO(raw)) as zf:
            entries = zf.infolist()
            if len(entries) > 120:
                raise ValueError("ZIP 文件条目超过 120 项")
            expanded = 0
            for info in entries:
                p = PurePosixPath(info.filename)
                if p.is_absolute() or ".." in p.parts or "\\" in info.filename or info.flag_bits & 1:
                    raise ValueError("ZIP 含不允许的路径或加密条目")
                if info.is_dir() or p.name not in allowed_files:
                    continue
                if p.name in raw_tables:
                    raise ValueError(f"ZIP 内存在重复数据表 {p.name}")
                expanded += info.file_size
                if expanded > 240 * 1024 * 1024 or info.file_size > 120 * 1024 * 1024:
                    raise ValueError(f"{p.name} 解压体积超限")
                raw_tables[p.name] = zf.read(info)
        if not {"data_clinical_patient.txt", "data_clinical_sample.txt"} <= raw_tables.keys():
            raise ValueError("需要患者表和样本表以确认 NSCLC 子队列")
        patients = _read_cbio_tsv(raw_tables["data_clinical_patient.txt"], {"PATIENT_ID", "GENDER", "CURRENT_AGE_DEID"})
    except (BadZipFile, UnicodeError, ValueError, RuntimeError, OSError) as exc:
        raise APIError(422, "INVALID_DATASET_ZIP", f"MSK-CHORD 数据包校验失败：{exc}") from None

    table_counts["data_clinical_patient.txt"] = len(patients)
    nsclc_pids: set[str] = set()
    if "data_clinical_sample.txt" in raw_tables:
        samples = _read_cbio_tsv(raw_tables["data_clinical_sample.txt"], {"PATIENT_ID", "SAMPLE_ID", "CANCER_TYPE"})
        table_counts["data_clinical_sample.txt"] = len(samples)
        for _, row in samples:
            ctype = row.get("CANCER_TYPE", "").casefold()
            cdet = row.get("CANCER_TYPE_DETAILED", "").upper()
            if "non-small cell lung" in ctype or cdet in {"LUAD", "LUSC", "NSCLC"}:
                nsclc_pids.add(row["PATIENT_ID"])

    events_by_pid: dict[str, list[dict]] = defaultdict(list)

    def add_timeline_event(
        pid: str,
        table: str,
        line: int,
        kind: str,
        title: str,
        day_str: str,
        extra_facts: dict,
        source_cols: dict,
    ) -> None:
        day = _offset_days(day_str)
        seq_prefix = STAGE_ORDER.get(kind, "90")
        ev_hash = hashlib.sha256(f"{table}:{line}:{kind}:{day}".encode()).hexdigest()[:8]
        events_by_pid[pid].append({
            "event_id": f"E{seq_prefix}_{line:06d}_{ev_hash}",
            "occurred_at": (MSK_ORIGIN + timedelta(days=day)).isoformat(),
            "event_type": kind,
            "title": title,
            "facts": {"offset_days": day, **extra_facts},
            "source": MSK_PROVENANCE["source_name"],
            "source_record_id": f"{table.removesuffix('.txt')}_{line:06d}",
            "synthetic_extension": False,
            "confidence": "source_record",
            "introduced_in_version": 1,
            "original_timestamp": f"day {day:+d}",
            "source_record_locator": f"msk_chord_2024.zip!{table}:line={line}",
            "source_fields": {"offset_days": "START_DATE", **source_cols},
            "time_note": "按源表 START_DATE 记录相对天数，2000-01-01 为研究回放基准日。",
        })

    if "data_timeline_diagnosis.txt" in raw_tables:
        rows = _read_cbio_tsv(raw_tables["data_timeline_diagnosis.txt"], {"PATIENT_ID", "START_DATE"})
        table_counts["data_timeline_diagnosis.txt"] = len(rows)
        for line, r in rows:
            pid = r["PATIENT_ID"]
            if pid not in nsclc_pids or r["START_DATE"].lower() in MSK_MISSING:
                continue
            facts, cols = {}, {}
            if r.get("DX_DESCRIPTION", "").casefold() not in MSK_MISSING:
                facts["histology"], cols["histology"] = r["DX_DESCRIPTION"], "DX_DESCRIPTION"
            if r.get("STAGE_CDM_DERIVED") and r["STAGE_CDM_DERIVED"].lower() not in MSK_MISSING:
                facts["stage_dx"] = r["STAGE_CDM_DERIVED"]
                cols["stage_dx"] = "STAGE_CDM_DERIVED"
            add_timeline_event(pid, "data_timeline_diagnosis.txt", line, "diagnosis", "肿瘤初诊与分期登记", r["START_DATE"], facts, cols)

    if "data_timeline_specimen.txt" in raw_tables:
        rows = _read_cbio_tsv(raw_tables["data_timeline_specimen.txt"], {"PATIENT_ID", "START_DATE"})
        table_counts["data_timeline_specimen.txt"] = len(rows)
        for line, r in rows:
            pid = r["PATIENT_ID"]
            if pid not in nsclc_pids or r["START_DATE"].lower() in MSK_MISSING:
                continue
            facts, cols = {}, {}
            if r.get("SAMPLE_ID", "").casefold() not in MSK_MISSING:
                facts["sample_id"], cols["sample_id"] = r["SAMPLE_ID"], "SAMPLE_ID"
            add_timeline_event(
                pid,
                "data_timeline_specimen.txt",
                line,
                "molecular_test",
                "组织标本采样登记",
                r["START_DATE"],
                facts, cols,
            )

    if "data_timeline_surgery.txt" in raw_tables:
        rows = _read_cbio_tsv(raw_tables["data_timeline_surgery.txt"], {"PATIENT_ID", "START_DATE"})
        table_counts["data_timeline_surgery.txt"] = len(rows)
        for line, r in rows:
            pid = r["PATIENT_ID"]
            if pid not in nsclc_pids or r["START_DATE"].lower() in MSK_MISSING:
                continue
            proc_type = r.get("SUBTYPE", "")
            add_timeline_event(
                pid,
                "data_timeline_surgery.txt",
                line,
                "procedure",
                "手术或操作登记",
                r["START_DATE"],
                {"procedure_type": proc_type} if proc_type.casefold() not in MSK_MISSING else {},
                {"procedure_type": "SUBTYPE"} if proc_type.casefold() not in MSK_MISSING else {},
            )

    if "data_timeline_treatment.txt" in raw_tables:
        rows = _read_cbio_tsv(raw_tables["data_timeline_treatment.txt"], {"PATIENT_ID", "START_DATE"})
        table_counts["data_timeline_treatment.txt"] = len(rows)
        for line, r in rows:
            pid = r["PATIENT_ID"]
            if pid not in nsclc_pids or r["START_DATE"].lower() in MSK_MISSING:
                continue
            agent = r.get("AGENT", "")
            add_timeline_event(
                pid,
                "data_timeline_treatment.txt",
                line,
                "treatment",
                "治疗开始",
                r["START_DATE"],
                {"agent_name": agent} if agent.casefold() not in MSK_MISSING else {},
                {"agent_name": "AGENT"} if agent.casefold() not in MSK_MISSING else {},
            )

    if "data_timeline_progression.txt" in raw_tables:
        rows = _read_cbio_tsv(raw_tables["data_timeline_progression.txt"], {"PATIENT_ID", "START_DATE"})
        table_counts["data_timeline_progression.txt"] = len(rows)
        for line, r in rows:
            pid = r["PATIENT_ID"]
            if pid not in nsclc_pids or r["START_DATE"].lower() in MSK_MISSING:
                continue
            flag = r.get("PROGRESSION", "").casefold()
            positive = {"yes", "y", "true", "1", "progression"}
            negative = {"no", "n", "false", "0"}
            known = flag in positive | negative
            facts, cols = {}, {}
            if r.get("PROCEDURE_TYPE", "").casefold() not in MSK_MISSING:
                facts["modality"], cols["modality"] = r["PROCEDURE_TYPE"], "PROCEDURE_TYPE"
            if known:
                facts["radiology_impression"], cols["radiology_impression"] = r["PROGRESSION"], "PROGRESSION"
            add_timeline_event(pid, "data_timeline_progression.txt", line, "imaging",
                               "影像评估登记", r["START_DATE"], facts, cols)
            if not known:
                continue
            is_prog = flag in positive
            add_timeline_event(
                pid,
                "data_timeline_progression.txt",
                line,
                "progression" if is_prog else "follow_up",
                "影像证实疾病进展" if is_prog else "纵向随访评估（未见进展）",
                r["START_DATE"],
                {"progression_status": "progression" if is_prog else "no_progression_recorded"},
                {"progression_status": "PROGRESSION"},
            )

    provenance = {**MSK_PROVENANCE, "artifact_sha256": digest, "artifact_name": "msk_chord_2024.zip"}
    cases: list[dict] = []
    seen_pids: set[str] = set()
    for line, prow in sorted(patients, key=lambda x: x[1]["PATIENT_ID"]):
        if len(cases) >= max_cases:
            break
        pid = prow["PATIENT_ID"]
        if pid in seen_pids:
            warnings["已忽略重复 PATIENT_ID 行。"] += 1
            continue
        seen_pids.add(pid)
        if pid not in nsclc_pids:
            continue
        case_id = f"MSK-CHORD-{pid}"
        try:
            timeline = sorted(events_by_pid.get(pid, []), key=lambda e: (e["occurred_at"], e["event_id"]))
            if not timeline or len(timeline) > 1000:
                raise ValueError("无有效带日期事件或单患者事件超 1000 条")
            age = int(round(float(prow["CURRENT_AGE_DEID"])))
            sex_raw = prow["GENDER"].strip().casefold()
            sex = "male" if sex_raw in {"m", "male"} else "female" if sex_raw in {"f", "female"} else "unknown"

            retro_facts = {
                k.lower(): prow[k]
                for k in ("OS_STATUS", "OS_MONTHS", "SMOKING_PREDICTIONS_3_CLASSES", "STAGE_HIGHEST_RECORDED")
                if prow.get(k, "").strip().lower() not in MSK_MISSING
            }
            unplaced = []
            if retro_facts:
                unplaced.append({
                    "record_id": f"retro_{pid}",
                    "title": "无可用报告时间戳的回顾性生存与最高分期汇总",
                    "facts": retro_facts,
                    "source": provenance["source_name"],
                    "source_record_id": pid,
                    "source_record_locator": f"msk_chord_2024.zip!data_clinical_patient.txt:line={line}",
                    "source_fields": {k: k.upper() for k in retro_facts},
                })

            synthetic = prow.get("MDT_TEMPLATE_SYNTHETIC") == "true"
            case_source = provenance
            if synthetic:
                case_source = {**provenance, "source_name": "mdt_msk_chord_template", "synthetic": True,
                               "dataset_version": "MDT format example v1", "source_url": None,
                               "license": "项目自建合成示例", "citation": "MDT Lab MSK-CHORD 格式示例"}
                for entry in [*timeline, *unplaced]:
                    entry["source"] = case_source["source_name"]
            cases.append(ResearchCase.model_validate({
                "case_id": case_id,
                "title": f"{age}岁{'男性' if sex == 'male' else '女性' if sex == 'female' else '患者'} · MSK-CHORD 纵向 NSCLC 队列",
                "disease": "非小细胞肺癌（MSK-CHORD 公开纵向队列）",
                "case_kind": "synthetic" if synthetic else "public_research",
                "version": 1,
                "patient": {"age": age, "sex": sex},
                "current_question": "截至当前纵向病程截点，四专科所需诊断、病理/分子、影像与治疗记录是否齐备且一致？",
                "timeline": timeline,
                "provenance": [case_source],
                "unplaced_records": unplaced,
                "data_notes": [
                    "按源表 START_DATE 的相对天数回放，2000-01-01 是显示基准。",
                    "回顾性总生存结局与最高分期严格隔离在 unplaced_records，运行冻结自动清空以防未来泄漏。",
                ],
            }).model_dump(mode="json"))
        except Exception as exc:
            rejected.append({"case_id": case_id[:80], "reason": str(exc)[:160]})
    return cases
