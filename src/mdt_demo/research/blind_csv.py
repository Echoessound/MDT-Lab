"""Offline CSV validation, inter-rater agreement, and consensus adjudication export."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from pydantic import ValidationError

from . import blind_review
from .adjudication import (
    DEFAULT_PROTOCOL_VERSION,
    AdjudicationInput,
    MultiRaterSubmissionInput,
    _dedup_clean,
    compute_agreement_report,
    detect_disagreement_types,
)
from .cohort_freeze import inside_frozen_cohort
from .experiments import SCENARIO_ID

BLANK_COLUMNS: tuple[str, ...] = (
    "scenario_id",
    "input_sha256",
    "annotator_id",
    "protocol_version",
    "expected_decision",
    "required_agents",
    "evidence_ids",
    "missing_fields",
    "expected_conflicts",
    "rationale",
)

ADJUDICATION_COLUMNS: tuple[str, ...] = (
    "scenario_id",
    "input_sha256",
    "disagreement_types",
    "rater_summaries",
    "adjudicator_id",
    "protocol_version",
    "expected_decision",
    "required_agents",
    "evidence_ids",
    "missing_fields",
    "expected_conflicts",
    "adjudication_rationale",
)


def _atomic_write_text(target: Path, text: str) -> None:
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False, newline="\n") as fp:
            tmp = Path(fp.name)
            fp.write(text)
        os.replace(tmp, target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _parse_list_cell(raw: str | None, *, allow_comma: bool) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list):
            raise ValueError("列表单元格 JSON 必须是数组。")
        return _dedup_clean([str(item) for item in parsed])
    pattern = r"[;|,\n]+" if allow_comma else r"[;|\n]+"
    return _dedup_clean(re.split(pattern, text))


def _scenario_identity(scenario_id: str) -> tuple[str, int, str]:
    match = SCENARIO_ID.fullmatch(scenario_id)
    if not match:
        raise ValueError(f"场景编号格式无效：{scenario_id!r}")
    case_id, version, event_id = match.groups()
    return case_id, int(version), event_id


def load_blind_tasks(tasks_path: Path) -> dict[str, dict]:
    """Load and fingerprint-verify blind-review JSONL tasks."""
    tasks: dict[str, dict] = {}
    for line_no, line in enumerate(tasks_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict) or set(item) != {"scenario_id", "events", "input_sha256"}:
            raise ValueError(f"任务文件第 {line_no} 行缺少标准盲标字段。")
        sid = item["scenario_id"]
        _scenario_identity(sid)
        if sid in tasks:
            raise ValueError(f"任务文件中场景编号重复：{sid}")
        material = {"scenario_id": sid, "events": item["events"]}
        expected_sha = hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        if item["input_sha256"] != expected_sha:
            raise ValueError(f"任务文件第 {line_no} 行 ({sid}) 的 input_sha256 校验失败。")
        tasks[sid] = item
    if not tasks:
        raise ValueError("盲标任务文件为空。")
    return tasks


def parse_annotator_csv(
    csv_path: Path,
    tasks: dict[str, dict],
    *,
    expected_annotator_id: str | None = None,
) -> list[dict]:
    """Strictly parse and validate one independent annotator CSV against blind tasks."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp)
        fieldnames = reader.fieldnames or []
        missing_cols = [col for col in BLANK_COLUMNS if col not in fieldnames]
        if missing_cols:
            raise ValueError(f"{csv_path.name} 缺少必需列：{', '.join(missing_cols)}")
        rows = list(reader)

    seen: set[str] = set()
    rater_id: str | None = expected_annotator_id.strip() if expected_annotator_id else None
    records: list[dict] = []

    for row_idx, row in enumerate(rows, 2):
        sid = (row.get("scenario_id") or "").strip()
        if not sid:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行缺少 scenario_id。")
        if sid not in tasks:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行的场景编号 {sid} 不在任务清单内。")
        if sid in seen:
            raise ValueError(f"{csv_path.name} 重复包含场景 {sid}。")
        seen.add(sid)

        ann_id = (row.get("annotator_id") or "").strip()
        if not ann_id:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 缺少 annotator_id。")
        if rater_id is None:
            rater_id = ann_id
        elif ann_id != rater_id:
            raise ValueError(
                f"{csv_path.name} 第 {row_idx} 行 ({sid}) 的 annotator_id={ann_id!r} 与首行 {rater_id!r} 不一致。"
            )

        case_id, version, event_id = _scenario_identity(sid)
        proto = (row.get("protocol_version") or "").strip() or DEFAULT_PROTOCOL_VERSION
        payload = {
            "case_id": case_id,
            "case_version": version,
            "trigger_event_id": event_id,
            "annotator_id": ann_id,
            "protocol_version": proto,
            "expected_decision": (row.get("expected_decision") or "").strip(),
            "required_agents": _parse_list_cell(row.get("required_agents"), allow_comma=True),
            "evidence_ids": _parse_list_cell(row.get("evidence_ids"), allow_comma=True),
            "missing_fields": _parse_list_cell(row.get("missing_fields"), allow_comma=True),
            "expected_conflicts": _parse_list_cell(row.get("expected_conflicts"), allow_comma=False),
            "rationale": (row.get("rationale") or "").strip(),
            "input_sha256": (row.get("input_sha256") or "").strip() or None,
        }
        if payload["input_sha256"] is None:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 缺少 input_sha256。")
        try:
            validated = MultiRaterSubmissionInput.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 格式校验失败：{exc.errors()[0]['msg']}") from None
        record = {
            **validated.model_dump(mode="json"),
            "scenario_id": sid,
            "required_agents": list(dict.fromkeys(validated.required_agents)),
            "evidence_ids": _dedup_clean(validated.evidence_ids),
            "missing_fields": _dedup_clean(validated.missing_fields),
            "expected_conflicts": _dedup_clean(validated.expected_conflicts),
        }
        blind_review.validate_reference(tasks[sid], record)
        records.append(record)

    missing_tasks = sorted(set(tasks) - seen)
    if missing_tasks:
        raise ValueError(
            f"{csv_path.name} 尚缺 {len(missing_tasks)} 条截点未填报，例如 {missing_tasks[0]}。"
        )
    return records


