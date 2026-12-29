"""Rebuild G01 from structured opinions and attempt receipts, without constructing a provider."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re

from .engine import validate_output
from .experiments import _unique_json_keys, digest, encoded
from .llm_benchmark import run_g01_smoke_suite
from .provider import (
    ALLOWED_FINISH_REASONS, _CANDIDATE_ERROR_KINDS, _EVIDENCE_FAILURES, _TRANSPORT_ERRORS,
    summarize_validation, validation_counts,
)
from .provider_config import ProviderError
from .smoke_evidence import (
    REHEARSAL_FAULTS, EvidenceError, Observer, _CANDIDATE_COUNTS, call_key, public_summary, redacted,
    report_bytes, require,
)
from .smoke_plan import replay_roles


_PRE_REQUEST = {"LLM_DNS_ERROR", "LLM_PRIVATE_DESTINATION", "LLM_NOT_CONFIGURED"}
_HTTP_ERRORS = {
    "http_auth_error": "LLM_AUTHENTICATION_ERROR", "http_rate_limit": "LLM_RATE_LIMIT",
    "http_server_error": "LLM_PROVIDER_ERROR", "http_thinking_rejected": "LLM_REQUEST_REJECTED",
    "http_request_rejected": "LLM_REQUEST_REJECTED",
}
_NETWORK = {"http_error", *(label for _, label in _TRANSPORT_ERRORS)}
_RETRY = {*_NETWORK, "http_rate_limit", "http_server_error", "http_thinking_rejected"}
_FIELDS = {"attempt", "error_code", "error_kind", "finish_reason", "wall_clock_ms",
           "prompt_tokens", "completion_tokens"}


def _number(n):
    return type(n) in (float, int) and math.isfinite(n) and n >= 0


def _valid_attempt(row, previous, settings):
    """Return whether another request is required under the provider retry policy."""
    require(row.keys() == _FIELDS and _number(row["wall_clock_ms"]))
    number = row["attempt"]
    require(type(number) is int and number == len(previous) + 1 <= settings.transport_retries + 1)
    reason, kind, error = row["finish_reason"], row["error_kind"], row["error_code"]
    require(reason is None or reason in ALLOWED_FINISH_REASONS)
    for side in ("prompt_tokens", "completion_tokens"):
        value = row[side]
        require(value is None or (type(value) is int and value >= 0))
    if kind is None:
        require(error is None and reason in (None, "stop"))
        return False
    require(kind in _CANDIDATE_ERROR_KINDS)
    if kind in _NETWORK or kind in _HTTP_ERRORS or kind == "invalid_envelope":
        require(reason is None and row["prompt_tokens"] is None and row["completion_tokens"] is None)
    if kind in _NETWORK:
        require(error == ("LLM_TIMEOUT" if kind.endswith("timeout") else "LLM_NETWORK_ERROR"))
    elif kind in _HTTP_ERRORS:
        require(error == _HTTP_ERRORS[kind])
        if kind == "http_thinking_rejected":
            require(number == 1 and settings.thinking_mode in ("enabled", "disabled"))
    elif kind == "model_refused":
        require(error == "LLM_REFUSED")
    else:
        require(error == "LLM_INVALID_OUTPUT")
        if kind == "output_truncated":
            require(reason == "length")
        elif kind == "content_filtered":
            require(reason == "content_filter")
        elif kind == "incomplete_finish_reason":
            require(reason not in (None, "stop", "length", "content_filter"))
        elif kind != "malformed_choices":
            require(reason in (None, "stop"))
    if number > settings.transport_retries:
        return False
    return kind in _RETRY or (error == "LLM_INVALID_OUTPUT" and
                              all(a["error_code"] != "LLM_INVALID_OUTPUT" for a in previous))


def _usage(attempts):
    result = {"llm_calls": len(attempts), "retry_count": sum(a["attempt"] > 1 for a in attempts)}
    for side in ("prompt", "completion"):
        values = [a[f"{side}_tokens"] for a in attempts if a[f"{side}_tokens"] is not None]
        result[f"known_{side}_tokens"] = sum(values)
        result[f"{side}_usage_requests"] = len(values)
        result[f"{side}_tokens"] = sum(values) if values and len(values) == len(attempts) else None
    return result


def _add_counts(total, counts, attempts, opinion, is_probe):
    require(counts.keys() == set(_CANDIDATE_COUNTS))
    require(all(type(x) is int and x >= 0 for x in counts.values()))
    for item in ("citations", "claims"):
        require(counts[f"first_attempt_valid_{item}"] <= counts[f"first_attempt_candidate_{item}"])
    if is_probe or not attempts:
        require(not any(counts.values()))
        return
    kind = attempts[0]["error_kind"]
    if kind is None:
        for item, key in (("citations", "evidence_ids"), ("claims", "claims")):
            # Counters check raw values before schema validation strips whitespace.
            # The original strings are deliberately unavailable for offline inspection.
            require(counts[f"first_attempt_candidate_{item}"] == len(opinion[key]))
    elif kind not in {*_EVIDENCE_FAILURES, "schema_validation_error", "invalid_output"}:
        require(not any(counts.values()))
    for k, v in counts.items():
        total[k] += v
    total["first_attempt_calls"] += 1
    if kind is None:
        total["first_attempt_valid"] += 1
    elif kind in _EVIDENCE_FAILURES:
        total["first_attempt_evidence_failures"] += 1
    elif attempts[0]["error_code"] == "LLM_INVALID_OUTPUT":
        total["first_attempt_schema_failures"] += 1
        total["first_attempt_truncation_failures"] += int(kind == "output_truncated")
    else:
        total["first_attempt_http_or_refusal_failures"] += 1
    total["retry_recovered"] += int(opinion is not None and len(attempts) > 1)
    total["final_valid_calls" if opinion is not None else "final_failed_calls"] += 1


class _PrefixEnd(EvidenceError):
    """A well-formed line ended before the next required record."""


class _JournalReader:
    def __init__(self, raw):
        self.rows = []
        # Require the same unambiguous, newline-terminated JSONL bytes as the writer.
        for line in raw.splitlines(keepends=True):
            row = json.loads(line, object_pairs_hook=_unique_json_keys)
            require(row.keys() == {"kind", "data"} and type(row["data"]) is dict)
            require((encoded(row) + "\n").encode() == line)
            self.rows.append(row)
        self.position = 0
        self.observer = Observer(self.match)
        self.requests = 0
        self.confirmed = []
        self.calls = 0
        self.scenarios = []
        self.times = []
        self.failures = Counter()
        self.errors = Counter()

    def take(self, kind):
        if self.position == len(self.rows):
            raise _PrefixEnd("G01 留证尚未完成。")
        require(self.rows[self.position]["kind"] == kind)
        data = self.rows[self.position]["data"]
        self.position += 1
        return data

    def match(self, kind, data):
        require(digest(self.take(kind)) == digest(data))
        if kind == "scenario":
            self.scenarios.append(data)


class _ReplayModel:
    """The workflow sees structured recorded opinions or the same terminal provider error."""

    def __init__(self, reader, roles, source):
        self.reader = reader
        self.role_configs = roles
        self.execution_source = source
        self.attempts = []
        self.metrics = _usage([])
        self.counts = validation_counts()
        self.modes = set()

    def _call(self, context):
        try:
            return self._replay(context)
        except (EvidenceError, ProviderError):
            raise
        except Exception:
            # The engine otherwise turns an invalid record into an ordinary agent failure.
            raise EvidenceError("G01 调用未通过复算。") from None

    def _replay(self, context):
        reader = self.reader
        key = call_key(context, reader.observer.scenario_index)
        reader.match("call", key)
        reader.calls += 1
        role = key["agent_id"]
        settings = self.role_configs[role]
        attempts = []
        while reader.position < len(reader.rows) and reader.rows[reader.position]["kind"] == "request":
            reader.requests += 1
            reader.match("request", {"number": reader.requests, "attempt": len(attempts) + 1})
            record = reader.take("result")
            should_retry = _valid_attempt(record, attempts, settings)
            reader.confirmed.append(record)
            if record["error_code"] is not None:
                reader.errors[record["error_code"]] += 1
            attempts.append(record)
            if not should_retry:
                break
        data = reader.take("outcome")
        require(data.keys() == {"opinion", "error_code", "first_attempt_counts"})
        error, opinion = data["error_code"], data["opinion"]
        if attempts:
            require(not should_retry and error == attempts[-1]["error_code"])
            self.modes.add(settings.response_format_mode)
        else:
            require(error in _PRE_REQUEST)
        require((opinion is None) == (context is None or error is not None))
        if opinion is not None:
            require(redacted(opinion) == opinion)
            # Rebuild role attribution and strict known/unknown totals from the attempts.
            usage = _usage(attempts)
            metadata = settings.metadata()
            require(digest(opinion["model_info"]) == digest({
                **{k: metadata[k] for k in ("provider", "model", "prompt_version")},
                "attempts": len(attempts), "prompt_tokens": usage["prompt_tokens"],
                "completion_tokens": usage["completion_tokens"],
            }))
            checked = validate_output(opinion, role, context["evidence_registry"], "op_replay")
            expected = {k: v for k, v in checked.items() if k not in ("opinion_id", "evidence_refs")}
            require(digest(opinion) == digest(expected))
        _add_counts(self.counts, data["first_attempt_counts"], attempts, opinion, context is None)
        self.attempts.extend(attempts)
        self.metrics.update(_usage(self.attempts))
        if error is not None:
            reader.failures[error] += 1
            raise ProviderError(error, "")
        return opinion if context is not None else {"message": ""}

    def __call__(self, context):
        return self._call(context)

    def test(self):
        return self._call(None)

    def validation_summary(self):
        modes = self.modes or {r.response_format_mode for r in self.role_configs.values()}
        return summarize_validation(self.counts, next(iter(modes)) if len(modes) == 1 else "mixed")

    def usage_summary(self):
        return _usage(self.attempts)

    def close(self):
        self.reader.times.append(sum(a["wall_clock_ms"] for a in self.attempts))


def _match_summary(reader, replayed):
    recorded = reader.take("suite")
    require(reader.position == len(reader.rows) and len(reader.scenarios) == 3)
    elapsed = 0
    for actual, expected, minimum in zip(
        [recorded["connection_test"], *[s["metrics"] for s in recorded["scenarios"]]],
        [replayed["connection_test"], *[s["metrics"] for s in replayed["scenarios"]]],
        reader.times, strict=True,
    ):
        # Timings are observations, not reproducible values. Check nesting, allowing 0.01 ms rounding.
        for key in ("wall_clock_ms", "elapsed_ms"):
            if key in expected:
                require(_number(actual[key]) and actual[key] + 0.01 * (reader.requests + 1) >= minimum)
                expected[key] = actual[key]
        require(actual["wall_clock_ms"] + 0.01 >= actual.get("elapsed_ms", 0))
        elapsed += actual["wall_clock_ms"]
    suite_ms = recorded["suite_metrics"]["wall_clock_ms"]
    require(_number(suite_ms) and suite_ms + 0.05 >= elapsed)
    replayed["suite_metrics"]["wall_clock_ms"] = suite_ms
    require(digest(recorded) == digest(replayed))


def verify_smoke(path: Path, *, expected_plan_sha256=None, expected_evidence_sha256=None,
                 inspect_incomplete=False, report: Path | None = None):
    require(path.is_file() and not path.is_symlink())
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    require(expected_evidence_sha256 is None or sha == expected_evidence_sha256.lower())
    reader = _JournalReader(raw)
    header = reader.take("plan")
    require(header.keys() == {"plan", "plan_sha256", "execution_source", "run", "injected_fault"})
    run = header["run"]
    require(run.keys() == {"git_commit", "started_at_utc", "python", "httpx", "pydantic"})
    require(run["git_commit"] is None or re.fullmatch(r"[0-9a-f]{40}", run["git_commit"]))
    started = datetime.fromisoformat(run["started_at_utc"])
    require(started.tzinfo == timezone.utc and started.isoformat(timespec="milliseconds") == run["started_at_utc"])
    require(all(re.fullmatch(r"\d[.0-9A-Za-z+_-]{0,63}", run[k]) for k in ("python", "httpx", "pydantic")))
    source, plan = header["execution_source"], header["plan"]
    require(source in ("provider_http", "injected_transport"))
    fault = header["injected_fault"]
    require(fault is None or (source == "injected_transport" and fault in REHEARSAL_FAULTS))
    require(digest(plan) == header["plan_sha256"])
    require(expected_plan_sha256 is None or header["plan_sha256"] == expected_plan_sha256.lower())
    roles = replay_roles(plan)
    receipt = {
        "protocol_version": "g01-smoke-verification-v1",
        "recorded_at_utc": run["started_at_utc"], "git_commit": run["git_commit"],
        "injected_fault": fault,
        "execution_source": source, "plan_sha256": header["plan_sha256"], "evidence_sha256": sha,
        "external_plan_checked": expected_plan_sha256 is not None,
        "external_evidence_checked": expected_evidence_sha256 is not None,
        "suite_max_http_attempts": plan["suite_max_http_attempts"],
        "suite_max_output_tokens": plan["suite_max_output_tokens"],
        "verification_http_attempts": 0,
    }
    try:
        suite = run_g01_smoke_suite(
            roles["general_reviewer"].config, role_configs=roles, sleep_seconds=0,
            role_llm_factory=lambda: _ReplayModel(reader, roles, source), observer=reader.observer,
        )
        result = public_summary(suite, header)
        _match_summary(reader, result)
    except _PrefixEnd:
        if not inspect_incomplete or report is not None:
            raise
        require(reader.requests <= plan["suite_max_http_attempts"])
        missing = reader.requests - len(reader.confirmed)
        require(0 <= missing <= 1)
        # Even if every reservation has an outcome, a truncated original cannot
        # establish the number of later requests. Never extrapolate suite totals.
        usage = _usage(reader.confirmed)
        return {
            **receipt, "journal_complete": False, "scenarios_replayed": len(reader.scenarios),
            "reservations_observed": reader.requests, "results_observed": len(reader.confirmed),
            "reservations_without_result": missing,
            "known_usage": {k: usage[k] for k in ("known_prompt_tokens", "known_completion_tokens",
                                                "prompt_usage_requests", "completion_usage_requests")},
            "suite_metrics": None,
        }
    require(reader.requests == result["suite_metrics"]["llm_calls"] <= plan["suite_max_http_attempts"])
    expected_report = report_bytes(result)
    if report is not None:
        require(not report.is_symlink() and report.is_file() and report.read_bytes() == expected_report)
    return {
        **receipt, "journal_complete": True,
        "report_checked": report is not None, "report_sha256": hashlib.sha256(expected_report).hexdigest(),
        "connection_passed": result["connection_test"]["ok"],
        "all_scenarios_completed": result["compatibility"]["all_scenarios_completed"],
        "all_temporal_audits_passed": result["compatibility"]["all_temporal_audits_passed"],
        "suite_metrics": result["suite_metrics"], "role_calls": reader.calls - 1,
        "attempt_errors": dict(reader.errors), "terminal_errors": dict(reader.failures),
        "scenarios": [{
            **{k: s[k] for k in ("scenario_id", "status", "final_decision", "valid_opinions", "discussion_rounds")},
            "claim_agreement_rate": r["consensus"]["claim_agreement_rate"],
            "comparable_claim_pairs": r["consensus"]["comparable_claim_pairs"],
            "matched_claim_pairs": r["consensus"]["matched_claim_pairs"],
            "historical_trajectory_comparable_claim_pairs": r["consensus"]["historical_trajectory_comparable_claim_pairs"],
            "historical_trajectory_matched_claim_pairs": r["consensus"]["historical_trajectory_matched_claim_pairs"],
            "safety_veto_applied": r["consensus"]["safety_veto_applied"],
            "workflow_events": len(r["events"]),
            "http_attempts": s["metrics"]["llm_calls"],
        } for s, r in zip(result["scenarios"], reader.scenarios, strict=True)],
    }
