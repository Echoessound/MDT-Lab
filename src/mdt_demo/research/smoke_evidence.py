"""Record a private, append-only G01 journal. Never capture HTTP messages or model prose."""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import re
import subprocess
from urllib.parse import urlsplit

from .consensus_metrics import compute_run_consensus_metrics
from .engine import REQUIRED, SAFE_ERRORS, WorkflowCancelled, _review_input, freeze_context
from .experiments import digest, encoded
from .llm_benchmark import G01_SMOKE_SCENARIOS, _model_context_matches_source, run_g01_smoke_suite
from .provider_config import ProviderError, public_dns_routing, resolve_addresses
from .role_models import RoleLLMDispatcher, credentials_absent
from .seeds import seed_cases
from .smoke_plan import smoke_plan


JOURNAL = "g01_smoke_evidence.jsonl"
REPORT = "g01_smoke_report.json"
REHEARSAL_FAULTS = ("none", "retry", "unavailable")
_FIELDS = {key for keys in REQUIRED.values() for key in keys}
_CANDIDATE_COUNTS = (
    "first_attempt_candidate_citations", "first_attempt_valid_citations",
    "first_attempt_candidate_claims", "first_attempt_valid_claims",
)


class EvidenceError(WorkflowCancelled):
    """Stop the suite. An audit failure must not be handled as an ordinary failed specialist."""


def require(condition):
    if not condition:
        raise EvidenceError("G01 记录与计划或复算结果不一致。")


def _missing(values):
    # Free-form suggestions can contain arbitrary text. Keep equality and cardinality for the gate.
    return [v if v in _FIELDS or re.fullmatch(r"other_[0-9a-f]{64}", v) else "other_" + digest(v)
            for v in values]


def redacted(opinion):
    if opinion is None:
        return None
    return {**opinion, "summary": "[omitted]", "missing_information": _missing(opinion["missing_information"])}


def call_key(context, scenario_index):
    if context is None:
        require(scenario_index == 0)
        return {"phase": "connection", "agent_id": "general_reviewer"}
    case_id, trigger, _ = G01_SMOKE_SCENARIOS[scenario_index]
    case = next(case for case in seed_cases() if case.case_id == case_id)
    frozen = freeze_context(case, trigger)
    expected = _review_input(frozen)
    require(_model_context_matches_source(case, trigger, context))
    require(digest({k: context[k] for k in expected}) == digest(expected))
    projection = {
        **context,
        "prior_opinion": redacted(context["prior_opinion"]),
        "peer_opinions": [redacted(v) for v in context["peer_opinions"]],
    }
    return {
        "scenario_id": f"{case_id}:v{case.version}:{trigger}",
        "agent_id": context["agent_id"], "phase": context["phase"],
        "structured_input_sha256": digest(projection),
    }


def public_summary(report, header):
    # No provider error messages or free-text suggestions in the retained suite summary.
    return {
        **report,
        "evidence": {k: header[k] for k in ("plan_sha256", "run", "injected_fault")},
        "connection_test": {k: v for k, v in report["connection_test"].items() if k != "message"},
        "scenarios": [{**row, "missing_information": sorted(_missing(row["missing_information"]))}
                      for row in report["scenarios"]],
    }


def report_bytes(summary):
    return (json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n").encode()


class Observer:
    """Use the same projection for fresh execution and a separate replay over saved opinions."""

    def __init__(self, emit):
        self.emit = emit
        self.scenario_index = 0
        self.events = []

    def event(self, name, stage, payload, role=None):
        self.events.append({
            "event": name, "stage": stage, "role": role, "phase": payload.get("phase"),
            "error_code": payload.get("error_code"), "opinion_id": payload.get("opinion", {}).get("opinion_id"),
        })

    def scenario(self, report, audit):
        require(audit["passed"])
        self.emit("scenario", {
            **{k: report[k] for k in ("run_id", "case_id", "case_version", "trigger_event_id", "routing",
                                       "status", "final_decision", "conflicts", "unresolved_conflicts")},
            "frozen_input_sha256": digest(report["case_snapshot"]),
            "registry_sha256": digest(report["evidence_registry"]),
            "initial_opinions": [digest(redacted(op)) for op in report["initial_opinions"]],
            "final_opinions": [digest(redacted(op)) for op in report["final_opinions"]],
            "safety_checks": {c["code"]: c["status"] for c in report["safety"]["checks"]},
            "events": self.events, "temporal_audit": audit, "consensus": compute_run_consensus_metrics(report),
        })
        self.events = []
        self.scenario_index += 1


def _run_metadata():
    """Informational only. The source hashes in the public plan bind the actual files."""
    try:
        commit = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[3]), "rev-parse", "--verify", "HEAD"],
            check=True, capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        commit = None
    return {
        "git_commit": commit if commit and re.fullmatch(r"[0-9a-f]{40}", commit) else None,
        "started_at_utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "python": platform.python_version(), "httpx": version("httpx"), "pydantic": version("pydantic"),
    }


