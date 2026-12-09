#!/usr/bin/env python3
"""Deterministic state machine & handoff controller for 6h Antigravity x Codex autopilot."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

STALE_LOCK_SECONDS = 3 * 3600
DEFAULT_PYTEST_EXCLUSION = "not test_api_starts_reuses_and_reopens_local_mongodb"

CODEX_HANDOFF_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "wp_id",
        "status",
        "summary",
        "changed_files",
        "tests_run",
        "tests_passed",
        "open_issues",
        "next_notes",
    ],
    "properties": {
        "wp_id": {"type": "string", "minLength": 1, "maxLength": 40},
        "status": {"type": "string", "enum": ["completed", "partial", "blocked"]},
        "summary": {"type": "string", "minLength": 1, "maxLength": 4000},
        "changed_files": {"type": "array", "items": {"type": "string", "maxLength": 300}},
        "tests_run": {"type": "array", "items": {"type": "string", "maxLength": 400}},
        "tests_passed": {"type": "boolean"},
        "open_issues": {"type": "array", "items": {"type": "string", "maxLength": 500}},
        "next_notes": {"type": "string", "maxLength": 2000},
    },
}


@dataclass(frozen=True)
class AutopilotPaths:
    repo_root: Path
    autopilot_dir: Path
    runtime_dir: Path
    board_json: Path
    board_md: Path
    brief_md: Path
    handoff_md: Path
    verdict_md: Path
    history_jsonl: Path
    lock_file: Path
    prompt_txt: Path
    schema_json: Path
    last_message_json: Path

    @classmethod
    def for_root(cls, repo_root: Path) -> "AutopilotPaths":
        root = repo_root.resolve()
        autopilot_dir = root / "docs" / "autopilot"
        runtime_dir = autopilot_dir / ".runtime"
        return cls(
            repo_root=root,
            autopilot_dir=autopilot_dir,
            runtime_dir=runtime_dir,
            board_json=autopilot_dir / "BOARD.json",
            board_md=autopilot_dir / "BOARD.md",
            brief_md=autopilot_dir / "CURRENT_BRIEF.md",
            handoff_md=autopilot_dir / "CODEX_HANDOFF.md",
            verdict_md=autopilot_dir / "REVIEW_VERDICT.md",
            history_jsonl=autopilot_dir / "HISTORY.jsonl",
            lock_file=runtime_dir / "autopilot.lock",
            prompt_txt=runtime_dir / "codex_prompt.txt",
            schema_json=runtime_dir / "codex_handoff.schema.json",
            last_message_json=runtime_dir / "codex_last_message.json",
        )


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(path)


def _atomic_write_json(path: Path, data: Any) -> None:
    _atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _load_board(paths: AutopilotPaths) -> dict[str, Any]:
    if not paths.board_json.exists():
        raise FileNotFoundError(f"Missing board state file: {paths.board_json}")
    return json.loads(paths.board_json.read_text(encoding="utf-8"))


def _save_board(paths: AutopilotPaths, board: dict[str, Any]) -> None:
    board["updated_at"] = _now_iso()
    _atomic_write_json(paths.board_json, board)
    render_board(paths, board)


def _active_wp(board: dict[str, Any]) -> dict[str, Any] | None:
    active_id = board.get("active_wp")
    if not active_id:
        return None
    for wp in board.get("work_packages", []):
        if wp.get("id") == active_id:
            return wp
    return None


def _run_git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_root), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _current_branch(repo_root: Path) -> str:
    res = _run_git(repo_root, "rev-parse", "--abbrev-ref", "HEAD")
    return res.stdout.strip() if res.returncode == 0 else "UNKNOWN"


def _dirty_files(repo_root: Path) -> list[str]:
    res = _run_git(repo_root, "status", "--short")
    if res.returncode != 0:
        return []
    return [line.rstrip() for line in res.stdout.splitlines() if line.strip()]


def _diff_stat(repo_root: Path) -> str:
    res = _run_git(repo_root, "diff", "--stat")
    return res.stdout.strip() if res.returncode == 0 else ""


def _inspect_lock(paths: AutopilotPaths, *, stale_seconds: int = STALE_LOCK_SECONDS) -> tuple[dict[str, Any] | None, bool]:
    if not paths.lock_file.exists():
        return None, False
    try:
        data = json.loads(paths.lock_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid lock")
        started_epoch = float(data.get("started_epoch", 0))
    except (OSError, ValueError, TypeError):
        paths.lock_file.unlink(missing_ok=True)
        return None, True
    if time.time() - started_epoch > stale_seconds:
        paths.lock_file.unlink(missing_ok=True)
        return None, True
    return data, False


def _append_history(paths: AutopilotPaths, event: dict[str, Any]) -> None:
    paths.history_jsonl.parent.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": _now_iso(), **event}
    with paths.history_jsonl.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def render_board(paths: AutopilotPaths, board: dict[str, Any] | None = None) -> str:
    data = board if board is not None else _load_board(paths)
    active = data.get("active_wp") or "None"
    lines = [
        "# MDT Autopilot Work Package Board",
        "",
        f"- **Updated**: `{data.get('updated_at', 'unknown')}`",
        f"- **Branch**: `{data.get('branch', 'feat/unified-dev')}`",
        f"- **State**: `{data.get('state', 'UNKNOWN')}`",
        f"- **Active WP**: `{active}`",
        f"- **Codex Model**: `{data.get('codex_model', 'gpt-6.2-sol')}`",
        "",
        "## Backlog",
        "",
        "| WP | Title | Status | Attempts | Commit |",
        "| --- | --- | --- | --- | --- |",
    ]
    for wp in data.get("work_packages", []):
        max_att = wp.get("max_attempts", data.get("max_attempts_per_wp", 2))
        commit = wp.get("completed_commit") or "-"
        lines.append(
            f"| `{wp.get('id')}` | {wp.get('title')} | `{wp.get('status')}` | "
            f"{wp.get('attempts', 0)}/{max_att} | `{commit}` |"
        )
    lines.extend([
        "",
        "## Handoff Artifacts",
        "",
        "- Brief: [CURRENT_BRIEF.md](./CURRENT_BRIEF.md)",
        "- Codex Handoff: [CODEX_HANDOFF.md](./CODEX_HANDOFF.md)",
        "- Architect Verdict: [REVIEW_VERDICT.md](./REVIEW_VERDICT.md)",
        "- Event Log: [HISTORY.jsonl](./HISTORY.jsonl)",
        "",
    ])
    rendered = "\n".join(lines)
    _atomic_write_text(paths.board_md, rendered)
    return rendered


def _build_codex_prompt(paths: AutopilotPaths, board: dict[str, Any], wp: dict[str, Any], brief_text: str) -> str:
    return "\n".join([
        f"# Automated Engineering Dispatch: {wp['id']} — {wp['title']}",
        "",
        "You are Codex (`gpt-6.2-sol`) executing one bounded engineering slot inside the staggered 6-hour",
        "Antigravity x Codex autopilot loop on `/Users/echo/真正的代码库/毕业论文/mdt-demo` (branch `feat/unified-dev`).",
        "",
        "## Non-Negotiable Safety & Academic Redlines (`AGENTS.md`)",
        "1. Historical cutoff isolation: all longitudinal routing/inference/rules MUST truncate future events via `mdt_demo.research.engine.freeze_context(case, trigger_event_id)` and strictly exclude `unplaced_records`.",
        "2. Never fabricate medical metrics (lesion size, HU, SUVmax, slices). DICOM parsing must strip `0x0010` PII.",
        "3. Canonical completeness rules live in `src/mdt_demo/research/canonical_rules.py` with `source_event_id`, `source_evidence_id`, and `rule_id` provenance.",
        "4. Frontend guardrails (`frontend/src/`): no `transition: all`, no `ease-in`, no `width/height/grid-template-columns` transitions, no legacy dark green hex values, no non-`--*` inline styles.",
        "5. Credentials & budget: NEVER hardcode/log API keys, NEVER call paid external LLM endpoints, NEVER score or export `test` holdout cases, NEVER mutate existing `outputs/experiments/*` or `SHA256SUMS`.",
        "6. Git discipline: leave ALL edits UNCOMMITTED in the working tree for Antigravity parallel review. NEVER run `git commit`, `git push`, `git reset --hard`, or `git checkout`.",
        "",
        "## Execution Rules",
        f"- Work inside `{paths.repo_root}`.",
        "- Read only the targeted files listed in the brief before editing.",
        "- Run `.venv/bin/python -m pytest` on the relevant test files (and `-k \"not test_api_starts_reuses_and_reopens_local_mongodb\"` for full offline check) before finishing.",
        "- Also run `npm --prefix frontend run check` if any file under `frontend/` was modified.",
        "- Return a final JSON response matching the enforced output schema (`codex_handoff.schema.json`).",
        "",
        "---",
        "",
        brief_text.strip(),
        "",
    ])


def cmd_status(paths: AutopilotPaths) -> dict[str, Any]:
    board = _load_board(paths)
    lock, stale_cleared = _inspect_lock(paths)
    return {
        "state": board.get("state"),
        "active_wp": board.get("active_wp"),
        "branch": _current_branch(paths.repo_root),
        "expected_branch": board.get("branch"),
        "dirty_files": _dirty_files(paths.repo_root),
        "lock_active": lock is not None,
        "stale_lock_cleared": stale_cleared,
        "work_packages": [
            {"id": wp["id"], "status": wp["status"], "attempts": wp.get("attempts", 0)}
            for wp in board.get("work_packages", [])
        ],
    }


def cmd_prepare_codex(paths: AutopilotPaths) -> dict[str, Any]:
    lock, _ = _inspect_lock(paths)
    if lock is not None:
        return {"action": "SKIP", "reason": "lock_active", "lock": lock}
    board = _load_board(paths)
    branch = _current_branch(paths.repo_root)
    expected_branch = board.get("branch", "feat/unified-dev")
    if branch != expected_branch:
        return {"action": "SKIP", "reason": f"wrong_branch:{branch}"}
    state = board.get("state")
    if state != "READY_FOR_CODEX":
        return {"action": "SKIP", "reason": f"state_{state}"}
    wp = _active_wp(board)
    if wp is None:
        return {"action": "SKIP", "reason": "no_active_wp"}
    max_attempts = int(wp.get("max_attempts", board.get("max_attempts_per_wp", 2)))
    attempts = int(wp.get("attempts", 0))
    if attempts >= max_attempts:
        return {"action": "SKIP", "reason": "max_attempts_reached", "wp_id": wp["id"]}
    if not paths.brief_md.exists() or not paths.brief_md.read_text(encoding="utf-8").strip():
        return {"action": "SKIP", "reason": "missing_brief", "wp_id": wp["id"]}

    brief_text = paths.brief_md.read_text(encoding="utf-8")
    now_iso = _now_iso()
    lock_payload = {
        "owner": "codex",
        "pid": os.getpid(),
        "started_at": now_iso,
        "started_epoch": time.time(),
        "wp_id": wp["id"],
    }
    _atomic_write_json(paths.lock_file, lock_payload)

    wp["status"] = "in_progress"
    wp["attempts"] = attempts + 1
    board["state"] = "CODEX_RUNNING"
    board["last_codex_started_at"] = now_iso
    _save_board(paths, board)

    _atomic_write_json(paths.schema_json, CODEX_HANDOFF_SCHEMA)
    paths.last_message_json.unlink(missing_ok=True)
    _atomic_write_text(paths.prompt_txt, _build_codex_prompt(paths, board, wp, brief_text))
    _append_history(paths, {
        "event": "prepare_codex",
        "wp_id": wp["id"],
        "attempt": wp["attempts"],
        "model": board.get("codex_model", "gpt-6.2-sol"),
    })
    return {
        "action": "RUN",
        "wp_id": wp["id"],
        "attempt": wp["attempts"],
        "model": board.get("codex_model", "gpt-6.2-sol"),
        "codex_binary": board.get("codex_binary", "/Users/echo/.local/bin/codex"),
        "repo_root": str(paths.repo_root),
        "prompt_path": str(paths.prompt_txt),
        "schema_path": str(paths.schema_json),
        "output_path": str(paths.last_message_json),
    }


def cmd_finish_codex(paths: AutopilotPaths, exit_code: int, *, skip_tests: bool = False) -> dict[str, Any]:
    paths.lock_file.unlink(missing_ok=True)
    board = _load_board(paths)
    wp = _active_wp(board)
    wp_id = wp["id"] if wp is not None else str(board.get("active_wp") or "UNKNOWN")

    codex_report: dict[str, Any] = {}
    parse_error: str | None = None
    if paths.last_message_json.exists():
        try:
            loaded = json.loads(paths.last_message_json.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                codex_report = loaded
            else:
                parse_error = "codex_last_message_not_object"
        except (OSError, json.JSONDecodeError) as exc:
            parse_error = type(exc).__name__
    else:
        parse_error = "missing_codex_last_message"

    dirty = _dirty_files(paths.repo_root)
    diff_stat = _diff_stat(paths.repo_root)

    pytest_exit: int | None = None
    pytest_tail: list[str] = []
    if not skip_tests:
        venv_py = paths.repo_root / ".venv" / "bin" / "python"
        py_bin = str(venv_py) if venv_py.exists() else sys.executable
        proc = subprocess.run(
            [py_bin, "-m", "pytest", "-q", "-k", DEFAULT_PYTEST_EXCLUSION],
            cwd=str(paths.repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        pytest_exit = proc.returncode
        combined = (proc.stdout + "\n" + proc.stderr).strip().splitlines()
        pytest_tail = combined[-20:]

    now_iso = _now_iso()
    attempt = wp.get("attempts", 0) if wp is not None else 0
    lines = [
        "# Latest Codex Handoff",
        "",
        f"- **Finished At**: `{now_iso}`",
        f"- **Work Package**: `{wp_id}` (Attempt `{attempt}`)",
        f"- **Codex Exit Code**: `{exit_code}`",
        f"- **Codex Reported Status**: `{codex_report.get('status', 'unavailable')}`",
        f"- **Codex Reported Tests Passed**: `{codex_report.get('tests_passed', 'unknown')}`",
    ]
    if parse_error:
        lines.append(f"- **Last Message Parse Note**: `{parse_error}`")
    lines.extend(["", "## Codex Summary", "", str(codex_report.get("summary") or "_No structured summary recorded._"), ""])

    if codex_report.get("changed_files"):
        lines.extend(["## Codex Listed Changed Files", ""])
        lines.extend(f"- `{item}`" for item in codex_report["changed_files"])
        lines.append("")

    if codex_report.get("open_issues"):
        lines.extend(["## Codex Open Issues", ""])
        lines.extend(f"- {item}" for item in codex_report["open_issues"])
        lines.append("")

    if codex_report.get("next_notes"):
        lines.extend(["## Codex Notes for Architect", "", str(codex_report["next_notes"]), ""])

    lines.extend(["## Live Git Status (`git status --short`)", "", "```text"])
    lines.extend(dirty or ["<clean>"])
    lines.extend(["```", "", "## Live Diff Stat (`git diff --stat`)", "", "```text", diff_stat or "<no unstaged diff>", "```", ""])

    lines.extend(["## Post-Codex Offline Pytest Check", ""])
    if skip_tests:
        lines.append("- Skipped via `--skip-tests`.")
    else:
        lines.append(f"- **Exit Code**: `{pytest_exit}`")
        lines.extend(["```text", *(pytest_tail or ["<no output>"]), "```"])
    lines.append("")

    _atomic_write_text(paths.handoff_md, "\n".join(lines))

    if wp is not None:
        wp["status"] = "awaiting_review"
    board["state"] = "AWAITING_ANTIGRAVITY_REVIEW"
    board["last_codex_finished_at"] = now_iso
    board["last_codex_exit_code"] = exit_code
    _save_board(paths, board)

    _append_history(paths, {
        "event": "finish_codex",
        "wp_id": wp_id,
        "attempt": attempt,
        "codex_exit_code": exit_code,
        "codex_status": codex_report.get("status"),
        "pytest_exit_code": pytest_exit,
        "dirty_count": len(dirty),
    })
    return {
        "action": "HANDED_OFF",
        "wp_id": wp_id,
        "state": board["state"],
        "codex_exit_code": exit_code,
        "pytest_exit_code": pytest_exit,
        "dirty_count": len(dirty),
        "handoff_path": str(paths.handoff_md),
    }


def cmd_prepare_architect(paths: AutopilotPaths) -> dict[str, Any]:
    lock, stale_cleared = _inspect_lock(paths)
    if lock is not None and lock.get("owner") == "codex":
        return {"action": "SKIP", "reason": "codex_running", "lock": lock}
    board = _load_board(paths)
    state = board.get("state")
    wp = _active_wp(board)
    dirty = _dirty_files(paths.repo_root)

    if state == "CODEX_RUNNING":
        return {
            "action": "REPAIR_OR_PLAN",
            "reason": "stale_codex_running_without_lock" if stale_cleared or lock is None else "codex_running_anomaly",
            "state": state,
            "active_wp": wp,
            "dirty_files": dirty,
            "handoff_path": str(paths.handoff_md),
            "brief_path": str(paths.brief_md),
        }
    if state == "ALL_DONE":
        return {"action": "IDLE_DONE", "active_wp": None, "dirty_files": dirty}
    if state == "AWAITING_ANTIGRAVITY_REVIEW":
        return {
            "action": "REVIEW_AND_ADVANCE",
            "active_wp": wp,
            "dirty_files": dirty,
            "handoff_path": str(paths.handoff_md),
            "brief_path": str(paths.brief_md),
            "board_path": str(paths.board_json),
        }
    if state == "READY_FOR_CODEX" and paths.brief_md.exists() and paths.brief_md.read_text(encoding="utf-8").strip():
        return {
            "action": "WAIT_FOR_CODEX",
            "active_wp": wp,
            "reason": "brief_already_dispatched",
            "dirty_files": dirty,
        }
    return {
        "action": "REPAIR_OR_PLAN",
        "reason": f"state_{state}",
        "state": state,
        "active_wp": wp,
        "dirty_files": dirty,
        "handoff_path": str(paths.handoff_md),
        "brief_path": str(paths.brief_md),
    }


def cmd_record_verdict(
    paths: AutopilotPaths,
    *,
    verdict: str,
    summary_file: Path,
    commit_sha: str | None = None,
    next_brief_file: Path | None = None,
) -> dict[str, Any]:
    board = _load_board(paths)
    wp = _active_wp(board)
    if wp is None:
        raise ValueError("Cannot record verdict when active_wp is None")
    summary_text = summary_file.read_text(encoding="utf-8").strip()
    now_iso = _now_iso()
    current_wp_id = wp["id"]

    verdict_lines = [
        "# Latest Antigravity Architect Review Verdict",
        "",
        f"- **Reviewed At**: `{now_iso}`",
        f"- **Work Package**: `{current_wp_id}` — {wp.get('title')}",
        f"- **Verdict**: `{verdict}`",
        f"- **Commit SHA**: `{commit_sha or 'not-committed'}`",
        "",
        summary_text,
        "",
    ]
    _atomic_write_text(paths.verdict_md, "\n".join(verdict_lines))

    if verdict == "READY_FOR_REVIEW":
        wp["status"] = "done"
        wp["completed_commit"] = commit_sha
        next_wp = next((item for item in board.get("work_packages", []) if item.get("status") == "queued"), None)
        if next_wp is not None:
            board["active_wp"] = next_wp["id"]
            board["state"] = "READY_FOR_CODEX"
            next_wp["status"] = "queued"
            if next_brief_file is not None:
                _atomic_write_text(paths.brief_md, next_brief_file.read_text(encoding="utf-8"))
        else:
            board["active_wp"] = None
            board["state"] = "ALL_DONE"
            if next_brief_file is not None:
                _atomic_write_text(paths.brief_md, next_brief_file.read_text(encoding="utf-8"))
    else:
        if next_brief_file is not None:
            _atomic_write_text(paths.brief_md, next_brief_file.read_text(encoding="utf-8"))
        max_attempts = int(wp.get("max_attempts", board.get("max_attempts_per_wp", 2)))
        if int(wp.get("attempts", 0)) >= max_attempts:
            wp["status"] = "blocked"
            board["state"] = "BLOCKED"
        else:
            wp["status"] = "queued"
            board["state"] = "READY_FOR_CODEX"

    _save_board(paths, board)
    _append_history(paths, {
        "event": "record_verdict",
        "wp_id": current_wp_id,
        "verdict": verdict,
        "commit_sha": commit_sha,
        "next_state": board["state"],
        "next_active_wp": board["active_wp"],
    })
    return {
        "action": "RECORDED",
        "reviewed_wp": current_wp_id,
        "verdict": verdict,
        "commit_sha": commit_sha,
        "state": board["state"],
        "active_wp": board["active_wp"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Manage 6h Antigravity x Codex autopilot handoff state.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parents[1],
        help="Repository root containing docs/autopilot/ (defaults to mdt-demo root).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Print current board state and git status.")
    sub.add_parser("prepare-codex", help="Claim lock and build prompt/schema for Codex if ready.")
    finish = sub.add_parser("finish-codex", help="Release lock, summarize diff/tests, and hand off for review.")
    finish.add_argument("--exit-code", type=int, required=True, help="Exit code of codex exec.")
    finish.add_argument("--skip-tests", action="store_true", help="Skip running pytest inside finish-codex.")
    sub.add_parser("prepare-architect", help="Inspect board and handoff readiness for Architect cycle.")
    verdict = sub.add_parser("record-verdict", help="Record Antigravity verdict and advance/remediate queue.")
    verdict.add_argument("--verdict", required=True, choices=["READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION"])
    verdict.add_argument("--summary-file", type=Path, required=True)
    verdict.add_argument("--commit-sha", default=None)
    verdict.add_argument("--next-brief-file", type=Path, default=None)
    sub.add_parser("render-board", help="Render docs/autopilot/BOARD.md from BOARD.json.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    paths = AutopilotPaths.for_root(args.repo_root)
    if args.command == "status":
        payload = cmd_status(paths)
    elif args.command == "prepare-codex":
        payload = cmd_prepare_codex(paths)
    elif args.command == "finish-codex":
        payload = cmd_finish_codex(paths, args.exit_code, skip_tests=args.skip_tests)
    elif args.command == "prepare-architect":
        payload = cmd_prepare_architect(paths)
    elif args.command == "record-verdict":
        payload = cmd_record_verdict(
            paths,
            verdict=args.verdict,
            summary_file=args.summary_file,
            commit_sha=args.commit_sha,
            next_brief_file=args.next_brief_file,
        )
    elif args.command == "render-board":
        board_md = render_board(paths)
        payload = {"rendered": str(paths.board_md), "bytes": len(board_md.encode("utf-8"))}
    else:
        raise ValueError(f"Unsupported command: {args.command}")
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
