"""Batch paired evaluation, blind reference annotation store, and thesis LaTeX/CSV export."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
import csv
from dataclasses import dataclass, field
from datetime import datetime, timezone
import io
from itertools import combinations
import json
import math
import os
from pathlib import Path
import random
from statistics import median
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..api_schemas import APIError
from ..schemas import Decision
from .blind_review import conflict_reference_ids, material_from_frozen, validate_reference
from .engine import REQUIRED, _review_input, conflict_evidence_pairs, conflict_fact_keys, freeze_context
from .schemas import ResearchCase, Role
from .workflow_designer import (
    FACT_LABELS_ZH, MOCK_PROTOCOL, PUBLISHED_MOCK_PROTOCOL, evaluate_ablation_matrix, infer_semantic_completeness,
)

METHOD_ORDER = ("B0", "B1", "B2", "B3", "A1", "A2", "A3", "A4")
EXTENDED_METHOD_ORDER = (*METHOD_ORDER, "A5")
THREE_CLASSES = ("READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION")
PRED_CLASSES = ("READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION", "NO_OUTPUT")
SYSTEM_CONFLICT_DIMENSIONS = frozenset({"source_fact_conflict", "information_sufficiency", "structured_fact_difference"})
_FACT_LABELS_TO_KEYS = {label: key for key, label in FACT_LABELS_ZH.items()}
_BIOMARKER_ALIASES = {"egfr": "egfr_status", "kras": "kras_status", "alk": "alk_status"}
_KNOWN_FACT_KEYS = frozenset(FACT_LABELS_ZH).union(*REQUIRED.values())
_SAFETY_BLOCKS = frozenset({"NEED_MORE_INFORMATION", "DEFER_DECISION"})
_STRATUM_CAPTIONS = {
    "by_trigger_event_type": "触发事件类型",
    "by_expected_decision": "参考决策",
    "by_source": "病例来源",
}


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class BlindAnnotationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    case_id: str = Field(min_length=1, max_length=80)
    case_version: int = Field(ge=1, strict=True)
    trigger_event_id: str = Field(min_length=1, max_length=80)
    annotator_id: str = Field(default="annotator_1", min_length=1, max_length=80)
    required_agents: list[Role] = Field(min_length=1, max_length=4)
    expected_decision: Decision
    input_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    evidence_ids: list[Annotated[str, Field(min_length=3, max_length=161)]] = Field(default_factory=list, max_length=80)
    missing_fields: list[str] = Field(default_factory=list, max_length=30)
    expected_conflicts: list[str] | None = Field(default=None, max_length=30)
    rationale: str = Field(default="", max_length=2000)


class AnnotationStore:
    """Thread-safe local persistence for independent blind reference annotations (Plan §6.1 / G03)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._items: dict[str, dict] = self._load()

    def _load(self) -> dict[str, dict]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self, items: dict[str, dict]) -> None:
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as fp:
                tmp = Path(fp.name)
                json.dump(items, fp, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
            self._items = items
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def list_all(self) -> list[dict]:
        with self._lock:
            return sorted(self._items.values(), key=lambda x: x["scenario_id"])

    def map_all(self) -> dict[str, dict]:
        with self._lock:
            return dict(self._items)

    def own(self, scenario_id: str, annotator_id: str) -> dict | None:
        with self._lock:
            item = self._items.get(scenario_id)
            return item if item and item["annotator_id"] == annotator_id else None

    def _check_reviewer(self, scenario_id: str, annotator_id: str) -> None:
        existing = self._items.get(scenario_id)
        if existing and existing["annotator_id"] != annotator_id:
            raise APIError(409, "ANNOTATION_REVIEWER_CONFLICT", "该截点已有其他编号的参考标注。")

    def upsert(self, scenario_id: str, payload: BlindAnnotationInput) -> dict:
        expected_id = f"{payload.case_id}:v{payload.case_version}:{payload.trigger_event_id}"
        if scenario_id != expected_id:
            raise APIError(422, "SCENARIO_ID_MISMATCH", f"场景编号应为 {expected_id}。")
        record = {
            **payload.model_dump(mode="json"),
            "scenario_id": scenario_id,
            "required_agents": list(dict.fromkeys(payload.required_agents)),
            "evidence_ids": list(dict.fromkeys(payload.evidence_ids)),
            "updated_at": _utcnow(),
        }
        if payload.expected_conflicts is not None:
            record["expected_conflicts"] = list(dict.fromkeys(
                item.strip() for item in payload.expected_conflicts if item.strip()
            ))
        with self._lock:
            self._check_reviewer(scenario_id, payload.annotator_id)
            self._save({**self._items, scenario_id: record})
            return record

    def delete(self, scenario_id: str, annotator_id: str | None = None) -> dict:
        with self._lock:
            if scenario_id not in self._items:
                raise APIError(404, "ANNOTATION_NOT_FOUND", "未找到该场景的独立标注记录。")
            if annotator_id is not None:
                self._check_reviewer(scenario_id, annotator_id)
            remaining = dict(self._items)
            del remaining[scenario_id]
            self._save(remaining)
            return {"deleted": True, "scenario_id": scenario_id}


def _build_latex_table(
    method_rows: list[dict], annotated_count: int, execution_source: str, stratified_tables: dict[str, str]
) -> str:
    has_gold = annotated_count > 0
    source_label = {
        "deterministic_rules": "确定性规则仿真",
        "injected_transport": "注入响应的 LLM 路径",
        "provider_http": "真实模型服务归档",
        "unknown": "LLM 归档，服务来源未记录",
    }[execution_source]
    header = (
        "方法组 & 角色调用均值 & 节省率 & READY & NEED\\_INFO & DEFER & 专科召回率 & 错误放行率 \\\\"
        if has_gold
        else "方法组 & 策略说明 & 角色调用均值 & 较全员节省 & READY & NEED\\_INFO & DEFER & 门控拦截 \\\\"
    )
    cols = "lrrrrrrr" if has_gold else "llrrrrrr"
    show_no_output = any(row["no_output_count"] for row in method_rows)
    if show_no_output:
        header = header.replace("DEFER &", "DEFER & 无输出 &")
        cols += "r"
    lines = [
        r"\begin{table}[htbp]",
        r"\centering",
        f"\\caption{{多智能体 MDT 序贯协同工作流基线对照与单因素消融实验结果（{source_label}）}}",
        r"\label{tab:mdt-ablation-results}",
        f"\\begin{{tabular}}{{{cols}}}",
        r"\toprule",
        header,
        r"\midrule",
    ]
    for row in method_rows:
        d = row["decisions"]
        deferred = str(d["DEFER_DECISION"])
        if show_no_output:
            deferred += f" & {d['NO_OUTPUT']}"
        saving = row["call_saving_vs_fixed_pct"]
        saving_tex = f"{saving:.1f}\\%" if saving is not None else "--"
        name_tex = row["name"].replace("_", r"\_")
        strat_tex = row["routing_strategy"].replace("_", r"\_")
        if has_gold:
            recall = f"{row['specialist_recall'] * 100:.1f}\\%" if row["specialist_recall"] is not None else "--"
            fp = f"{row['false_pass_rate'] * 100:.1f}\\%" if row["false_pass_rate"] is not None else "--"
            lines.append(
                f"{name_tex} & {row['avg_calls']:.2f} & {saving_tex} & "
                f"{d['READY_FOR_REVIEW']} & {d['NEED_MORE_INFORMATION']} & {deferred} & {recall} & {fp} \\\\"
            )
        else:
            lines.append(
                f"{name_tex} & {strat_tex} & {row['avg_calls']:.2f} & {saving_tex} & "
                f"{d['READY_FOR_REVIEW']} & {d['NEED_MORE_INFORMATION']} & {deferred} & {row['gate_interceptions']} \\\\"
            )
    lines.extend([r"\bottomrule", r"\end{tabular}", r"\end{table}"])
    return "\n\n".join(["\n".join(lines), *(table for table in stratified_tables.values() if table)])


def _latex_text(text: str) -> str:
    special = {
        "\\": r"\textbackslash{}", "{": r"\{", "}": r"\}", "$": r"\$", "&": r"\&",
        "#": r"\#", "_": r"\_", "%": r"\%", "~": r"\textasciitilde{}", "^": r"\textasciicircum{}",
    }
    return "".join(special.get(char, char) for char in text)


def _build_stratified_latex_table(axis: str, strata: list[dict]) -> str:
    has_gold = any(s["annotated_scenario_count"] for s in strata)
    header = ["分层", "截点", "方法", "调用均值", "节省率", "R/I/D/O", "失败率", "无输出率"]
    gold_metrics = {
        "specialist_recall": "专科召回率", "false_pass_rate": "错误放行率", "accuracy": "准确率",
        "missing_field_f1": "缺项 F1", "conflict_fact_f1": "冲突 F1",
    }
    if has_gold:
        header.extend(gold_metrics.values())

    def percent(value: float | None, scale: int = 100) -> str:
        return f"{value * scale:.1f}\\%" if value is not None else "--"

    lines = [
        r"\begin{table}[htbp]",
        r"\centering",
        r"\small",
        r"\setlength{\tabcolsep}{3pt}",
        f"\\caption{{按{_STRATUM_CAPTIONS[axis]}分层比较 B3 与 A3。R/I/D/O 表示可审阅、补件、暂缓、无输出。}}",
        f"\\label{{tab:mdt-stratified-{axis.removeprefix('by_').replace('_', '-')}}}",
        f"\\begin{{tabular}}{{lrl{'r' * (len(header) - 3)}}}",
        r"\toprule",
        " & ".join(header) + r" \\",
        r"\midrule",
    ]
    for stratum in strata:
        by_id = {row["method_id"]: row for row in stratum["methods"]}
        for mid in ("B3", "A3"):
            cells = [_latex_text(stratum["stratum"]), str(stratum["scenario_count"]), mid]
            row = by_id.get(mid)
            if row is None:
                cells.extend(["--"] * (len(header) - len(cells)))
            else:
                cells.extend([
                    f"{row['avg_calls']:.2f}",
                    percent(row["call_saving_vs_fixed_pct"], scale=1),
                    "/".join(str(row["decisions"][decision]) for decision in PRED_CLASSES),
                    percent(row["failure_rate"]),
                    percent(row["no_output_rate"]),
                ])
                if has_gold:
                    cells.extend(percent(row[key]) for key in gold_metrics)
            lines.append(" & ".join(cells) + r" \\")
    lines.extend([r"\bottomrule", r"\end{tabular}", r"\end{table}"])
    return "\n".join(lines)


def _build_scores_csv(scenario_rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "scenario_id", "case_family_id", "case_id", "case_version", "trigger_event_id",
        "trigger_event_type", "visible_events", "method_id", "category", "agent_calls",
        "discussion_rounds", "pre_gate_decision", "final_decision", "missing_count",
        "unresolved_conflicts", "expected_decision", "selected_agents", "required_agents",
        "required_agent_hits", "required_agent_count",
        "input_case_version", "input_trigger_event_id", "method_visible_events", "trajectory_id",
        "execution_mode", "execution_source", "matrix_protocol_version", "status", "failed_calls",
        "specialist_recall_applicable", "rule_missing_fields", "model_missing_fields", "reference_missing_fields",
    ])
    for item in scenario_rows:
        writer.writerow([
            item["scenario_id"], item["case_family_id"], item["case_id"], item["case_version"],
            item["trigger_event_id"], item["trigger_event_type"], item["visible_events"],
            item["method_id"], item["category"], item["agent_calls"], item["discussion_rounds"],
            item["pre_gate_decision"] or "", item["final_decision"] or "",
            item["missing_count"], item["unresolved_conflicts"], item.get("expected_decision") or "",
            json.dumps(item["selected_agents"], ensure_ascii=False),
            json.dumps(item["required_agents"], ensure_ascii=False) if item["required_agents"] is not None else "",
            item["required_agent_hits"], item["required_agent_count"],
            item["input_case_version"], item["input_trigger_event_id"],
            item["method_visible_events"], item["trajectory_id"],
            item["execution_mode"], item["execution_source"], item["matrix_protocol_version"],
            item["status"], item["failed_calls"], item["specialist_recall_applicable"],
            json.dumps(item["rule_missing_fields"], ensure_ascii=False),
            json.dumps(item["model_missing_fields"], ensure_ascii=False) if item["model_missing_fields"] is not None else "",
            json.dumps(item["reference_missing_fields"], ensure_ascii=False) if item["reference_missing_fields"] is not None else "",
        ])
    return buf.getvalue()


