"""Offline CSV validation, inter-rater agreement, and consensus adjudication export."""

from __future__ import annotations

from collections.abc import Iterator
import csv
from dataclasses import dataclass, field
import hashlib
import io
from itertools import chain
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from pydantic import ValidationError

from . import blind_review
from .adjudication import (
    DEFAULT_PROTOCOL_VERSION,
    AdjudicationInput,
    MultiRaterSubmissionInput,
    _dedup_clean,
    compute_agreement_report,
)
from .cohort_freeze import inside_frozen_cohort
from .experiments import SCENARIO_ID, _unique_json_keys
from .publication import publish_files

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

_ADJUDICATION_ANSWERS = (
    "adjudicator_id",
    "protocol_version",
    "expected_decision",
    "required_agents",
    "evidence_ids",
    "missing_fields",
    "expected_conflicts",
    "adjudication_rationale",
)

_DISPUTE_CONTEXT = ("submissions_sha256", "disagreement_types", "rater_summaries")

ADJUDICATION_COLUMNS: tuple[str, ...] = (
    "scenario_id",
    "input_sha256",
    *_DISPUTE_CONTEXT,
    *_ADJUDICATION_ANSWERS,
)


_BUNDLE_FILES = ("annotations.jsonl", "agreement_report.json", "adjudication_sheet_blank.csv", "adjudication.jsonl")


@dataclass(frozen=True)
class _Input:
    """Keep parsing and file-level hashes bound to the very same original bytes."""

    name: str
    raw: bytes = field(repr=False)

    @classmethod
    def read(cls, path: Path) -> _Input:
        return cls(path.name, path.read_bytes())

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.raw).hexdigest()


def _parse_list_cell(raw: str | None, *, allow_comma: bool) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
        if not isinstance(parsed, list) or not all(isinstance(item, str) and item.strip() for item in parsed):
            raise ValueError("列表单元格 JSON 须为字符串数组，每项均须非空。")
        return _dedup_clean(parsed)
    pattern = r"[;|,\n]+" if allow_comma else r"[;|\n]+"
    return _dedup_clean(re.split(pattern, text))


def _scenario_identity(scenario_id: str) -> tuple[str, int, str]:
    match = SCENARIO_ID.fullmatch(scenario_id) if isinstance(scenario_id, str) else None
    if not match:
        raise ValueError("场景编号格式无效。")
    case_id, version, event_id = match.groups()
    return case_id, int(version), event_id


def _read_csv_rows(
    source: _Input, required: tuple[str, ...], *, aliases: dict[str, str] | None = None,
) -> Iterator[tuple[int, dict[str, str]]]:
    """Validate column alignment before mapping cells to their field names."""
    aliases = aliases or {}
    with io.TextIOWrapper(io.BytesIO(source.raw), encoding="utf-8-sig", newline="") as fp:
        reader = csv.reader(fp, strict=True)
        try:
            header = [aliases.get(col, col) for col in next(reader, [])]
            if any(not col.strip() for col in header) or len(set(header)) != len(header):
                raise ValueError(f"{source.name} 表头含空白或重复列。")
            missing = [col for col in required if col not in header]
            if missing:
                raise ValueError(f"{source.name} 缺少必需列：{', '.join(missing)}")
            for cells in reader:
                if not cells:
                    continue
                if len(cells) != len(header):
                    raise ValueError(
                        f"{source.name} 第 {reader.line_num} 行列数与表头不一致，"
                        f"应为 {len(header)} 列，实际 {len(cells)} 列。"
                    )
                yield reader.line_num, dict(zip(header, cells, strict=True))
        except csv.Error as exc:
            raise ValueError(f"{source.name} 第 {reader.line_num} 行 CSV 格式错误：{exc}") from exc
        except UnicodeDecodeError:
            raise ValueError(f"{source.name} 不是有效的 UTF-8 CSV。") from None


def load_blind_tasks(tasks_path: Path) -> dict[str, dict]:
    """Load and fingerprint-verify blind-review JSONL tasks."""
    return _parse_blind_tasks(_Input.read(tasks_path))


