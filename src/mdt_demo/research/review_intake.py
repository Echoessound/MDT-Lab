"""Read one returned blind sheet privately, without agreement scoring or publication."""

from pathlib import Path

from pydantic import ValidationError

from ..api_schemas import APIError
from . import blind_csv, blind_review
from .adjudication import MultiRaterSubmissionInput


class ReturnCheckError(ValueError):
    """Only fixed messages, physical line numbers and known column names may leave this module."""


_REQUIRED = ("annotator_id", "expected_decision", "required_agents", "rationale")


def _invalid(line: int, column: str, message: str) -> ReturnCheckError:
    field = column if column in blind_csv.BLANK_COLUMNS else "CSV"
    return ReturnCheckError(f"初标表第 {line} 行 {field} {message}")


def _check_row(line, row, task):
    if row["scenario_id"].strip() != task["scenario_id"]:
        raise _invalid(line, "scenario_id", "请核对任务编号、行序和重复行。")
    if row["input_sha256"].strip() != task["input_sha256"]:
        raise _invalid(line, "input_sha256", "请核对发放时的材料指纹。")
    try:
        payload = blind_csv._annotator_payload(row)
    except blind_csv._ListError as exc:
        raise _invalid(line, exc.column, "请核对列表格式和非空条目。") from None

    # Check supplied fields even in a partial row. Do not fill in an answer to
    # make the submission model validate or let a future citation go unnoticed.
    missing = [k for k in _REQUIRED if not row[k].strip()]
    try:
        MultiRaterSubmissionInput.model_validate(payload)
    except ValidationError as exc:
        for error in exc.errors(include_input=False, include_context=False, include_url=False):
            column = error["loc"][0] if error["loc"] else ""
            if column not in missing:
                raise _invalid(line, column, "请核对字段格式和允许值。") from None
    for column in ("evidence_ids", "expected_conflicts"):
        try:
            blind_review.validate_reference(task, {column: payload[column]})
        except APIError:
            raise _invalid(line, column, "引用须来自本截点的可见事实。") from None
    return payload, missing


def _inspect(tasks, sheet):
    rater = protocol = None
    pending = []
    rows = blind_csv._read_csv_rows(sheet, blind_csv.BLANK_COLUMNS, exact_header=True)
    assigned = iter(tasks.values())
    for line, row in rows:
        task = next(assigned, None)
        if task is None:
            raise _invalid(line, "scenario_id", "初标表有多余行。")
        payload, missing = _check_row(line, row, task)
        if payload["annotator_id"]:
            rater = rater or payload["annotator_id"]
            if payload["annotator_id"] != rater:
                raise _invalid(line, "annotator_id", "同一份初标表须使用同一代号。")
        # A wholly blank answer has not declared a protocol yet.
        if any(row[name].strip() for name in blind_csv.BLANK_COLUMNS[2:]):
            protocol = protocol or payload["protocol_version"]
            if payload["protocol_version"] != protocol:
                raise _invalid(line, "protocol_version", "同一份初标表须使用同一协议版本。")
        if missing:
            pending.append({"line": line, "missing": missing})
    if next(assigned, None) is not None:
        raise ReturnCheckError("初标表缺少任务行。请核对发放时的行数和顺序。")
    return pending


def check_rater_return(tasks_path: Path, rater_csv: Path, *,
                       expected: blind_csv.ReviewDigests | None = None) -> dict:
    """Validate an original sheet, exposing no identities, answers or file paths."""
    expected = expected or blind_csv.ReviewDigests()
    try:
        if any(p.is_symlink() or not p.is_file() for p in (tasks_path, rater_csv)) or tasks_path.samefile(rater_csv):
            raise ReturnCheckError("请分别提供任务 JSONL 和初标 CSV 的普通文件。")
        original, sheet = map(blind_csv._Input.read, (tasks_path, rater_csv))
        try:
            expected.check(original, [sheet], None)
        except ValueError:
            raise ReturnCheckError("任务或初标原件与独立留存的摘要不符。") from None
        tasks = blind_csv._parse_blind_tasks(original)
        pending = _inspect(tasks, sheet)
        if not pending:
            # A ready sheet must also pass the exact parser used by adjudication.
            blind_csv._parse_annotator(sheet, tasks, require_return_form=True)
    except ReturnCheckError:
        raise
    except blind_csv._LayoutError as exc:
        if not exc.line:
            raise ReturnCheckError("初标表须为 UTF-8 编码。") from None
        raise _invalid(exc.line, "CSV", "请核对原表头、列数和引号。") from None
    except (APIError, OSError, ValueError, TypeError, AttributeError, LookupError, RuntimeError, ArithmeticError):
        raise ReturnCheckError("请核对任务原件、材料指纹和初标表。") from None
    return {
        "format_version": "blind-rater-check-v1",
        "status": "incomplete" if pending else "complete",
        "scenario_count": len(tasks), "complete_count": len(tasks) - len(pending),
        "incomplete_rows": pending,
        "tasks_sha256": original.sha256, "rater_sha256": sheet.sha256,
        "external_tasks_checked": expected.tasks is not None,
        "external_rater_checked": bool(expected.raters),
    }
