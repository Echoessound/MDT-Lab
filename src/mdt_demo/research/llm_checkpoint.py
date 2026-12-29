"""Durable, trajectory-level checkpoints for the paired LLM benchmark."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from importlib.metadata import version
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
from tempfile import NamedTemporaryFile

from . import acrin_timing, engine, llm_benchmark, provider, provider_config, role_models, schemas, temporal_audit
from .experiments import _atomic_write_text, digest, encoded

TRAJECTORIES = tuple(llm_benchmark.TRAJECTORY_SETTINGS)
CHECKPOINT = "llm_checkpoint.sqlite3"
RESULTS = "llm_paired_results.json"
STATUS = "llm_batch_status.json"


class BatchPaused(engine.WorkflowCancelled):
    """Stop at a durable boundary; must propagate through engine.execute."""


def request_guard(plan):
    """Compare the outgoing request with the approved role before reserving a slot."""
    from .pilot_execution import request_digest

    def check(role, settings, schema, prompt_sha, fallback):
        try:
            actual = digest([role, settings, digest(schema), prompt_sha])
            if actual == request_digest(plan, role, fallback):
                return actual
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            pass
        # Ordinary errors are caught as failed opinions and allow other roles to run.
        raise BatchPaused("execution_plan_mismatch")

    return check


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def default_request_limit_per_scenario(settings):
    """B0 runs once. Each specialist runs once in B1/A4 and at most twice in B3/A1/A3."""
    roles = settings.get("role_models")
    if roles:
        return sum((1 if role == "general_reviewer" else 8) * (1 + config["transport_retries"])
                   for role, config in roles.items())
    return 33 * (1 + int(settings.get("transport_retries", 1)))


def build_plan(dataset, planned, model, repeat_index, script_path):
    if "execution_controls" in model:
        from .pilot_execution import IMPLEMENTATION

        root = Path(__file__).resolve().parents[3]
        if script_path != root / "scripts/run_llm_benchmark.py" or "dev_selection" not in dataset:
            raise ValueError("开发执行计划须由同一实现从选样原件生成。")
        fingerprints = {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in IMPLEMENTATION}
    else:
        fingerprints = _legacy_fingerprints(dataset, script_path)
    try:
        commit = subprocess.run(
            ["git", "-C", str(script_path.parent), "rev-parse", "HEAD"], capture_output=True,
            text=True, check=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = None
    scenarios = []
    snapshots = {}
    for row, case in planned:
        sid = row["scenario_id"]
        if sid in snapshots:
            raise ValueError("计划内的截点编号重复。")
        frozen = engine.freeze_context(case, row["trigger_event_id"]).model_dump(mode="json")
        sha = digest(frozen)
        if row.get("frozen_input_sha256", sha) != sha:
            raise ValueError("冻结输入与场景清单指纹不匹配。")
        scenarios.append({
            **row, "case_family_id": row.get("case_family_id", case.case_id), "frozen_input_sha256": sha,
        })
        snapshots[sid] = frozen
    return {
        "protocol_version": "llm-paired-batch-v2", "execution_mode": "llm",
        **model, "repeat_index": repeat_index,
        "dataset": dataset, "scenarios": scenarios, "trajectory_ids": list(TRAJECTORIES),
        "code_commit": commit, "implementation_sha256": fingerprints,
        "runtime": {"python": platform.python_version(), "httpx": version("httpx"), "pydantic": version("pydantic")},
    }, snapshots


def _legacy_fingerprints(dataset, script_path):
    source_files = [Path(mod.__file__) for mod in (
        acrin_timing, engine, llm_benchmark, provider, provider_config, role_models, schemas, temporal_audit,
    )] + [Path(__file__), script_path]
    if "dev_selection" in dataset:
        from . import pilot_budget, pilot_planning, pilot_run_audit

        source_files.extend(Path(mod.__file__) for mod in (pilot_budget, pilot_planning, pilot_run_audit))
    return {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files}


def _selection_usage(db, directory, plan):
    """Reconcile durable reservations before DNS and again under the writer lock."""
    try:
        (reserved,), = db.execute("SELECT reserved FROM selection_budget")
        (used,), = db.execute("SELECT count(*) FROM requests")
        limit = plan["dataset"]["dev_selection"]["request_limit"]
        if type(reserved) is not int or used != reserved or used > limit:
            raise ValueError
        attributed = 0
        for raw, slots, confirmed, retries in db.execute("""
                SELECT a.meter, count(r.id), count(r.ended),
                       coalesce(sum(CASE WHEN r.ended IS NOT NULL THEN r.retry END), 0)
                FROM attempts a LEFT JOIN requests r ON r.attempt=a.id GROUP BY a.id"""):
            # A process may die between reservation and receipt. The missing
            # receipt cannot count towards the meter, but still costs a slot.
            attributed += slots
            meter = json.loads(raw) if raw is not None else {"llm_calls": 0, "retry_count": 0}
            if (slots - confirmed > 1 or type(meter["llm_calls"]) is not int
                    or type(meter["retry_count"]) is not int
                    or meter["llm_calls"] != confirmed or meter["retry_count"] != retries):
                raise ValueError
        if attributed != reserved:
            raise ValueError
        status_path = directory / STATUS
        if status_path.is_symlink():
            raise ValueError
        if status_path.exists():
            # A stale status can lag behind the committed rows after a crash.
            status = json.loads(status_path.read_bytes())
            count = status["request_slots_reserved"]
            if (status["plan_sha256"] != digest(plan) or status["max_requests"] != limit
                    or status.get("execution_plan_sha256") != plan.get("execution_plan_sha256")
                    or type(count) is not int or not 0 <= count <= reserved):
                raise ValueError
        return reserved
    except (sqlite3.Error, OSError, TypeError, ValueError, KeyError):
        raise ValueError("开发选样检查点的请求账本不一致，无法续跑。") from None


def check_selection_checkpoint(directory: Path, binding: dict, resume: bool, *, execution_plan_sha256=None):
    """Reject a mismatched draw or cap before DNS. The writer rechecks under lock."""
    path = directory / CHECKPOINT
    if path.is_symlink() or (directory / ".llm_batch_lock.sqlite3").is_symlink():
        raise ValueError("选样批次不接受检查点链接。")
    if not resume:
        if path.exists() or (directory / RESULTS).exists() or (directory / STATUS).exists():
            raise ValueError("已有配对批次，请核对原始记录。")
        return
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
            db.execute("BEGIN")
            (plan, budget), = db.execute("SELECT plan, budget FROM manifest")
            previous = json.loads(plan)
            if digest(previous["dataset"]["dev_selection"]) != digest(binding) or budget != binding["request_limit"]:
                raise ValueError
            from .pilot_execution import check_execution

            if check_execution(previous, execution_plan_sha256) != execution_plan_sha256:
                raise ValueError
            _selection_usage(db, directory, previous)
    except (sqlite3.Error, TypeError, ValueError, KeyError):
        raise ValueError("无法按本轮开发选样和累计限额恢复检查点。") from None


@contextmanager
def open_checkpoint(directory, plan, resume, max_requests):
    # A separate SQLite writer lock covers the network call without holding a
    # transaction on the actual checkpoint. SQLite releases it on process death.
    with closing(sqlite3.connect(directory / ".llm_batch_lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise ValueError("已有进程在操作这个批次，请等待当前运行结束。") from exc
        path = directory / CHECKPOINT
        if not path.exists() and ((directory / RESULTS).exists() or resume):
            raise ValueError("本目录没有对应的可恢复检查点；请核实路径，旧结果请保留。")
        with closing(sqlite3.connect(path)) as db:
            db.row_factory = sqlite3.Row
            db.executescript("""
                CREATE TABLE IF NOT EXISTS manifest (plan TEXT NOT NULL, budget INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS attempts (
                    id INTEGER PRIMARY KEY, scenario TEXT NOT NULL, trajectory TEXT NOT NULL,
                    number INTEGER NOT NULL, state TEXT NOT NULL, started TEXT NOT NULL, ended TEXT,
                    error TEXT, result TEXT, meter TEXT, UNIQUE(scenario, trajectory, number));
                CREATE TABLE IF NOT EXISTS requests (
                    id INTEGER PRIMARY KEY, attempt INTEGER NOT NULL, retry INTEGER NOT NULL,
                    started TEXT NOT NULL, ended TEXT);
                CREATE TABLE IF NOT EXISTS matrices (scenario TEXT PRIMARY KEY, matrix TEXT NOT NULL);
            """)
            previous = db.execute("SELECT plan, budget FROM manifest").fetchone()
            binding = plan.get("dataset", {}).get("dev_selection")
            if binding and (max_requests != binding["request_limit"] or (previous and previous["budget"] != max_requests)):
                raise ValueError("不能更改选样批次的累计请求限额。")
            if previous:
                if encoded(plan) != previous["plan"]:
                    raise ValueError("输入、模型、提示词、实现或重复编号与检查点不一致。请使用新的输出目录。")
                if not resume:
                    raise ValueError("输出目录已有批次；续跑请显式使用 --resume。")
            if previous is None and resume:
                raise ValueError("该检查点没有可恢复的计划。")
            used = (_selection_usage(db, directory, plan) if binding and previous
                    else db.execute("SELECT count(*) FROM requests").fetchone()[0])
            if max_requests is None:
                per_scenario = default_request_limit_per_scenario(plan)
                budget = previous["budget"] if previous else per_scenario * len(plan["scenarios"])
            else:
                budget = max_requests
            if budget < used:
                raise ValueError("请求上限低于该批次已经登记的请求数。")
            with db:
                if previous:
                    db.execute("UPDATE manifest SET budget=?", (budget,))
                else:
                    db.execute("INSERT INTO manifest VALUES (?, ?)", (encoded(plan), budget))
                    if binding:
                        if used or (directory / STATUS).exists():
                            raise ValueError("已有选样批次记录，无法重新初始化额度。")
                        db.execute("CREATE TABLE selection_budget (reserved INTEGER NOT NULL)")
                        db.execute("INSERT INTO selection_budget VALUES (0)")
                db.execute("UPDATE attempts SET state='interrupted', ended=?, error='process_interrupted' "
                           "WHERE state='running'", (_now(),))
            yield db, budget


class TrajectoryCheckpoint:
    def __init__(self, db, directory, plan, budget, max_trajectories, retry_failed):
        self.db, self.directory, self.plan = db, directory, plan
        self.budget, self.max_trajectories, self.retry_failed = budget, max_trajectories, retry_failed
        self.used = db.execute("SELECT count(*) FROM requests").fetchone()[0]
        self.executed = 0
        self.attempt_id = self.request_id = None

    def before_request(self, retry):
        if self.attempt_id is None:
            raise RuntimeError("missing active trajectory")
        if self.request_id is not None:
            raise BatchPaused("unconfirmed_request")
        if self.used >= self.budget:
            raise BatchPaused("request_budget")
        with self.db:
            if self.plan.get("dataset", {}).get("dev_selection"):
                # Keep an independent high-water mark even when a process dies
                # before a receipt or status file can record the reservation.
                changed = self.db.execute(
                    "UPDATE selection_budget SET reserved=reserved+1 WHERE reserved=?", (self.used,)
                ).rowcount
                if changed != 1:
                    raise BatchPaused("request_ledger")
            self.request_id = self.db.execute(
                "INSERT INTO requests (attempt, retry, started) VALUES (?, ?, ?)",
                (self.attempt_id, int(retry > 0), _now()),
            ).lastrowid
        self.used += 1

    def after_request(self, meter):
        with self.db:
            self.db.execute("UPDATE requests SET ended=? WHERE id=?", (_now(), self.request_id))
            self.db.execute("UPDATE attempts SET meter=? WHERE id=?", (encoded(meter), self.attempt_id))
        self.request_id = None

    def bind_llm(self, llm):
        llm.before_http_attempt = self.before_request
        llm.after_http_attempt = self.after_request
        return llm

    def _archive_previous_export(self):
        current = self.directory / RESULTS
        if current.exists():
            with current.open("rb") as fp:
                previous_sha = hashlib.file_digest(fp, "sha256").hexdigest()
            os.replace(current, self.directory / f"llm_paired_results.{previous_sha}.json")

    def run(self, scenario, trajectory, execute):
        latest = self.db.execute(
            "SELECT * FROM attempts WHERE scenario=? AND trajectory=? ORDER BY number DESC LIMIT 1",
            (scenario, trajectory),
        ).fetchone()
        if latest and (latest["state"] == "completed" or
                       (latest["state"] == "failed" and not self.retry_failed and latest["result"])):
            return json.loads(latest["result"])
        if latest and latest["state"] in {"failed", "interrupted"} and not self.retry_failed:
            raise BatchPaused("retry_failed_required")
        if self.max_trajectories is not None and self.executed >= self.max_trajectories:
            raise BatchPaused("trajectory_limit")
        if self.used >= self.budget:
            raise BatchPaused("request_budget")
        self._archive_previous_export()
        with self.db:
            self.db.execute("DELETE FROM matrices WHERE scenario=?", (scenario,))
            self.attempt_id = self.db.execute(
                "INSERT INTO attempts (scenario, trajectory, number, state, started) VALUES (?, ?, ?, 'running', ?)",
                (scenario, trajectory, latest["number"] + 1 if latest else 1, _now()),
            ).lastrowid
        self.executed += 1
        try:
            result = execute()
            if self.request_id is not None:
                raise BatchPaused("unconfirmed_request")
            state = "completed" if result["status"] == "completed" else "failed"
            with self.db:
                self.db.execute("UPDATE attempts SET state=?, ended=?, result=?, error=? WHERE id=?",
                                (state, _now(), encoded(result), result.get("error_code"), self.attempt_id))
            return result
        except (BatchPaused, KeyboardInterrupt, Exception) as exc:
            state = ("interrupted" if self.request_id is not None or isinstance(exc, KeyboardInterrupt) else
                     "paused" if isinstance(exc, BatchPaused) else "failed")
            # Never persist exception text, which may contain a provider body or credentials.
            with self.db:
                self.db.execute("UPDATE attempts SET state=?, ended=?, error=? WHERE id=?",
                                (state, _now(), type(exc).__name__, self.attempt_id))
            if not isinstance(exc, (BatchPaused, KeyboardInterrupt)):
                raise BatchPaused("trajectory_exception") from exc
            raise
        finally:
            self.attempt_id = self.request_id = None

    def counts(self):
        counts = {key: 0 for key in ("completed", "failed", "interrupted", "paused", "pending")}
        for row in self.db.execute("""
                SELECT state, count(*) AS n FROM attempts WHERE id IN (
                    SELECT max(id) FROM attempts GROUP BY scenario, trajectory) GROUP BY state"""):
            counts[row["state"]] = row["n"]
        counts["pending"] = len(self.plan["scenarios"]) * len(TRAJECTORIES) - sum(counts.values())
        return counts

    def publish_status(self, status, reason=None):
        payload = {
            "plan_sha256": digest(self.plan), "batch_status": status, "pause_reason": reason,
            "trajectories": self.counts(), "max_requests": self.budget,
            "request_slots_reserved": self.used, "attempts_this_invocation": self.executed,
        }
        if "execution_plan_sha256" in self.plan:
            payload["execution_plan_sha256"] = self.plan["execution_plan_sha256"]
        _atomic_write_text(self.directory / STATUS, json.dumps(payload, indent=2) + "\n")

    def save_matrix(self, sid, matrix):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO matrices VALUES (?, ?)", (sid, encoded(matrix)))

    def publish_results(self):
        """Stream one completed scenario at a time and count costs across *all* attempts."""
        counts = self.counts()
        history, meters = [], []
        for row in self.db.execute("""
                SELECT a.id, a.scenario, a.trajectory, a.number, a.state, a.started, a.ended, a.error, a.meter,
                       count(r.id) AS slots, coalesce(sum(r.retry),0) AS retries,
                       count(r.id)-count(r.ended) AS unconfirmed
                FROM attempts a LEFT JOIN requests r ON r.attempt=a.id GROUP BY a.id ORDER BY a.id"""):
            meter = json.loads(row["meter"]) if row["meter"] else llm_benchmark.aggregate_usage_meters([])
            meter.update(llm_calls=row["slots"], retry_count=row["retries"])
            if row["unconfirmed"]:
                meter.update(prompt_tokens=None, completion_tokens=None)
            meters.append(meter)
            history.append({k: row[k] for k in (
                "id", "scenario", "trajectory", "number", "state", "started", "ended", "error", "slots", "unconfirmed"
            )} | {"usage": meter})
        suite = llm_benchmark.aggregate_usage_meters(meters)
        suite["wall_clock_ms"] = round(sum(
            (datetime.fromisoformat(row["ended"]) - datetime.fromisoformat(row["started"])).total_seconds() * 1000
            for row in history
        ), 2)
        status = "completed_with_failures" if counts["failed"] else "completed"
        payload = {
            **self.plan, "plan_sha256": digest(self.plan), "batch_status": status,
            "scenario_count": len(self.plan["scenarios"]), "suite_metrics": suite,
            "max_requests": self.budget, "attempt_history": history, "checkpoint": CHECKPOINT,
        }
        target = self.directory / RESULTS
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.directory, delete=False) as fp:
                tmp = Path(fp.name)
                fp.write(encoded(payload)[:-1] + ',"matrices":{')
                for index, scenario in enumerate(self.plan["scenarios"]):
                    sid = scenario["scenario_id"]
                    row = self.db.execute("SELECT matrix FROM matrices WHERE scenario=?", (sid,)).fetchone()
                    if row is None:
                        raise ValueError("缺少计划截点的矩阵，无法导出。")
                    if index:
                        fp.write(",")
                    fp.write(json.dumps(sid) + ":" + row[0])
                fp.write("}}\n")
            os.replace(tmp, target)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        self.publish_status(status)
        return status, suite