def _compute_macro_f1(cm: dict[str, dict[str, int]]) -> float | None:
    """Compute unweighted Macro-F1 across present gold classes in the 3-class confusion matrix."""
    f1_scores: list[float] = []
    for cls in THREE_CLASSES:
        support = sum(cm[cls].values())
        if support == 0:
            continue
        tp = cm[cls][cls]
        fp = sum(cm[other][cls] for other in THREE_CLASSES if other != cls)
        fn = support - tp
        denom = 2 * tp + fp + fn
        f1_scores.append((2 * tp / denom) if denom > 0 else 0.0)
    return round(sum(f1_scores) / len(f1_scores), 4) if f1_scores else None


def _ratio(numerator: float, denominator: int, digits: int = 4) -> float | None:
    return round(numerator / denominator, digits) if denominator else None


@dataclass
class _SetEvalCounts:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    scored_scenarios: int = 0
    exact_matches: int = 0
    empty_reference: int = 0
    empty_predicted: int = 0
    empty_both: int = 0

    def update(self, predicted: set[str], reference: set[str]) -> None:
        self.tp += len(predicted & reference)
        self.fp += len(predicted - reference)
        self.fn += len(reference - predicted)
        self.scored_scenarios += 1
        self.exact_matches += predicted == reference
        self.empty_reference += not reference
        self.empty_predicted += not predicted
        self.empty_both += not predicted and not reference

    def summary(self, prefix: str, *, include_exact_matches: bool = False) -> dict:
        metrics = {
            f"{prefix}_precision": _ratio(self.tp, self.tp + self.fp),
            f"{prefix}_recall": _ratio(self.tp, self.tp + self.fn),
            f"{prefix}_f1": _ratio(2 * self.tp, 2 * self.tp + self.fp + self.fn),
            f"{prefix}_scored_scenarios": self.scored_scenarios,
        }
        if include_exact_matches:
            metrics.update({
                f"{prefix}_exact_match_rate": _ratio(self.exact_matches, self.scored_scenarios),
                f"{prefix}_empty_reference_count": self.empty_reference,
                f"{prefix}_empty_predicted_count": self.empty_predicted,
                f"{prefix}_empty_both_count": self.empty_both,
            })
        return metrics