def _parse_blind_tasks(source: _Input) -> dict[str, dict]:
    tasks: dict[str, dict] = {}
    for line_no, line in enumerate(source.raw.splitlines(), 1):
        if not line.strip():
            continue
        location = f"{source.name} 任务文件第 {line_no} 行"
        try:
            item = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_json_keys)
        except ValueError as exc:
            raise ValueError(f"{location} JSON 格式错误：{exc}") from None
        if not isinstance(item, dict) or set(item) != {"scenario_id", "events", "input_sha256"}:
            raise ValueError(f"{location}缺少标准盲标字段。")
        sid = item["scenario_id"]
        try:
            _, _, trigger = _scenario_identity(sid)
        except ValueError:
            raise ValueError(f"{location}场景编号格式无效。") from None
        if sid in tasks:
            raise ValueError(f"{location}场景编号重复：{sid}")
        events = item["events"]
        if (not isinstance(events, list) or not events
                or any(not isinstance(e, dict) or not isinstance(e.get("event_id"), str)
                       or not e["event_id"] or not isinstance(e.get("facts"), dict) for e in events)
                or len({e["event_id"] for e in events}) != len(events) or events[-1]["event_id"] != trigger):
            raise ValueError(f"{location}事件结构、编号或最终截点无效。")
        material = {"scenario_id": sid, "events": events}
        expected_sha = hashlib.sha256(
            json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        if item["input_sha256"] != expected_sha:
            raise ValueError(f"{location} ({sid}) 的 input_sha256 校验失败。")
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
    return _parse_annotator(_Input.read(csv_path), tasks, expected_annotator_id)


def _parse_annotator(
    source: _Input, tasks: dict[str, dict], expected_annotator_id: str | None = None,
) -> list[dict]:
    seen: set[str] = set()
    rater_id: str | None = expected_annotator_id.strip() if expected_annotator_id else None
    records: list[dict] = []

    for row_idx, row in _read_csv_rows(source, BLANK_COLUMNS):
        sid = (row.get("scenario_id") or "").strip()
        if not sid:
            raise ValueError(f"{source.name} 第 {row_idx} 行缺少 scenario_id。")
        if sid not in tasks:
            raise ValueError(f"{source.name} 第 {row_idx} 行的场景编号 {sid} 不在任务清单内。")
        if sid in seen:
            raise ValueError(f"{source.name} 重复包含场景 {sid}。")
        seen.add(sid)

        ann_id = (row.get("annotator_id") or "").strip()
        if not ann_id:
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 缺少 annotator_id。")
        if rater_id is None:
            rater_id = ann_id
        elif ann_id != rater_id:
            raise ValueError(
                f"{source.name} 第 {row_idx} 行 ({sid}) 的 annotator_id={ann_id!r} 与首行 {rater_id!r} 不一致。"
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
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 缺少 input_sha256。")
        try:
            validated = MultiRaterSubmissionInput.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 格式校验失败：{exc.errors()[0]['msg']}") from None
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
            f"{source.name} 尚缺 {len(missing_tasks)} 条截点未填报，例如 {missing_tasks[0]}。"
        )
    return records


def parse_adjudication_csv(csv_path: Path, tasks: dict[str, dict]) -> dict[str, dict]:
    """Read answers, including legacy headers. The bundle verifies their submission binding."""
    answers, _ = _parse_adjudication_sheet(_Input.read(csv_path), tasks)
    _require_adjudication_rationales(answers)
    return answers


def _require_adjudication_rationales(answers: dict[str, dict]) -> None:
    for sid, row in answers.items():
        if not row["adjudication_rationale"]:
            raise ValueError(f"场景 {sid} 的裁决理由 adjudication_rationale 不能为空。")


def _parse_adjudication_sheet(
    source: _Input, tasks: dict[str, dict],
) -> tuple[dict[str, dict], dict[str, dict[str, str]]]:
    rows = _read_csv_rows(
        source, ("scenario_id", "input_sha256", *_ADJUDICATION_ANSWERS),
        aliases={"annotator_id": "adjudicator_id", "rationale": "adjudication_rationale"},
    )
    contexts: dict[str, dict[str, str]] = {}
    adjudications: dict[str, dict] = {}
    for row_idx, row in rows:
        sid = (row.get("scenario_id") or "").strip()
        if not sid:
            raise ValueError(f"{source.name} 第 {row_idx} 行缺少 scenario_id。")
        if sid not in tasks:
            raise ValueError(f"{source.name} 第 {row_idx} 行的场景编号 {sid} 不在任务清单内。")
        if sid in contexts:
            raise ValueError(f"{source.name} 重复包含仲裁场景 {sid}。")
        contexts[sid] = {field: row.get(field, "") for field in _DISPUTE_CONTEXT}
        fingerprint = row["input_sha256"].strip()
        if not fingerprint:
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 缺少 input_sha256。")
        if not any(row[col].strip() for col in _ADJUDICATION_ANSWERS):
            blind_review.validate_reference(tasks[sid], {"input_sha256": fingerprint})
            continue
        decision = row["expected_decision"].strip()
        adj_id = row["adjudicator_id"].strip()
        if not adj_id:
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 缺少 adjudicator_id。")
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
            "adjudication_rationale": row["adjudication_rationale"].strip(),
            "input_sha256": fingerprint,
        }
        try:
            validated = AdjudicationInput.model_validate(payload)
        except ValidationError as exc:
            raise ValueError(f"{source.name} 第 {row_idx} 行 ({sid}) 仲裁格式校验失败：{exc.errors()[0]['msg']}") from None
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
    return adjudications, contexts


