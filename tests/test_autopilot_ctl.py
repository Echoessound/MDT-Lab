"""Unit tests for the 6h Antigravity x Codex autopilot state machine."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "autopilot_ctl.py"


def _run_ctl(repo: Path, *args: str) -> dict:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_PATH), "--repo-root", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _init_repo(
    tmp_path: Path,
    *,
    branch: str = "feat/unified-dev",
    expected_branch: str = "feat/unified-dev",
    max_attempts: int = 2,
) -> Path:
    repo = tmp_path / "repo"
    (repo / "docs" / "autopilot").mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-b", branch], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test User"], check=True)

    board = {
        "protocol_version": "autopilot-board-v1",
        "branch": expected_branch,
        "codex_binary": "/Users/echo/.local/bin/codex",
        "codex_model": "gpt-6.2-sol",
        "max_attempts_per_wp": max_attempts,
        "state": "READY_FOR_CODEX",
        "active_wp": "WP-1",
        "updated_at": "2026-12-10T01:40:00+08:00",
        "last_codex_started_at": None,
        "last_codex_finished_at": None,
        "last_codex_exit_code": None,
        "work_packages": [
            {"id": "WP-1", "title": "First WP", "status": "queued", "attempts": 0, "max_attempts": max_attempts, "completed_commit": None},
            {"id": "WP-2", "title": "Second WP", "status": "queued", "attempts": 0, "max_attempts": max_attempts, "completed_commit": None},
        ],
    }
    (repo / "docs" / "autopilot" / "BOARD.json").write_text(json.dumps(board, indent=2), encoding="utf-8")
    (repo / "docs" / "autopilot" / "CURRENT_BRIEF.md").write_text("# WP-1 Brief\nImplement step 1.\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    return repo


def test_prepare_and_finish_codex_roundtrip(tmp_path: Path):
    repo = _init_repo(tmp_path)
    rendered = _run_ctl(repo, "render-board")
    assert Path(rendered["rendered"]).exists()

    prep = _run_ctl(repo, "prepare-codex")
    assert prep["action"] == "RUN"
    assert prep["wp_id"] == "WP-1"
    assert prep["model"] == "gpt-6.2-sol"
    assert Path(prep["prompt_path"]).exists()
    assert Path(prep["schema_path"]).exists()

    # Concurrent invocation while lock is active must skip cleanly.
    skip = _run_ctl(repo, "prepare-codex")
    assert skip["action"] == "SKIP"
    assert skip["reason"] == "lock_active"

    # Simulate Codex structured last-message output and an uncommitted change.
    (repo / "work.txt").write_text("edited by codex\n", encoding="utf-8")
    last_msg = {
        "wp_id": "WP-1",
        "status": "completed",
        "summary": "Implemented WP-1 deliverables cleanly.",
        "changed_files": ["work.txt"],
        "tests_run": ["pytest tests/test_unit.py"],
        "tests_passed": True,
        "open_issues": [],
        "next_notes": "Ready for 3-way parallel review.",
    }
    Path(prep["output_path"]).write_text(json.dumps(last_msg), encoding="utf-8")

    finished = _run_ctl(repo, "finish-codex", "--exit-code", "0", "--skip-tests")
    assert finished["action"] == "HANDED_OFF"
    assert finished["state"] == "AWAITING_ANTIGRAVITY_REVIEW"
    handoff_md = Path(finished["handoff_path"]).read_text(encoding="utf-8")
    assert "Implemented WP-1 deliverables cleanly." in handoff_md
    assert "?? work.txt" in handoff_md

    arch = _run_ctl(repo, "prepare-architect")
    assert arch["action"] == "REVIEW_AND_ADVANCE"
    assert arch["active_wp"]["id"] == "WP-1"


def test_finish_codex_missing_message_and_stale_lock_recovery(tmp_path: Path):
    repo = _init_repo(tmp_path)
    runtime_dir = repo / "docs" / "autopilot" / ".runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    stale_lock = {
        "owner": "codex",
        "pid": 99999,
        "started_at": "2026-12-09T00:00:00+08:00",
        "started_epoch": time.time() - 5 * 3600,
        "wp_id": "WP-1",
    }
    (runtime_dir / "autopilot.lock").write_text(json.dumps(stale_lock), encoding="utf-8")

    # Stale lock (>3h) is cleared automatically before dispatching.
    prep = _run_ctl(repo, "prepare-codex")
    assert prep["action"] == "RUN"

    # finish-codex still succeeds cleanly even if codex failed before writing output JSON.
    finished = _run_ctl(repo, "finish-codex", "--exit-code", "2", "--skip-tests")
    assert finished["action"] == "HANDED_OFF"
    assert "missing_codex_last_message" in Path(finished["handoff_path"]).read_text(encoding="utf-8")


def test_prepare_codex_skips_wrong_branch_and_records_verdict_progression(tmp_path: Path):
    repo = _init_repo(tmp_path, branch="other-branch")
    skip_branch = _run_ctl(repo, "prepare-codex")
    assert skip_branch["action"] == "SKIP"
    assert skip_branch["reason"] == "wrong_branch:other-branch"

    repo2 = _init_repo(tmp_path / "case2", max_attempts=2)
    wait_arch = _run_ctl(repo2, "prepare-architect")
    assert wait_arch["action"] == "WAIT_FOR_CODEX"

    # Attempt 1 -> DEFER_DECISION keeps WP-1 queued for retry 2.
    _run_ctl(repo2, "prepare-codex")
    _run_ctl(repo2, "finish-codex", "--exit-code", "0", "--skip-tests")
    summary_file = tmp_path / "summary.md"
    summary_file.write_text("Need retry on edge case.", encoding="utf-8")
    remediation_file = tmp_path / "remediation.md"
    remediation_file.write_text("# WP-1 Retry\nFix edge case.\n", encoding="utf-8")

    defer1 = _run_ctl(
        repo2,
        "record-verdict",
        "--verdict", "DEFER_DECISION",
        "--summary-file", str(summary_file),
        "--next-brief-file", str(remediation_file),
    )
    assert defer1["state"] == "READY_FOR_CODEX"
    assert defer1["active_wp"] == "WP-1"
    assert "Fix edge case." in (repo2 / "docs" / "autopilot" / "CURRENT_BRIEF.md").read_text(encoding="utf-8")

    # Attempt 2 -> READY_FOR_REVIEW advances to WP-2.
    _run_ctl(repo2, "prepare-codex")
    _run_ctl(repo2, "finish-codex", "--exit-code", "0", "--skip-tests")
    wp2_brief = tmp_path / "wp2_brief.md"
    wp2_brief.write_text("# WP-2 Brief\nNext stage.\n", encoding="utf-8")
    ok1 = _run_ctl(
        repo2,
        "record-verdict",
        "--verdict", "READY_FOR_REVIEW",
        "--summary-file", str(summary_file),
        "--commit-sha", "abc1234",
        "--next-brief-file", str(wp2_brief),
    )
    assert ok1["state"] == "READY_FOR_CODEX"
    assert ok1["active_wp"] == "WP-2"

    # Exhausting WP-2 attempts on DEFER_DECISION transitions to BLOCKED.
    for _ in range(2):
        _run_ctl(repo2, "prepare-codex")
        _run_ctl(repo2, "finish-codex", "--exit-code", "0", "--skip-tests")
        last = _run_ctl(
            repo2,
            "record-verdict",
            "--verdict", "DEFER_DECISION",
            "--summary-file", str(summary_file),
        )
    assert last["state"] == "BLOCKED"
    status = _run_ctl(repo2, "status")
    assert status["state"] == "BLOCKED"