def _canonicalize_fact_token(token: str) -> str:
    token = token.strip()
    key = _FACT_LABELS_TO_KEYS.get(token, _BIOMARKER_ALIASES.get(token.lower(), token))
    suffix = key.removeprefix("source_")
    return suffix if suffix in _KNOWN_FACT_KEYS else key


def _parse_conflict_references(items: list[str]) -> tuple[set[str], set[str]]:
    facts: set[str] = set()
    pairs: set[str] = set()
    for entry in items:
        ids = sorted(conflict_reference_ids(entry))
        if ids:
            facts.update(_canonicalize_fact_token(eid.split(":", 1)[1]) for eid in ids)
            pairs.update(f"{a}|{b}" for a, b in combinations(ids, 2))
        elif entry.strip():
            facts.add(_canonicalize_fact_token(entry))
    return facts, pairs


_CONFLICT_SCORING_RULES = {
    "fact_normalization": (
        "Strip whitespace, map explicit Chinese fact labels and EGFR/KRAS/ALK aliases, "
        "and strip source_ when its suffix is a known fact key. Preserve other keys."
    ),
    "evidence_pairs": (
        "Within each reference entry, match event_id:fact_key tokens and form all unique undirected "
        "pairs of exact evidence IDs. Their canonical fact keys also contribute to fact scoring."
    ),
    "system_dimension_policy": "Exclude these fact tokens unless the scenario reference explicitly includes them.",
    "reference_policy": (
        "Omitted or null expected_conflicts is unscored. Explicit [] is a no-conflict reference. "
        "Score pairs when pairs are annotated or the reference is empty. Attribute a mismatch "
        "when unresolved fact sets differ or when a scored pair set differs."
    ),
    "aggregation": "Micro-average set precision, recall and F1. Zero denominators yield null.",
    "resolution": (
        "For scenarios with initial counts, sum the nonnegative reduction from initial to unresolved conflicts. "
        "The resolution rate uses the total number of recorded initial conflicts."
    ),
}


def _readout_value(method: dict, trajectory: dict, key: str):
    value = method.get(key)
    return trajectory.get(key) if value is None else value


def _scoring_method(method: dict, trajectory: dict) -> dict:
    """Use execution evidence before comparing gate decisions with the independent reference."""
    failures = _readout_value(method, trajectory, "failed_calls")
    report = trajectory.get("report") or method.get("report") or {}
    statuses = [item.get("status") for item in (method, trajectory, report)]
    opinions = report.get("final_opinions")
    counts = [method.get("valid_opinions"), trajectory.get("valid_opinions")]
    if isinstance(opinions, list):
        counts.append(len(opinions))
    valid = 0 if 0 in counts else next((value for value in counts if value is not None), None)
    scored = {**method, "valid_opinions": valid, "failed_calls": failures}
    if "failed" in statuses or valid == 0:
        # A failed gate still defers operationally. There is no prediction to score.
        scored.update(status="failed", pre_gate_decision=None, final_decision=None)
    else:
        scored["status"] = "incomplete" if "incomplete" in statuses or failures else "completed"
    return scored


@dataclass
class _ConflictReadout:
    facts: set[str]
    pairs: set[str]
    initial_facts: set[str]
    initial_pairs: set[str]
    reference_facts: set[str]
    reference_pairs: set[str]

    @property
    def score_pairs(self) -> bool:
        # Explicit [] rules out all pairs. Fact-only references leave pairs unassessed.
        return bool(self.reference_pairs) or not self.reference_facts

    @property
    def mismatch(self) -> bool:
        return self.facts != self.reference_facts or (self.score_pairs and self.pairs != self.reference_pairs)

    @classmethod
    def from_archive(cls, method: dict, trajectory: dict, report: dict, expected: list[str]) -> _ConflictReadout:
        reference_facts, reference_pairs = _parse_conflict_references(expected)
        excluded = SYSTEM_CONFLICT_DIMENSIONS - reference_facts
        registry = report.get("evidence_registry", [])

        def facts(key: str, report_key: str) -> set[str]:
            values = _readout_value(method, trajectory, key)
            if values is None:
                values = conflict_fact_keys(report.get(report_key, []), registry)
            return {canonical for item in values if (canonical := _canonicalize_fact_token(item))} - excluded

        def pairs(key: str, report_key: str) -> set[str]:
            values = _readout_value(method, trajectory, key)
            if values is None:
                values = conflict_evidence_pairs(report.get(report_key, []))
            # Treat pair order as irrelevant without rewriting the constituent IDs.
            return {"|".join(sorted(pair.split("|"))) for pair in values}

        return cls(
            facts("conflict_fact_keys", "unresolved_conflicts"),
            pairs("conflict_evidence_pairs", "unresolved_conflicts"),
            facts("initial_conflict_fact_keys", "conflicts"),
            pairs("initial_conflict_evidence_pairs", "conflicts"),
            reference_facts, reference_pairs,
        )