def parse_adjudication_csv(csv_path: Path, tasks: dict[str, dict]) -> dict[str, dict]:
    """Parse completed consensus adjudication rows from CSV."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
        reader = csv.DictReader(fp)
        fieldnames = reader.fieldnames or []
        if "scenario_id" not in fieldnames or "expected_decision" not in fieldnames or "required_agents" not in fieldnames:
            raise ValueError(f"{csv_path.name} 缺少仲裁必需列（scenario_id/expected_decision/required_agents）。")
        rows = list(reader)

    adjudications: dict[str, dict] = {}
    for row_idx, row in enumerate(rows, 2):
        sid = (row.get("scenario_id") or "").strip()
        if not sid:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行缺少 scenario_id。")
        if sid not in tasks:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行的场景编号 {sid} 不在任务清单内。")
        if sid in adjudications:
            raise ValueError(f"{csv_path.name} 重复包含仲裁场景 {sid}。")

        decision = (row.get("expected_decision") or "").strip()
        adj_id = (row.get("adjudicator_id") or row.get("annotator_id") or "").strip()
        if not decision and not adj_id:
            continue
        if not adj_id:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 缺少 adjudicator_id。")
        case_id, version, event_id = _scenario_identity(sid)
        proto = (row.get("protocol_version") or "").strip() or DEFAULT_PROTOCOL_VERSION
        payload = {
            "case_id": case_id,
            "case_version": version,
            "trigger_event_id": event_id,
            "adjudicator_id": adj_id,
            "protocol_version": proto,
            "expected_decision": decision,
            "required_agents": _parse_list_cell(row.get("required_agents"), allow_comma=True),
            "evidence_ids": _parse_list_cell(row.get("evidence_ids"), allow_comma=True),
            "missing_fields": _parse_list_cell(row.get("missing_fields"), allow_comma=True),
            "expected_conflicts": _parse_list_cell(row.get("expected_conflicts"), allow_comma=False),
            "adjudication_rationale": (row.get("adjudication_rationale") or row.get("rationale") or "").strip(),
            "input_sha256": (row.get("input_sha256") or "").strip() or None,
        }
        if payload["input_sha256"] is None:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 缺少 input_sha256。")
        try:
            validated = AdjudicationInput.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"{csv_path.name} 第 {row_idx} 行 ({sid}) 仲裁格式校验失败：{exc.errors()[0]['msg']}") from None
        record = {
            **validated.model_dump(mode="json"),
            "scenario_id": sid,
            "required_agents": list(dict.fromkeys(validated.required_agents)),
            "evidence_ids": _dedup_clean(validated.evidence_ids),
            "missing_fields": _dedup_clean(validated.missing_fields),
            "expected_conflicts": _dedup_clean(validated.expected_conflicts),
        }
        blind_review.validate_reference(tasks[sid], record)
        adjudications[sid] = record
    return adjudications


def _render_dispute_sheet(disputed: list[dict], tasks: dict[str, dict]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=ADJUDICATION_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for item in disputed:
        sid = item["scenario_id"]
        summaries = " || ".join(
            f"{sub['annotator_id']}: {sub['expected_decision']} "
            f"[agents={';'.join(sub['required_agents'])}] "
            f"[missing={';'.join(sub.get('missing_fields', []))}] "
            f"[evidence={';'.join(sub.get('evidence_ids', []))}]"
            for sub in item["submissions"]
        )
        writer.writerow({
            "scenario_id": sid,
            "input_sha256": tasks[sid]["input_sha256"],
            "disagreement_types": ";".join(item["disagreement_types"]),
            "rater_summaries": summaries,
        })
    return buf.getvalue()


def build_blind_adjudication_bundle(
    tasks_path: Path,
    rater_csvs: list[Path],
    output_dir: Path,
    *,
    adjudication_csv: Path | None = None,
) -> dict:
    """Validate dual-rater CSVs, compute agreement, and emit adjudication artifacts."""
    if len(rater_csvs) < 2:
        raise ValueError("至少需要两份独立盲标 CSV 才能执行一致性评估与仲裁。")
    if inside_frozen_cohort(output_dir):
        raise ValueError("盲标仲裁产物须写入冻结队列目录之外。")
    input_paths = {p.resolve() for p in (tasks_path, *rater_csvs)}
    if adjudication_csv is not None:
        input_paths.add(adjudication_csv.resolve())
    for out_name in ("annotations.jsonl", "agreement_report.json", "adjudication_sheet_blank.csv", "adjudication.jsonl"):
        if (output_dir / out_name).resolve() in input_paths:
            raise ValueError("仲裁输出目录与输入文件路径冲突。")

    tasks = load_blind_tasks(tasks_path)
    submissions_by_scenario: dict[str, dict[str, dict]] = {}
    seen_raters: set[str] = set()
    rater_files: list[dict] = []
    all_submissions: list[dict] = []

    for csv_path in rater_csvs:
        records = parse_annotator_csv(csv_path, tasks)
        rater_id = records[0]["annotator_id"]
        if rater_id in seen_raters:
            raise ValueError(f"独立标注人编号重复：{rater_id!r}。")
        seen_raters.add(rater_id)
        rater_files.append({
            "annotator_id": rater_id,
            "filename": csv_path.name,
            "sha256": hashlib.sha256(csv_path.read_bytes()).hexdigest(),
            "rows": len(records),
        })
        for rec in records:
            submissions_by_scenario.setdefault(rec["scenario_id"], {})[rater_id] = rec
            all_submissions.append(rec)

    all_submissions.sort(key=lambda item: (item["scenario_id"], item["annotator_id"]))
    adjudications = parse_adjudication_csv(adjudication_csv, tasks) if adjudication_csv is not None else {}
    agreement = compute_agreement_report(submissions_by_scenario, adjudications)

    output_dir.mkdir(parents=True, exist_ok=True)
    annotations_path = output_dir / "annotations.jsonl"
    agreement_path = output_dir / "agreement_report.json"
    dispute_csv_path = output_dir / "adjudication_sheet_blank.csv"
    adjudication_jsonl_path = output_dir / "adjudication.jsonl"

    _atomic_write_text(
        annotations_path,
        "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in all_submissions),
    )

    report_payload = {
        "tasks_sha256": hashlib.sha256(tasks_path.read_bytes()).hexdigest(),
        "rater_files": rater_files,
        "adjudication_csv_sha256": (
            hashlib.sha256(adjudication_csv.read_bytes()).hexdigest() if adjudication_csv is not None else None
        ),
        **agreement,
    }
    _atomic_write_text(agreement_path, json.dumps(report_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    _atomic_write_text(dispute_csv_path, _render_dispute_sheet(agreement["disputed_scenarios"], tasks))

    unresolved = agreement["unadjudicated_disputes"]
    gold_emitted = False
    if unresolved == 0:
        gold_rows: list[dict] = []
        for sid in sorted(tasks):
            if sid in adjudications:
                adj = adjudications[sid]
                items = [submissions_by_scenario[sid][r] for r in sorted(submissions_by_scenario[sid])]
                gold_rows.append({
                    "scenario_id": sid,
                    "case_id": adj["case_id"],
                    "case_version": adj["case_version"],
                    "trigger_event_id": adj["trigger_event_id"],
                    "annotator_id": adj["adjudicator_id"],
                    "adjudicator_id": adj["adjudicator_id"],
                    "protocol_version": adj["protocol_version"],
                    "required_agents": adj["required_agents"],
                    "expected_decision": adj["expected_decision"],
                    "input_sha256": adj["input_sha256"],
                    "evidence_ids": adj["evidence_ids"],
                    "missing_fields": adj["missing_fields"],
                    "expected_conflicts": adj["expected_conflicts"],
                    "rationale": adj["adjudication_rationale"],
                    "adjudication_rationale": adj["adjudication_rationale"],
                    "resolved_from_annotators": [it["annotator_id"] for it in items],
                    "source_disagreement_types": detect_disagreement_types(items),
                    "reference_source": "adjudicated_consensus",
                })
            else:
                items = [submissions_by_scenario[sid][r] for r in sorted(submissions_by_scenario[sid])]
                first = items[0]
                gold_rows.append({
                    "scenario_id": sid,
                    "case_id": first["case_id"],
                    "case_version": first["case_version"],
                    "trigger_event_id": first["trigger_event_id"],
                    "annotator_id": ",".join(it["annotator_id"] for it in items),
                    "protocol_version": first["protocol_version"],
                    "required_agents": first["required_agents"],
                    "expected_decision": first["expected_decision"],
                    "input_sha256": first["input_sha256"],
                    "evidence_ids": _dedup_clean([eid for it in items for eid in it.get("evidence_ids", [])]),
                    "missing_fields": first.get("missing_fields", []),
                    "expected_conflicts": _dedup_clean([c for it in items for c in it.get("expected_conflicts", [])]),
                    "rationale": first.get("rationale", ""),
                    "reference_source": "unanimous_multi_rater",
                })
        _atomic_write_text(
            adjudication_jsonl_path,
            "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in gold_rows),
        )
        gold_emitted = True
    elif adjudication_jsonl_path.exists():
        adjudication_jsonl_path.unlink()

    return {
        "output_dir": str(output_dir),
        "scenario_count": len(tasks),
        "rater_count": len(rater_files),
        "disputed_count": agreement["disputed_count"],
        "adjudicated_count": agreement["adjudicated_count"],
        "unresolved_dispute_count": unresolved,
        "cohens_kappa": agreement["decision_agreement"]["cohens_kappa"],
        "raw_agreement": agreement["decision_agreement"]["raw_agreement"],
        "specialist_mean_jaccard": agreement["specialist_agreement"]["mean_jaccard"],
        "gold_emitted": gold_emitted,
    }