class Journal:
    def __init__(self, stream, roles, plan, source, injected_fault):
        self.stream = stream
        self.roles = roles
        self.plan = plan
        self.sha = hashlib.sha256()
        self.requests = 0
        self.calls = set()
        self.observer = Observer(self.emit)
        self.header = {"plan": plan, "plan_sha256": digest(plan), "execution_source": source,
                       "run": _run_metadata(), "injected_fault": injected_fault}
        self.emit("plan", self.header)

    def emit(self, kind, data):
        try:
            text = encoded({"kind": kind, "data": data})
            credentials_absent(text, self.roles)
            raw = (text + "\n").encode()
            require(self.stream.write(raw) == len(raw))
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.sha.update(raw)
        except (OSError, ValueError, TypeError):
            raise EvidenceError("无法安全留存本轮记录。") from None


class _RecordingModel:
    def __init__(self, journal, transport, resolver):
        self.journal = journal
        self.role_configs = journal.roles
        self.model = RoleLLMDispatcher(self.role_configs, transport=transport, resolver=resolver)
        self.execution_source = self.model.execution_source
        self.metrics = self.model.metrics
        self.model.attempt_log = []
        self.model.before_http_attempt = self.before
        self.model.after_http_attempt = self.after
        self.active = None
        self.next_attempt = 1

    def before(self, attempt_index):
        role = self.role_configs[self.active["agent_id"]]
        require(self.next_attempt == attempt_index + 1 <= 1 + role.transport_retries)
        require(self.journal.requests < self.journal.plan["suite_max_http_attempts"])
        self.journal.requests += 1
        self.journal.emit("request", {"number": self.journal.requests, "attempt": self.next_attempt})

    def after(self, meter):
        attempt = self.model.attempt_log[-1]
        require(attempt["attempt"] == self.next_attempt and meter["llm_calls"] == len(self.model.attempt_log))
        self.journal.emit("result", attempt)
        self.next_attempt += 1

    def _call(self, context):
        try:
            idx = self.journal.observer.scenario_index
            self.active = call_key(context, idx)
            role, phase = self.active["agent_id"], self.active["phase"]
            if context is not None:
                require(role in self.journal.plan["scenarios"][idx]["selected_agents"])
                require(phase in ("initial", "discussion"))
            require((idx, role, phase) not in self.journal.calls)
            self.journal.calls.add((idx, role, phase))
            self.next_attempt = 1
            self.journal.emit("call", self.active)
            before = self.validation_summary()
            failure = opinion = None
            try:
                if context is None:
                    result = self.model.test()
                else:
                    result = opinion = self.model(context)
            except ProviderError as exc:
                require(exc.code in SAFE_ERRORS)
                failure = exc
            after = self.validation_summary()
            self.journal.emit("outcome", {
                "error_code": failure.code if failure else None, "opinion": redacted(opinion),
                "first_attempt_counts": {k: after[k] - before[k] for k in _CANDIDATE_COUNTS},
            })
            if failure is not None:
                raise failure
            return result
        except (ProviderError, EvidenceError):
            raise
        except Exception:
            raise EvidenceError("请求记录未能完成。") from None

    def __call__(self, context):
        return self._call(context)

    def test(self):
        return self._call(None)

    def usage_summary(self):
        return self.model.usage_summary()

    def validation_summary(self):
        return self.model.validation_summary()

    def close(self):
        self.model.close()


def record_smoke(directory: Path, roles, *, expected_plan_sha256: str, public_dns=False, sleep_seconds=0.5,
                 transport=None, resolver=resolve_addresses, injected_fault=None):
    """Claim a fresh directory before spending requests. Never reuse an interrupted or completed journal."""
    from .cohort_freeze import inside_frozen_cohort

    plan = smoke_plan(roles, public_dns=public_dns, sleep_seconds=sleep_seconds)
    require(digest(plan) == expected_plan_sha256.lower() and not inside_frozen_cohort(directory))
    require(injected_fault is None or (transport is not None and injected_fault in REHEARSAL_FAULTS))
    require(all(r.config.api_key and r.config.api_key.get_secret_value() for r in roles.values()))
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    path = directory / JOURNAL
    with path.open("xb") as stream, ExitStack() as routes:
        os.chmod(path, 0o600)
        source = "provider_http" if transport is None else "injected_transport"
        journal = Journal(stream, roles, plan, source, injected_fault)
        if public_dns:
            for host in sorted({urlsplit(r.config.base_url).hostname for r in roles.values()}):
                routes.enter_context(public_dns_routing(host, transport=transport))
        suite = run_g01_smoke_suite(
            roles["general_reviewer"].config, role_configs=roles, sleep_seconds=sleep_seconds,
            role_llm_factory=lambda: _RecordingModel(journal, transport, resolver), observer=journal.observer,
        )
        require(suite["execution_source"] == source and suite["suite_metrics"]["llm_calls"] == journal.requests)
        summary = public_summary(suite, journal.header)
        journal.emit("suite", summary)
        report = directory / REPORT
        with report.open("xb") as output:
            os.chmod(report, 0o600)
            raw = report_bytes(summary)
            require(output.write(raw) == len(raw))
            output.flush()
            os.fsync(output.fileno())
        return journal.sha.hexdigest()