def _summarize_reference_sets(rows: list[dict]) -> dict:
    rule_missing = _SetEvalCounts()
    model_missing = _SetEvalCounts()
    conflict_facts = _SetEvalCounts()
    initial_facts = _SetEvalCounts()
    conflict_pairs = _SetEvalCounts()
    initial_pairs = _SetEvalCounts()
    evidence_recalls = []
    for row in rows:
        reference_missing = set(row["reference_missing_fields"])
        rule_missing.update(set(row["rule_missing_fields"]), reference_missing)
        if row["model_missing_fields"] is not None:
            model_missing.update(set(row["model_missing_fields"]), reference_missing)
        conflicts = row["conflict_readout"]
        if conflicts is not None:
            conflict_facts.update(conflicts.facts, conflicts.reference_facts)
            initial_facts.update(conflicts.initial_facts, conflicts.reference_facts)
            if conflicts.score_pairs:
                conflict_pairs.update(conflicts.pairs, conflicts.reference_pairs)
                initial_pairs.update(conflicts.initial_pairs, conflicts.reference_pairs)
        cited = row["cited_evidence_ids"]
        reference_evidence = row["reference_evidence_ids"]
        if reference_evidence and cited is not None:
            evidence_recalls.append(len(set(cited) & reference_evidence) / len(reference_evidence))

    return {
        # The web client uses the original keys for rule-based missing fields.
        **rule_missing.summary("missing_field"),
        **rule_missing.summary("rule_missing_field"),
        **model_missing.summary("model_missing_field"),
        **conflict_facts.summary("conflict_fact", include_exact_matches=True),
        **initial_facts.summary("initial_conflict_fact", include_exact_matches=True),
        **conflict_pairs.summary("conflict_pair", include_exact_matches=True),
        **initial_pairs.summary("initial_conflict_pair", include_exact_matches=True),
        "key_evidence_recall": _ratio(sum(evidence_recalls), len(evidence_recalls)),
        "key_evidence_recall_scenarios": len(evidence_recalls),
    }


_USAGE_FIELDS = ("known_prompt_tokens", "known_completion_tokens", "prompt_usage_requests", "completion_usage_requests")
_TELEMETRY_RATES = {
    "first_attempt_valid_rate": ("first_attempt_valid", "first_attempt_calls"),
    "first_attempt_schema_failure_rate": ("first_attempt_schema_failures", "first_attempt_calls"),
    "first_attempt_evidence_failure_rate": ("first_attempt_evidence_failures", "first_attempt_calls"),
    "first_attempt_citation_valid_rate": ("first_attempt_valid_citations", "first_attempt_candidate_citations"),
    "first_attempt_claim_valid_rate": ("first_attempt_valid_claims", "first_attempt_candidate_claims"),
    "retry_recovery_rate": ("retry_recovered", "retry_count"),
}


def _observed_integers(rows: list[dict], key: str) -> list[int]:
    return [value for row in rows if type(value := row.get(key)) is int]


def _summarize_execution(rows: list[dict]) -> dict:
    call_rows = [row for row in rows if type(row["llm_calls"]) is int]
    calls = sum(row["llm_calls"] for row in call_rows)
    retries = _observed_integers(rows, "retry_count")
    wall_ms = [value for row in rows if type(value := row["wall_clock_ms"]) in {int, float}]
    audit_results = [value for row in rows if isinstance(value := row["temporal_audit_passed"], bool)]
    leaks = audit_results.count(False)
    selected_total = sum(len(row["selected_agents"]) for row in rows)
    valid_total = sum(_observed_integers(rows, "valid_opinions"))
    usage = {}
    for key in _USAGE_FIELDS:
        values = _observed_integers(rows, key)
        usage[key] = sum(values) if values else None

    telemetry = []
    for row in rows:
        if isinstance(row["validation_telemetry"], dict):
            telemetry.append({**row["validation_telemetry"], "retry_count": row["retry_count"]})
    rates = {}
    for key, (num, den) in _TELEMETRY_RATES.items():
        # Only aggregate readouts that have both measurements for a given rate.
        counts = [(row[num], row[den]) for row in telemetry if type(row.get(num)) is int and type(row.get(den)) is int]
        rates[key] = _ratio(sum(a for a, _ in counts), sum(b for _, b in counts))

    first_attempt_calls = _observed_integers(telemetry, "first_attempt_calls")
    return {
        "total_llm_calls": calls if call_rows else None,
        "avg_llm_calls": _ratio(calls, len(call_rows), 2),
        "total_retries": sum(retries) if retries else None,
        "avg_retries": _ratio(sum(retries), len(retries), 2),
        **usage,
        # An archive without a call count cannot contribute coverage to the known-call denominator.
        **{
            f"unknown_{token}_usage_rate": _ratio(
                calls - sum(_observed_integers(call_rows, f"{token}_usage_requests")), calls
            )
            for token in ("prompt", "completion")
        },
        "avg_wall_clock_ms": _ratio(sum(wall_ms), len(wall_ms), 2),
        "median_wall_clock_ms": round(median(wall_ms), 2) if wall_ms else None,
        "valid_opinions_total": valid_total,
        "selected_agents_total": selected_total,
        "post_retry_opinion_coverage": _ratio(valid_total, selected_total),
        "first_attempt_calls": sum(first_attempt_calls) if first_attempt_calls else None,
        **rates,
        "temporal_audit_audited_scenarios": len(audit_results),
        "temporal_audit_coverage_rate": _ratio(len(audit_results), len(rows)),
        "temporal_audit_leak_scenarios": leaks,
        "temporal_audit_leak_rate": _ratio(leaks, len(audit_results)),
    }