def _dispute_context(item: dict) -> dict[str, str]:
    """Bind every normalized submission field, including rationale, to this cutoff."""
    submissions = [
        {key: sorted(value) if isinstance(value, list) else value for key, value in sub.items()}
        for sub in sorted(item["submissions"], key=lambda sub: sub["annotator_id"])
    ]
    canonical = json.dumps(submissions, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    summaries = " || ".join(
        f"{sub['annotator_id']}: {sub['expected_decision']} "
        f"[agents={';'.join(sub['required_agents'])}] "
        f"[missing={';'.join(sub['missing_fields'])}] "
        f"[evidence={';'.join(sub['evidence_ids'])}] "
        f"[conflicts={';'.join(sub['expected_conflicts'])}]"
        for sub in submissions
    )
    return {
        "submissions_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        "disagreement_types": ";".join(item["disagreement_types"]),
        "rater_summaries": summaries,
    }


def _render_dispute_sheet(contexts: dict[str, dict[str, str]], tasks: dict[str, dict]) -> str:
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fieldnames=ADJUDICATION_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for sid, context in contexts.items():
        writer.writerow({
            "scenario_id": sid,
            "input_sha256": tasks[sid]["input_sha256"],
            **context,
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
    files, summary = _render_bundle(tasks_path, rater_csvs, output_dir, adjudication_csv)
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir) as tmp:
        staged = Path(tmp)
        for name, content in files.items():
            path = staged / name
            path.write_bytes(content.encode())
            os.chmod(path, 0o600)
        publish_files(staged, output_dir, _BUNDLE_FILES, withdraw_first="adjudication.jsonl")

    return {"output_dir": str(output_dir), **summary}


def verify_blind_adjudication_bundle(
    tasks_path: Path,
    rater_csvs: list[Path],
    bundle_dir: Path,
    *,
    adjudication_csv: Path | None = None,
) -> dict:
    """Rebuild in memory and compare the complete publication, including absent consensus."""
    _, summary = read_verified_bundle(tasks_path, rater_csvs, bundle_dir, adjudication_csv=adjudication_csv)
    return summary


def read_verified_bundle(
    tasks_path: Path,
    rater_csvs: list[Path],
    bundle_dir: Path,
    *,
    adjudication_csv: Path | None = None,
) -> tuple[dict[str, str], dict]:
    """Return only the in-memory publication matched against disk, avoiding a second read for G05."""
    files, summary = _render_bundle(tasks_path, rater_csvs, bundle_dir, adjudication_csv)
    for name in _BUNDLE_FILES:
        path = bundle_dir / name
        if name not in files:
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise ValueError("未决批次存在额外的共识文件。")
        if path.is_symlink() or not path.is_file() or path.read_bytes() != files[name].encode():
            raise ValueError(f"{name} 缺失或与原件复算结果不一致。")
    return files, {**summary, "verified_files": len(files),
                   "agreement_report_sha256": hashlib.sha256(files["agreement_report.json"].encode()).hexdigest()}


def _render_bundle(
    tasks_path: Path, rater_csvs: list[Path], output_dir: Path, adjudication_csv: Path | None,
) -> tuple[dict[str, str], dict]:
    if len(rater_csvs) < 2:
        raise ValueError("至少需要两份独立盲标 CSV 才能执行一致性评估与仲裁。")
    if inside_frozen_cohort(output_dir):
        raise ValueError("盲标仲裁产物须写入冻结队列目录之外。")
    originals = [tasks_path, *rater_csvs]
    if adjudication_csv is not None:
        originals.append(adjudication_csv)
    input_paths = {p.resolve() for p in originals}
    if len(input_paths) != len(originals):
        raise ValueError("盲标任务、初标或仲裁输入文件路径重复。")
    for out_name in _BUNDLE_FILES:
        if (output_dir / out_name).resolve() in input_paths:
            raise ValueError("仲裁输出目录与输入文件路径冲突。")

    task_input = _Input.read(tasks_path)
    tasks = _parse_blind_tasks(task_input)
    submissions_by_scenario: dict[str, dict[str, dict]] = {}
    seen_raters: set[str] = set()
    rater_files: list[dict] = []
    all_submissions: list[dict] = []

    for csv_path in rater_csvs:
        source = _Input.read(csv_path)
        records = _parse_annotator(source, tasks)
        rater_id = records[0]["annotator_id"]
        if rater_id in seen_raters:
            raise ValueError(f"独立标注人编号重复：{rater_id!r}。")
        seen_raters.add(rater_id)
        rater_files.append({
            "annotator_id": rater_id,
            "filename": source.name,
            "sha256": source.sha256,
            "rows": len(records),
        })
        for rec in records:
            submissions_by_scenario.setdefault(rec["scenario_id"], {})[rater_id] = rec
            all_submissions.append(rec)

    all_submissions.sort(key=lambda item: (item["scenario_id"], item["annotator_id"]))
    chair = _Input.read(adjudication_csv) if adjudication_csv is not None else None
    adjudications, supplied_contexts = _parse_adjudication_sheet(chair, tasks) if chair else ({}, {})
    protocol = all_submissions[0]["protocol_version"]
    for row in chain(all_submissions, adjudications.values()):
        if row["protocol_version"] != protocol:
            raise ValueError(f"场景 {row['scenario_id']} 的 protocol_version 与本批协议版本 {protocol!r} 不一致。")
    for row in adjudications.values():
        if row["adjudicator_id"] in seen_raters:
            raise ValueError(f"仲裁人 {row['adjudicator_id']!r} 不得兼任本批初标人。")
    agreement = compute_agreement_report(
        submissions_by_scenario, adjudications, include_reference_disagreements=True,
    )
    agreement["protocol_version"] = protocol
    disputes = {item["scenario_id"]: item["disagreement_types"] for item in agreement["disputed_scenarios"]}
    contexts = {item["scenario_id"]: _dispute_context(item) for item in agreement["disputed_scenarios"]}
    for sid, supplied in supplied_contexts.items():
        if sid not in contexts:
            raise ValueError(f"场景 {sid} 本轮初标无争议，禁止裁决。请仅基于本轮争议表重新填写。")
        if supplied != contexts[sid]:
            raise ValueError(f"场景 {sid} 缺少有效的初标绑定或争议内容已变化，请基于本轮争议表重新填写。")
    _require_adjudication_rationales(adjudications)

    report_payload = {
        "tasks_sha256": task_input.sha256,
        "rater_files": rater_files,
        "adjudication_csv_sha256": chair.sha256 if chair else None,
        **agreement,
    }
    files = {
        "annotations.jsonl": "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                                    for row in all_submissions),
        "adjudication_sheet_blank.csv": _render_dispute_sheet(contexts, tasks),
    }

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
                    "source_disagreement_types": disputes[sid],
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
                    "evidence_ids": first["evidence_ids"],
                    "missing_fields": first.get("missing_fields", []),
                    "expected_conflicts": first["expected_conflicts"],
                    "rationale": first.get("rationale", ""),
                    "resolved_from_annotators": [it["annotator_id"] for it in items],
                    "reference_source": "unanimous_multi_rater",
                })
        files["adjudication.jsonl"] = "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n"
                                              for row in gold_rows)
        gold_emitted = True
    report_payload["artifact_sha256"] = {name: hashlib.sha256(text.encode()).hexdigest()
                                         for name, text in files.items()}
    files["agreement_report.json"] = json.dumps(report_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    return files, {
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