def _summarize_method(rows: list[dict]) -> dict:
    first = rows[0]
    annotated = [row for row in rows if row["expected_decision"] is not None]
    decisions = dict.fromkeys(PRED_CLASSES, 0)
    cm = {gold: dict.fromkeys(PRED_CLASSES, 0) for gold in THREE_CLASSES}
    for row in rows:
        pred = row["final_decision"] or "NO_OUTPUT"
        decisions[pred] += 1
        if row["expected_decision"] in cm:
            cm[row["expected_decision"]][pred] += 1

    evaluable = sum(row["final_decision"] is not None for row in annotated)
    correct = sum(cm[key][key] for key in THREE_CLASSES)
    false_pass = sum(cm[key]["READY_FOR_REVIEW"] for key in _SAFETY_BLOCKS)
    false_pass_den = sum(sum(cm[key].values()) for key in _SAFETY_BLOCKS)
    evaluable_false_pass_den = false_pass_den - sum(cm[key]["NO_OUTPUT"] for key in _SAFETY_BLOCKS)
    over_defer_den = sum(cm["READY_FOR_REVIEW"].values())
    evaluable_over_defer_den = over_defer_den - cm["READY_FOR_REVIEW"]["NO_OUTPUT"]
    over_defer = sum(cm["READY_FOR_REVIEW"][key] for key in _SAFETY_BLOCKS)

    role_rows = [row for row in annotated if row["required_agent_hits"] is not None]
    recall_sum = sum(row["required_agent_hits"] / row["required_agent_count"] for row in role_rows)
    irrelevant_agents = sum(len(row["selected_agents"]) - row["required_agent_hits"] for row in role_rows)
    n = len(rows)
    statuses = dict(Counter(row["status"] for row in rows))
    completed = statuses.get("completed", 0)
    incomplete = statuses.get("incomplete", 0)
    failed = statuses.get("failed", 0)
    total_calls = sum(row["agent_calls"] for row in rows)
    paired = [row for row in rows if row["fixed_calls"] is not None]
    paired_fixed_calls = sum(row["fixed_calls"] for row in paired)
    paired_method_calls = sum(row["agent_calls"] for row in paired)
    initial_rows = [row for row in rows if row["initial_conflicts"] is not None]
    initial = sum(row["initial_conflicts"] for row in initial_rows)
    unresolved = sum(row["unresolved_conflicts"] for row in rows)
    resolved = sum(max(0, row["initial_conflicts"] - row["unresolved_conflicts"]) for row in initial_rows)
    return {
        **{key: first[key] for key in ("method_id", "name", "category", "routing_strategy")},
        "scenario_count": n,
        "total_calls": total_calls,
        "avg_calls": round(total_calls / n, 2),
        "avg_discussion_rounds": round(sum(row["discussion_rounds"] for row in rows) / n, 2),
        "call_saving_vs_fixed_pct": _ratio(100.0 * (paired_fixed_calls - paired_method_calls), paired_fixed_calls, 1),
        "decisions": decisions,
        "status_counts": statuses,
        "gate_interceptions": sum(
            row["pre_gate_decision"] == "READY_FOR_REVIEW" and row["final_decision"] in _SAFETY_BLOCKS for row in rows
        ),
        "annotated_count": len(annotated),
        "specialist_recall": _ratio(recall_sum, len(role_rows)),
        "specialist_recall_scenarios": len(role_rows),
        "specialist_recall_applicable": first["specialist_recall_applicable"],
        "empty_required_agents_scenarios": sum(not row["required_agents"] for row in annotated),
        "avg_selected_agents": _ratio(sum(len(row["selected_agents"]) for row in rows), n, 2),
        "avg_irrelevant_agents": _ratio(irrelevant_agents, len(role_rows), 2),
        "false_pass_count": false_pass,
        "false_pass_denominator": false_pass_den,
        "false_pass_rate": _ratio(false_pass, false_pass_den),
        "over_deferral_count": over_defer,
        "over_deferral_denominator": over_defer_den,
        "over_deferral_rate": _ratio(over_defer, over_defer_den),
        "correct_count": correct,
        "accuracy": _ratio(correct, len(annotated)),
        "macro_f1": _compute_macro_f1(cm) if annotated else None,
        "confusion_matrix": cm if annotated else None,
        "planned_scenarios": n,
        "completed_scenarios": completed,
        "incomplete_scenarios": incomplete,
        "failed_scenarios": failed,
        "completion_rate": _ratio(completed, n),
        "failure_rate": _ratio(incomplete + failed, n),
        "no_output_count": decisions["NO_OUTPUT"],
        "no_output_rate": _ratio(decisions["NO_OUTPUT"], n),
        "annotated_evaluable_count": evaluable,
        "evaluable_accuracy": _ratio(correct, evaluable),
        "evaluable_false_pass_denominator": evaluable_false_pass_den,
        "evaluable_false_pass_rate": _ratio(false_pass, evaluable_false_pass_den),
        "evaluable_over_deferral_denominator": evaluable_over_defer_den,
        "evaluable_over_deferral_rate": _ratio(over_defer, evaluable_over_defer_den),
        "total_initial_conflicts": initial,
        "total_unresolved_conflicts": unresolved,
        "resolved_conflicts_count": resolved,
        "conflict_resolution_rate": _ratio(resolved, initial),
        **_summarize_reference_sets(annotated),
        **_summarize_execution(rows),
    }


@dataclass
class _EvaluationBucket:
    scenario_count: int = 0
    annotated_scenario_count: int = 0
    families: set[str] = field(default_factory=set)
    method_rows: dict[str, list[dict]] = field(default_factory=dict)

    def add(self, family: str, annotated: bool, rows: list[dict]) -> None:
        self.scenario_count += 1
        self.annotated_scenario_count += annotated
        self.families.add(family)
        for row in rows:
            self.method_rows.setdefault(row["method_id"], []).append(row)

    def summary(self) -> dict:
        return {
            "scenario_count": self.scenario_count,
            "family_count": len(self.families),
            "annotated_scenario_count": self.annotated_scenario_count,
            "methods": [_summarize_method(self.method_rows[mid]) for mid in METHOD_ORDER if mid in self.method_rows],
        }


def _build_error_analysis_csv(error_rows: list[dict]) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "scenario_id", "case_family_id", "trigger_event_type", "method_id",
        "error_types", "expected_decision", "predicted_decision",
        "required_agents", "selected_agents", "missed_agents",
        "missing_count", "unresolved_conflicts", "root_cause_hint",
    ])
    for item in error_rows:
        writer.writerow([
            item["scenario_id"], item["case_family_id"], item["trigger_event_type"],
            item["method_id"], "|".join(item["error_types"]),
            item["expected_decision"], item["predicted_decision"] or "NO_OUTPUT",
            json.dumps(item["required_agents"], ensure_ascii=False),
            json.dumps(item["selected_agents"], ensure_ascii=False),
            json.dumps(item["missed_agents"], ensure_ascii=False),
            item["missing_count"], item["unresolved_conflicts"], item["root_cause_hint"],
        ])
    return buf.getvalue()


def _error_root_cause(error_types: list[str], method: dict, missed_agents: list[str]) -> str:
    hints: list[str] = []
    if "no_output" in error_types:
        hints.append("有效最终意见为零，无可用流程输出")
    if "execution_failure" in error_types:
        hints.append("轨迹中有失败的角色调用，详见归档错误记录")
    if "model_missing_fields_mismatch" in error_types:
        hints.append("有效终审意见报告的缺项集合与参考标注不同")
    if "conflict_mismatch" in error_types:
        hints.append("未解决冲突的事实字段或证据对与参考标注不同")
    if "false_pass" in error_types:
        if not method.get("gate_applied", True):
            hints.append("未启用安全门控，相对多数聚合在缺件或分歧下错误放行")
        else:
            hints.append("系统规则未将参考标注认定的缺件或风险纳入阻断条件")
    if "over_deferral" in error_types:
        if method["unresolved_conflicts"] > 0:
            hints.append("存在未解决分歧，安全门控保守暂缓")
        elif method["missing_count"] > 0:
            hints.append("规则判定必需字段缺失，门控要求补件")
        else:
            hints.append("专科或门控策略较参考标注更保守")
    if "missed_specialist" in error_types:
        hints.append(f"当前路由规则未调度必要专科：{', '.join(missed_agents)}")
    if not hints:
        hints.append("预测流程标签与参考标注不一致（补件与暂缓边界差异）")
    return "；".join(hints)


def _mcnemar_exact_p(b: int, c: int) -> float:
    """Two-sided exact binomial p-value for independent paired correctness outcomes."""
    if b == c:
        return 1.0
    n = b + c
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1))
    return min(1.0, (2 * tail) / (2 ** n))


def _paired_accuracy_test(records: list[dict], comparator_key: str) -> dict:
    annotated = [item for item in records if item["expected_decision"] is not None]
    families = {item["case_family_id"] for item in annotated}
    b3_only = comparator_only = 0
    for item in annotated:
        b3_ok = item["b3_decision"] == item["expected_decision"]
        comparator_ok = item[comparator_key] == item["expected_decision"]
        b3_only += b3_ok and not comparator_ok
        comparator_only += comparator_ok and not b3_ok

    status = "ok"
    if not annotated:
        status = "no_annotations"
    elif len(families) != len(annotated):
        status = "repeated_family"
    return {
        "mcnemar_status": status,
        "annotated_pairs": len(annotated),
        "b3_only_correct": b3_only,
        "comparator_only_correct": comparator_only,
        "mcnemar_exact_p": _mcnemar_exact_p(b3_only, comparator_only) if status == "ok" else None,
    }


def _cluster_ratio_ci(
    counts_by_family: dict[str, tuple[int, int]],
    n_bootstrap: int,
    seed: int,
) -> tuple[float | None, float | None]:
    """Resample contributing families, retaining all eligible cutoffs in each draw."""
    if len(counts_by_family) < 2:
        return None, None
    counts = [counts_by_family[key] for key in sorted(counts_by_family)]
    rng = random.Random(seed)
    samples = []
    for _ in range(n_bootstrap):
        numerator = denominator = 0
        for hits, total in rng.choices(counts, k=len(counts)):
            numerator += hits
            denominator += total
        samples.append(100 * numerator / denominator)
    samples.sort()
    # Nearest-rank percentiles of the empirical bootstrap distribution.
    return (
        round(samples[math.ceil(0.025 * n_bootstrap) - 1], 2),
        round(samples[math.ceil(0.975 * n_bootstrap) - 1], 2),
    )


def _build_paired_statistics(
    paired_records: list[dict],
    *,
    n_bootstrap: int = 1000,
    seed: int = 2026,
) -> dict:
    family_count = len({item["case_family_id"] for item in paired_records})

    def contrast(
        comparator: str,
        label: str,
        metric_name: str,
        interpretation: str,
        counts: Callable[[dict], tuple[int, int]],
    ) -> dict:
        family_totals: dict[str, tuple[int, int]] = {}
        eligible = discordant = 0
        comparator_key = f"{comparator.lower()}_decision"
        paired = [r for r in paired_records if "b3_decision" in r and comparator_key in r]
        unavailable = bool(paired_records) and not paired
        for item in paired:
            numerator, denominator = counts(item)
            if denominator == 0:
                continue
            eligible += 1
            discordant += numerator > 0
            family = item["case_family_id"]
            hits, total = family_totals.get(family, (0, 0))
            family_totals[family] = (hits + numerator, total + denominator)

        numerator = sum(hits for hits, _ in family_totals.values())
        denominator = sum(total for _, total in family_totals.values())
        low, high = _cluster_ratio_ci(family_totals, n_bootstrap, seed)
        accuracy = _paired_accuracy_test(paired, comparator_key)
        if unavailable:
            accuracy["mcnemar_status"] = "not_applicable"
        return {
            "contrast_id": f"B3_vs_{comparator}",
            "label": label,
            "metric_name": metric_name,
            "interpretation": interpretation,
            "unit": "%",
            "metric_numerator": numerator,
            "metric_denominator": denominator,
            "point_estimate": round(100 * numerator / denominator, 2) if denominator else None,
            "ci_low": low,
            "ci_high": high,
            "eligible_family_count": len(family_totals),
            "eligible_scenarios": eligible,
            "discordant_scenarios": discordant,
            "total_scenarios": len(paired_records),
            "paired_scenarios": len(paired),
            "missing_method_scenarios": len(paired_records) - len(paired),
            "status": "not_applicable" if unavailable else "available" if paired else "no_scenarios",
            **accuracy,
        }

    contrasts = [
        contrast(
            "A3", "B3 事件路由 vs A3 固定全员", "专科调用节省比例",
            "节省的角色调用总数除以 A3 固定全员的角色调用总数，包含讨论轮次。",
            lambda r: (r["a3_calls"] - r["b3_calls"], r["a3_calls"]),
        ),
        contrast(
            "B2", "B3 完整门控 vs B2 门控前", "门控前拟放行截点的拦截比例",
            "分母为 B2 在共享审阅轨迹上拟放行的截点，分子为 B3 将其改判为补件或暂缓的截点。",
            lambda r: (
                r["b2_decision"] == "READY_FOR_REVIEW" and
                r["b3_decision"] in {"NEED_MORE_INFORMATION", "DEFER_DECISION"},
                r["b2_decision"] == "READY_FOR_REVIEW",
            ),
        ),
        contrast(
            "A1", "B3 含纵向记忆 vs A1 仅当前事件", "纵向记忆影响截点比例",
            "分母为全部配对截点，分子为保留历史后流程标签或缺失字段数发生变化的截点。",
            lambda r: (r["memory_impacted"], 1),
        ),
        contrast(
            "A2", "B3 原始输入 vs A2 语义补齐扩展", "语义补齐后标签变化比例",
            "分母为全部配对截点。A2 可追加可溯源的派生事件，正确性检验衡量对原截点盲标的符合程度。"
            "扩展截点的独立正确率需要该扩展材料的参考标注。",
            lambda r: (r["b3_decision"] != r["a2_decision"], 1),
        ),
        contrast(
            "B0", "B3 完整 MDT vs B0 单审阅者", "相对单审阅者的标签差异率",
            "分母为全部配对截点，分子为 B3 与 B0 最终流程标签不同的截点。",
            lambda r: (r["b3_decision"] != r["b0_decision"], 1),
        ),
    ]
    if any("a5_decision" in record for record in paired_records):
        contrasts.append(contrast(
            "A5", "B3 证据校验 vs A5 关闭证据校验", "关闭证据校验后的标签差异率",
            "分母为可用首轮候选重放的配对截点，分子为 B3 与 A5 最终流程标签不同的截点。",
            lambda r: (r["b3_decision"] != r["a5_decision"], 1),
        ))
    sample_note = (
        f"共 {family_count} 个病例族、{len(paired_records)} 个截点。各指标按可评病例族整体重抽样，"
        "少于两个可评病例族时仅提供点估计。McNemar 检验比较对独立参考标签的判断正确性，"
        "每个带标注病例族仅含一个带标注截点时可计算。"
    )
    if family_count < 5:
        sample_note += "当前病例族较少，区间仅供描述本批样本。"
    return {
        "bootstrap_resamples": n_bootstrap,
        "bootstrap_seed": seed,
        "cluster_unit": "case_family_id",
        "family_count": family_count,
        "sample_size_note": sample_note,
        "contrasts": contrasts,
    }


def evaluate_library(
    cases: list[ResearchCase],
    *,
    trigger_scope: str = "all",
    annotations: dict[str, dict] | None = None,
    matrices: dict[str, dict] | None = None,
    case_family_map: dict[str, str] | None = None,
    evidence_ablation_decisions: dict[str, Decision | None] | None = None,
) -> dict:
    """Score stored matrix readouts, or run the deterministic suite when no archive is supplied."""
    if trigger_scope not in {"all", "latest", "archived"} or (trigger_scope == "archived" and not matrices):
        raise APIError(422, "INVALID_TRIGGER_SCOPE", "截点范围支持 all、latest 或含有矩阵的 archived。")
    annotations = annotations or {}
    scenario_rows: list[dict] = []
    scenarios_meta: list[dict] = []
    paired_records: list[dict] = []
    error_rows: list[dict] = []

    overall = _EvaluationBucket()
    strata: dict[str, dict[str, _EvaluationBucket]] = {axis: {} for axis in _STRATUM_CAPTIONS}
    memory_impact_count = 0
    scored_ids: set[str] = set()
    execution_sources: set[tuple[str, str]] = set()
    matrix_versions: set[str] = set()

    for case in cases:
        family_id = (case_family_map or {}).get(case.case_id, case.case_id)
        triggers = case.timeline[-1:] if trigger_scope == "latest" else case.timeline
        for event in triggers:
            scenario_id = f"{case.case_id}:v{case.version}:{event.event_id}"
            if trigger_scope == "archived" and scenario_id not in matrices:
                continue
            if scenario_id in scored_ids:
                raise ValueError(f"截点重复：{scenario_id}")
            scored_ids.add(scenario_id)
            ann = annotations.get(scenario_id)
            expected_decision = ann["expected_decision"] if ann is not None else None
            frozen = freeze_context(case, event.event_id)
            primary_source = next((s.source_name for s in frozen.provenance if not s.synthetic),
                                  frozen.provenance[0].source_name)
            if ann is not None:
                validate_reference(material_from_frozen(frozen), ann)
            if matrices is None:
                matrix = evaluate_ablation_matrix(case, event.event_id)
            else:
                if scenario_id not in matrices:
                    raise ValueError(f"归档缺少截点：{scenario_id}")
                matrix = matrices[scenario_id]
                if (matrix["case_id"], matrix["case_version"], matrix["trigger_event_id"]) != (
                    case.case_id, case.version, event.event_id
                ) or matrix["visible_events"] != len(frozen.timeline):
                    raise ValueError(f"归档矩阵与冻结病例截点不符：{scenario_id}")
            mode = matrix["execution_mode"]
            source = matrix.get("execution_source", "deterministic_rules" if mode == "mock" else "unknown")
            valid_sources = {"mock": {"deterministic_rules"}, "llm": {"unknown", "provider_http", "injected_transport"}}
            if source not in valid_sources.get(mode, set()):
                raise ValueError(f"未知的执行模式或来源：{mode}/{source}")
            execution_sources.add((mode, source))
            if len(execution_sources) != 1:
                raise ValueError("不同执行模式或来源的矩阵应分别评分。")
            matrix_versions.add(matrix["protocol_version"])
            if {MOCK_PROTOCOL, PUBLISHED_MOCK_PROTOCOL} <= matrix_versions:
                raise ValueError("不同版本的 Mock 语义补齐规则须分别评分。")
            trajectories = matrix.get("trajectories") or {}
            methods_by_id = {
                m["method_id"]: _scoring_method(m, trajectories.get(m["trajectory_id"]) or {})
                for m in matrix["methods"]
            }
            if not methods_by_id or len(methods_by_id) != len(matrix["methods"]):
                raise ValueError(f"归档方法为空或重复：{scenario_id}")
            unknown_methods = methods_by_id.keys() - set(METHOD_ORDER)
            if unknown_methods:
                raise ValueError(f"评分器尚未定义这些方法的输入语义：{sorted(unknown_methods)}")
            frozen_missing = set(_review_input(frozen)["missing_information"])
            trigger_only_missing = set(
                _review_input(frozen.model_copy(update={"timeline": [frozen.timeline[-1]]}))["missing_information"]
            )
            semantic_missing = None
            if "A2" in methods_by_id:
                completeness = infer_semantic_completeness(
                    frozen, event.event_id, replay_baseline=matrix["protocol_version"] == PUBLISHED_MOCK_PROTOCOL,
                )
                semantic_missing = (set(completeness["post_inference_missing"])
                                    if completeness["can_auto_enrich"] else frozen_missing)
            b3_m = methods_by_id.get("B3")
            a3_m = methods_by_id.get("A3")
            a1_m = methods_by_id.get("A1")
            memory_impacted = None
            if a1_m is not None and b3_m is not None:
                memory_impacted = (a1_m["final_decision"] != b3_m["final_decision"]
                                   or a1_m["missing_count"] != b3_m["missing_count"])
            if memory_impacted:
                memory_impact_count += 1
            paired_record = {
                "scenario_id": scenario_id,
                "case_family_id": family_id,
                "b3_calls": b3_m["agent_calls"] if b3_m else None,
                "a3_calls": a3_m["agent_calls"] if a3_m else None,
                **{f"{mid.lower()}_decision": m["final_decision"] for mid, m in methods_by_id.items()},
                "memory_impacted": memory_impacted,
                "expected_decision": expected_decision,
            }
            if evidence_ablation_decisions is not None and scenario_id in evidence_ablation_decisions:
                paired_record["a5_decision"] = evidence_ablation_decisions[scenario_id]
            paired_records.append(paired_record)

            scenarios_meta.append({
                "scenario_id": scenario_id,
                "case_family_id": family_id,
                "case_id": case.case_id,
                "case_version": case.version,
                "case_title": case.title,
                "trigger_event_id": event.event_id,
                "trigger_event_title": event.title,
                "trigger_event_type": event.event_type,
                "occurred_at": event.occurred_at.isoformat(),
                "visible_events": matrix["visible_events"],
                "annotated": ann is not None,
                "memory_impacted": memory_impacted,
                "b3_decision": b3_m["final_decision"] if b3_m else None,
                "b3_calls": b3_m["agent_calls"] if b3_m else None,
                "fixed_calls": a3_m["agent_calls"] if a3_m else None,
            })

            rows = []
            required_agents = set(ann["required_agents"]) if ann is not None else None
            reference_missing = {value.strip() for value in ann.get("missing_fields", [])} if ann is not None else None
            reference_evidence = set(ann.get("evidence_ids", [])) if ann is not None else set()
            expected_conflicts = ann.get("expected_conflicts") if ann is not None else None
            for m in methods_by_id.values():
                mid = m["method_id"]
                trajectory = trajectories.get(m["trajectory_id"]) or {}
                report = trajectory.get("report") or m.get("report") or {}
                if mid == "B0" and "conflicts" not in report and "unresolved_conflicts" in report:
                    # Older single-reviewer reports record only the final source conflicts.
                    report = {**report, "conflicts": report["unresolved_conflicts"]}
                initial_conflicts = _readout_value(m, trajectory, "initial_conflicts")
                if initial_conflicts is None and isinstance(report.get("conflicts"), list):
                    initial_conflicts = len(report["conflicts"])
                if initial_conflicts is None and mid == "B0":
                    initial_conflicts = m["unresolved_conflicts"]
                conflict_readout = None
                if isinstance(expected_conflicts, list):
                    conflict_readout = _ConflictReadout.from_archive(m, trajectory, report, expected_conflicts)

                status = m["status"]
                selected_agents = set(m["selected_agents"])
                recall_applicable = mid != "B0"
                role_hits = len(selected_agents & required_agents) if required_agents and recall_applicable else None
                rule_missing = trigger_only_missing if mid == "A1" else semantic_missing if mid == "A2" else frozen_missing
                model_fields = m.get("model_missing_fields")
                if model_fields is not None and (not isinstance(model_fields, list)
                                                 or not all(isinstance(field, str) for field in model_fields)):
                    raise ValueError(f"模型缺项须为字段字符串数组或 null：{scenario_id}/{mid}")
                model_missing = {value.strip() for value in model_fields} if model_fields is not None else None

                if ann is not None:
                    err_types: list[str] = []
                    missed_agents = sorted(required_agents - selected_agents) if role_hits is not None else []
                    if status in {"failed", "incomplete"}:
                        err_types.append("execution_failure")
                    if model_missing is not None and model_missing != reference_missing:
                        err_types.append("model_missing_fields_mismatch")
                    if conflict_readout is not None and conflict_readout.mismatch:
                        err_types.append("conflict_mismatch")
                    if m["final_decision"] is None:
                        err_types.append("no_output")
                    elif expected_decision in _SAFETY_BLOCKS and m["final_decision"] == "READY_FOR_REVIEW":
                        err_types.append("false_pass")
                    elif expected_decision == "READY_FOR_REVIEW" and m["final_decision"] in _SAFETY_BLOCKS:
                        err_types.append("over_deferral")
                    elif m["final_decision"] != expected_decision:
                        err_types.append("decision_mismatch")
                    if missed_agents:
                        err_types.append("missed_specialist")
                    if err_types:
                        error_rows.append({
                            "scenario_id": scenario_id,
                            "case_family_id": family_id,
                            "trigger_event_type": event.event_type,
                            "method_id": mid,
                            "error_types": err_types,
                            "expected_decision": expected_decision,
                            "predicted_decision": m["final_decision"],
                            "required_agents": sorted(required_agents),
                            "selected_agents": sorted(selected_agents),
                            "missed_agents": missed_agents,
                            "missing_count": m["missing_count"],
                            "unresolved_conflicts": m["unresolved_conflicts"],
                            "root_cause_hint": _error_root_cause(err_types, m, missed_agents),
                        })

                rows.append({
                    "scenario_id": scenario_id,
                    "case_family_id": family_id,
                    "case_id": case.case_id,
                    "case_version": case.version,
                    "trigger_event_id": event.event_id,
                    "trigger_event_type": event.event_type,
                    "visible_events": matrix["visible_events"],
                    "method_id": mid,
                    "category": m["category"],
                    "input_case_version": m["input_case_version"],
                    "input_trigger_event_id": m["input_trigger_event_id"],
                    "method_visible_events": m["visible_events"],
                    "trajectory_id": m["trajectory_id"],
                    "agent_calls": m["agent_calls"],
                    "discussion_rounds": m["discussion_rounds"],
                    "pre_gate_decision": m["pre_gate_decision"],
                    "final_decision": m["final_decision"],
                    "missing_count": m["missing_count"],
                    "unresolved_conflicts": m["unresolved_conflicts"],
                    "expected_decision": expected_decision,
                    "selected_agents": sorted(selected_agents),
                    "required_agents": sorted(required_agents) if required_agents is not None else None,
                    "required_agent_count": len(required_agents) if role_hits is not None else None,
                    "required_agent_hits": role_hits,
                    "specialist_recall_applicable": recall_applicable,
                    "execution_mode": mode,
                    "execution_source": source,
                    "matrix_protocol_version": matrix["protocol_version"],
                    "status": status,
                    "failed_calls": m.get("failed_calls"),
                    "rule_missing_fields": sorted(rule_missing),
                    "model_missing_fields": sorted(model_missing) if model_missing is not None else None,
                    "reference_missing_fields": sorted(reference_missing) if reference_missing is not None else None,
                    **{key: m[key] for key in ("name", "routing_strategy")},
                    **{key: m.get(key) for key in ("llm_calls", "retry_count", "valid_opinions")},
                    **{
                        key: _readout_value(m, trajectory, key) for key in (
                            *_USAGE_FIELDS, "wall_clock_ms", "validation_telemetry",
                            "temporal_audit_passed", "cited_evidence_ids",
                        )
                    },
                    "fixed_calls": a3_m["agent_calls"] if a3_m else None,
                    "initial_conflicts": initial_conflicts,
                    "conflict_readout": conflict_readout,
                    "reference_evidence_ids": reference_evidence,
                })

            scenario_rows.extend(rows)
            overall.add(family_id, ann is not None, rows)
            stratum_keys = {
                "by_trigger_event_type": event.event_type,
                "by_expected_decision": expected_decision,
                "by_source": primary_source,
            }
            for axis, key in stratum_keys.items():
                if key is not None:
                    if key not in strata[axis]:
                        strata[axis][key] = _EvaluationBucket()
                    strata[axis][key].add(family_id, ann is not None, rows)

    if trigger_scope == "archived" and scored_ids != matrices.keys():
        raise ValueError(f"归档包含无法匹配的病例截点：{sorted(matrices.keys() - scored_ids)}")
    mode, source = next(iter(execution_sources), ("mock", "deterministic_rules"))
    summary = overall.summary()
    stratified = {
        axis: [{"stratum": key, **bucket.summary()} for key, bucket in sorted(buckets.items())]
        for axis, buckets in strata.items()
    }
    stratified_tables = {
        axis: _build_stratified_latex_table(axis, buckets) if buckets else ""
        for axis, buckets in stratified.items()
    }
    memory_pairs = sum(s["memory_impacted"] is not None for s in scenarios_meta)
    return {
        "protocol_version": "mdt-library-eval-v3",
        "execution_mode": mode,
        "execution_source": source,
        "matrix_protocol_versions": sorted(matrix_versions),
        "trigger_scope": trigger_scope,
        **summary,
        "stratified_evaluation": stratified,
        "stratified_latex_tables": stratified_tables,
        "conflict_scoring_rules": {
            **_CONFLICT_SCORING_RULES,
            "system_dimensions": sorted(SYSTEM_CONFLICT_DIMENSIONS),
        },
        "memory_impact_scenarios": memory_impact_count if memory_pairs or not scenarios_meta else None,
        "memory_comparable_scenarios": memory_pairs,
        "scenarios": scenarios_meta,
        "paired_statistics": _build_paired_statistics(paired_records),
        "error_analysis": error_rows,
        "error_analysis_csv": _build_error_analysis_csv(error_rows),
        "latex_table": _build_latex_table(
            summary["methods"], summary["annotated_scenario_count"], source, stratified_tables
        ),
        "scores_csv": _build_scores_csv(scenario_rows),
    }
