"""Multi-rater independent blind review, inter-rater agreement (Cohen's kappa / Jaccard),
and consensus adjudication store (Plan §4 G03, §5 S3, §6.1, §6.4)."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from itertools import chain, combinations
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from ..api_schemas import APIError
from ..schemas import Decision
from .blind_review import conflict_reference_ids
from .evaluation import _parse_conflict_references
from .experiments import _unique_json_keys
from .schemas import ROLES, Role

DECISIONS: tuple[Decision, ...] = (
    "READY_FOR_REVIEW",
    "NEED_MORE_INFORMATION",
    "DEFER_DECISION",
)
DEFAULT_PROTOCOL_VERSION = "annotation-protocol-v1"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class MultiRaterSubmissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    case_id: str = Field(min_length=1, max_length=80)
    case_version: int = Field(ge=1, strict=True)
    trigger_event_id: str = Field(min_length=1, max_length=80)
    annotator_id: str = Field(min_length=1, max_length=80)
    protocol_version: str = Field(default=DEFAULT_PROTOCOL_VERSION, min_length=1, max_length=80)
    required_agents: list[Role] = Field(min_length=1, max_length=4)
    expected_decision: Decision
    input_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    evidence_ids: list[Annotated[str, Field(min_length=3, max_length=161)]] = Field(default_factory=list, max_length=80)
    missing_fields: list[str] = Field(default_factory=list, max_length=30)
    expected_conflicts: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list, max_length=30)
    rationale: str = Field(default="", max_length=2000)


class AdjudicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    case_id: str = Field(min_length=1, max_length=80)
    case_version: int = Field(ge=1, strict=True)
    trigger_event_id: str = Field(min_length=1, max_length=80)
    adjudicator_id: str = Field(min_length=1, max_length=80)
    # Workbench clients can bind a draft to the original submissions they read.
    # CSV adjudication checks its own binding columns separately.
    submissions_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$", exclude=True)
    protocol_version: str = Field(default=DEFAULT_PROTOCOL_VERSION, min_length=1, max_length=80)
    required_agents: list[Role] = Field(min_length=1, max_length=4)
    expected_decision: Decision
    input_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    evidence_ids: list[Annotated[str, Field(min_length=3, max_length=161)]] = Field(default_factory=list, max_length=80)
    missing_fields: list[str] = Field(default_factory=list, max_length=30)
    expected_conflicts: list[Annotated[str, Field(min_length=1)]] = Field(default_factory=list, max_length=30)
    adjudication_rationale: str = Field(default="", max_length=2000)


def _dedup_clean(values: list[str]) -> list[str]:
    return list(dict.fromkeys(v.strip() for v in values if v and v.strip()))


def _jaccard(left: set[str], right: set[str]) -> float:
    union = left | right
    return len(left & right) / len(union) if union else 1.0


def _agreement_from_matrix(matrix: dict, *, fixed_raters: bool) -> dict:
    n = sum(sum(row.values()) for row in matrix.values())
    matched = sum(matrix[label][label] for label in matrix)
    # Cohen's chance model uses the two annotators' separate marginals.
    expected = sum(
        sum(matrix[label].values()) * sum(row[label] for row in matrix.values())
        for label in matrix
    )
    return {
        "pair_count": n,
        "raw_agreement": round(matched / n, 4) if n else None,
        "expected_agreement": round(expected / (n * n), 4) if fixed_raters and n else None,
        "cohens_kappa": (
            round((matched * n - expected) / (n * n - expected), 4)
            if fixed_raters and n * n != expected else None
        ),
    }


def _paired_agreement(comparisons: Iterable[tuple[dict, dict]], *, fixed_raters: bool) -> dict:
    decisions = {a: {b: 0 for b in DECISIONS} for a in DECISIONS}
    roles = {role: {a: {b: 0 for b in (False, True)} for a in (False, True)} for role in ROLES}
    for left, right in comparisons:
        decisions[left["expected_decision"]][right["expected_decision"]] += 1
        for role, matrix in roles.items():
            matrix[role in left["required_agents"]][role in right["required_agents"]] += 1
    return {
        "decision_agreement": {**_agreement_from_matrix(decisions, fixed_raters=fixed_raters),
                               "confusion_matrix": decisions},
        "per_role": {role: _agreement_from_matrix(matrix, fixed_raters=fixed_raters)
                     for role, matrix in roles.items()},
    }


def _conflict_signature(entries: list[str]) -> tuple[frozenset[str], ...]:
    facts, pairs = _parse_conflict_references(entries)
    # Pair scoring alone drops the event identity of a standalone citation.
    references = frozenset(eid for entry in entries for eid in conflict_reference_ids(entry))
    return frozenset(facts), frozenset(pairs), references


def detect_disagreement_types(
    submissions: list[dict], *, include_reference_disagreements: bool = False,
) -> list[str]:
    """Identify disagreement dimensions across ≥ 2 independent submissions."""
    if len(submissions) < 2:
        return []
    kinds: list[str] = []
    if len({item["expected_decision"] for item in submissions}) > 1:
        kinds.append("decision")
    if len({frozenset(item["required_agents"]) for item in submissions}) > 1:
        kinds.append("required_agents")
    if len({frozenset(item.get("missing_fields", [])) for item in submissions}) > 1:
        kinds.append("missing_fields")
    if include_reference_disagreements:
        if len({frozenset(item.get("evidence_ids", [])) for item in submissions}) > 1:
            kinds.append("evidence_ids")
        if len({_conflict_signature(item["expected_conflicts"]) if item.get("expected_conflicts") is not None
                else None for item in submissions}) > 1:
            kinds.append("expected_conflicts")
    return kinds


def compute_agreement_report(
    submissions_by_scenario: dict[str, dict[str, dict]],
    adjudications: dict[str, dict],
    *,
    include_reference_disagreements: bool = False,
) -> dict:
    """Compute inter-rater agreement (Cohen's kappa, Jaccard overlap) and disagreement queue."""
    by_pair: dict[tuple[str, str], list[tuple[dict, dict]]] = defaultdict(list)
    specialist_jaccards: list[float] = []
    specialist_exact_hits = 0
    evidence_jaccards: list[float] = []
    missing_jaccards: list[float] = []
    annotator_counts: dict[str, int] = {}
    disputed: list[dict] = []
    multi_rated_count = 0

    for scenario_id in sorted(submissions_by_scenario):
        by_rater = submissions_by_scenario[scenario_id]
        if not by_rater:
            continue
        items = [by_rater[rater] for rater in sorted(by_rater)]
        for item in items:
            aid = item["annotator_id"]
            annotator_counts[aid] = annotator_counts.get(aid, 0) + 1
        if len(items) < 2:
            continue
        multi_rated_count += 1
        kinds = detect_disagreement_types(items, include_reference_disagreements=include_reference_disagreements)
        if kinds:
            disputed.append({
                "scenario_id": scenario_id,
                "case_id": items[0]["case_id"],
                "case_version": items[0]["case_version"],
                "trigger_event_id": items[0]["trigger_event_id"],
                "annotators": [item["annotator_id"] for item in items],
                "disagreement_types": kinds,
                "adjudicated": scenario_id in adjudications,
                "submissions": items,
                "adjudication": adjudications.get(scenario_id),
            })

        for left, right in combinations(items, 2):
            by_pair[(left["annotator_id"], right["annotator_id"])].append((left, right))
            l_roles, r_roles = set(left["required_agents"]), set(right["required_agents"])
            specialist_jaccards.append(_jaccard(l_roles, r_roles))
            specialist_exact_hits += int(l_roles == r_roles)

            l_ev, r_ev = set(left.get("evidence_ids", [])), set(right.get("evidence_ids", []))
            if l_ev or r_ev:
                evidence_jaccards.append(_jaccard(l_ev, r_ev))

            l_miss, r_miss = set(left.get("missing_fields", [])), set(right.get("missing_fields", []))
            if l_miss or r_miss:
                missing_jaccards.append(_jaccard(l_miss, r_miss))

    pair_reports = [
        {"annotators": list(raters), **_paired_agreement(by_pair[raters], fixed_raters=True)}
        for raters in sorted(by_pair)
    ]
    pooled = (pair_reports[0] if len(pair_reports) == 1
              else _paired_agreement(chain.from_iterable(by_pair.values()), fixed_raters=False))
    decision_stats = pooled["decision_agreement"]
    total_pairs = decision_stats["pair_count"]
    unadjudicated = sum(1 for item in disputed if not item["adjudicated"])
    note = (
        f"共 {len(submissions_by_scenario)} 个截点含独立初标，其中 {multi_rated_count} 个截点有 ≥2 位标注人完成盲标，"
        f"检出 {len(disputed)} 个争议截点（已仲裁 {len(disputed) - unadjudicated} 个，待仲裁 {unadjudicated} 个）。"
    )
    if len(pair_reports) > 1:
        note += f"共有 {len(pair_reports)} 种标注人配对，整体原始一致率按配对次数计算，Cohen's κ 按固定标注人组合分别报告。"
    elif multi_rated_count > 0 and decision_stats["cohens_kappa"] is None:
        note += "三分类标签全部落入同一类别（p_e = 1.0），Cohen's κ 不可定义，请参考原始一致率。"
    elif multi_rated_count == 0:
        note += "需要至少 2 位独立标注人对同一截点完成盲标后，方可计算 Cohen's κ 与专科集合重合度。"

    return {
        "protocol_version": DEFAULT_PROTOCOL_VERSION,
        "scenarios_with_submissions": len(submissions_by_scenario),
        "multi_rated_scenarios": multi_rated_count,
        "disputed_count": len(disputed),
        "adjudicated_count": len(adjudications),
        "unadjudicated_disputes": unadjudicated,
        "annotator_counts": dict(sorted(annotator_counts.items())),
        "decision_agreement": decision_stats,
        "rater_pair_agreement": pair_reports,
        "specialist_agreement": {
            "pair_count": total_pairs,
            "mean_jaccard": round(sum(specialist_jaccards) / total_pairs, 4) if total_pairs else None,
            "exact_set_agreement": round(specialist_exact_hits / total_pairs, 4) if total_pairs else None,
            "per_role": pooled["per_role"],
        },
        "evidence_mean_jaccard": (
            round(sum(evidence_jaccards) / len(evidence_jaccards), 4) if evidence_jaccards else None
        ),
        "missing_fields_mean_jaccard": (
            round(sum(missing_jaccards) / len(missing_jaccards), 4) if missing_jaccards else None
        ),
        "disputed_scenarios": disputed,
        "summary_note": note,
    }


def _panel_content(record: dict) -> dict:
    """Match the normalized offline submission, excluding persistence timestamps."""
    return {key: sorted(value) if isinstance(value, list) else value
            for key, value in record.items() if key not in {"created_at", "updated_at"}}


def _panel_digest(items: list[dict]) -> str:
    payload = [_panel_content(row) for row in sorted(items, key=lambda row: row["annotator_id"])]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _panel_values(payload: MultiRaterSubmissionInput | AdjudicationInput, sid: str) -> dict:
    record = {
        **payload.model_dump(mode="json"), "scenario_id": sid,
        "required_agents": list(dict.fromkeys(payload.required_agents)),
        "evidence_ids": _dedup_clean(payload.evidence_ids),
        "missing_fields": _dedup_clean(payload.missing_fields),
    }
    # An omitted conflict assessment is unscored. Only an explicit [] means no conflicts.
    if "expected_conflicts" in payload.model_fields_set:
        record["expected_conflicts"] = _dedup_clean(payload.expected_conflicts)
    else:
        record.pop("expected_conflicts")
    return record


def _panel_record(payload: MultiRaterSubmissionInput | AdjudicationInput, sid: str, existing: dict | None) -> dict:
    now = _utcnow()
    return {**_panel_values(payload, sid), "created_at": existing["created_at"] if existing else now, "updated_at": now}


def _panel_disputes(items: list[dict]) -> list[str]:
    return detect_disagreement_types(items, include_reference_disagreements=True)


def _same_material(items: list[dict]) -> bool:
    return bool(items and items[0].get("input_sha256") and items[0].get("protocol_version")) and all(
        row.get("input_sha256") == items[0]["input_sha256"]
        and row.get("protocol_version") == items[0]["protocol_version"] for row in items
    )


def _saved_body(sid: str, row: dict, *, verdict: bool):
    """Validate the same identities and normalized values on restart as on the original write."""
    if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in ("created_at", "updated_at")):
        raise ValueError
    metadata = {"created_at", "updated_at", "scenario_id"}
    if verdict:
        metadata.update(("resolved_from_annotators", "source_disagreement_types"))
    schema = AdjudicationInput if verdict else MultiRaterSubmissionInput
    body = schema.model_validate({k: v for k, v in row.items() if k not in metadata})
    if (sid != f"{body.case_id}:v{body.case_version}:{body.trigger_event_id}"
            or any(row.get(k) != v for k, v in _panel_values(body, sid).items())):
        raise ValueError
    return body


def _valid_resolution(sid: str, raters: dict[str, dict], resolution: dict) -> bool:
    items = [raters[r] for r in sorted(raters)]
    disputes = _panel_disputes(items)
    try:
        body = _saved_body(sid, resolution, verdict=True)
    except ValueError:
        return False
    return bool(disputes and _same_material([*items, resolution])
                and body.submissions_sha256 == _panel_digest(items)
                and resolution.get("resolved_from_annotators") == sorted(raters)
                and resolution.get("source_disagreement_types") == disputes
                and body.adjudicator_id not in raters and body.adjudication_rationale
                and ("expected_conflicts" in resolution or not any("expected_conflicts" in row for row in items)))


class MultiRaterStore:
    """Thread-safe local persistence for multi-rater blind reviews and consensus adjudications."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._state: dict = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"format_version": 2, "submissions": {}, "adjudications": {}, "history": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"), object_pairs_hook=_unique_json_keys)
            if (not isinstance(data, dict) or type(data.get("format_version", 1)) is not int
                    or data.get("format_version", 1) not in (1, 2)
                    or not isinstance(data.get("submissions"), dict)
                    or not isinstance(data.get("adjudications"), dict)
                    or not isinstance(data.setdefault("history", []), list)):
                raise ValueError
            if data.get("format_version", 1) == 1:
                # The legacy form always stored an empty list even when it never asked.
                for group in data["submissions"].values():
                    for row in group.values():
                        if row.get("expected_conflicts") == []:
                            row.pop("expected_conflicts")
                data["format_version"] = 2
            for sid, group in data["submissions"].items():
                for rater, row in group.items():
                    if _saved_body(sid, row, verdict=False).annotator_id != rater:
                        raise ValueError
                if group and not _same_material(list(group.values())):
                    raise ValueError
            for sid, resolution in list(data["adjudications"].items()):
                raters = data["submissions"].setdefault(sid, {})
                if not _valid_resolution(sid, raters, resolution):
                    self._retire(data, sid, "unverified_binding")
            return data
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            # Never silently replace unreadable human records with an empty panel.
            raise ValueError("无法读取多人盲标原件，请核对文件格式或备份。") from None

    @staticmethod
    def _retire(state: dict, sid: str, reason: str) -> None:
        resolution = state["adjudications"].pop(sid, None)
        if resolution is not None:
            state["history"].append({"reason": reason, "adjudication": resolution, "at": _utcnow()})

    def _copy_for_update(self, sid: str) -> dict:
        state = {**self._state, "submissions": self._state["submissions"].copy(),
                 "adjudications": self._state["adjudications"].copy(), "history": list(self._state["history"])}
        state["submissions"][sid] = state["submissions"].get(sid, {}).copy()
        return state

    def _save(self, state: dict) -> None:
        tmp = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as fp:
                tmp = Path(fp.name)
                json.dump(state, fp, ensure_ascii=False, indent=2, sort_keys=True)
            os.replace(tmp, self.path)
            self._state = state
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    def own_submission(self, scenario_id: str, annotator_id: str) -> dict | None:
        """Strictly return only the caller's own blind submission for this scenario."""
        with self._lock:
            return deepcopy(self._state["submissions"].get(scenario_id, {}).get(annotator_id))

    def submission_counts(self) -> dict[str, int]:
        with self._lock:
            return {sid: len(raters) for sid, raters in self._state["submissions"].items() if raters}

    def scenario_rater_status(self, scenario_id: str, annotator_id: str | None = None) -> dict:
        with self._lock:
            raters = self._state["submissions"].get(scenario_id, {})
            items = [raters[r] for r in sorted(raters)]
            same = len(items) >= 2 and _same_material(items)
            disputes = _panel_disputes(items) if same else []
            adjudicated = scenario_id in self._state["adjudications"]
            return {
                "submission_count": len(raters),
                "own_submitted": bool(annotator_id and annotator_id in raters),
                "adjudicated": adjudicated,
                "disputed": bool(disputes),
                "resolved": adjudicated or (same and not disputes),
            }

    def upsert_submission(self, scenario_id: str, payload: MultiRaterSubmissionInput) -> dict:
        expected_id = f"{payload.case_id}:v{payload.case_version}:{payload.trigger_event_id}"
        if scenario_id != expected_id:
            raise APIError(422, "SCENARIO_ID_MISMATCH", f"场景编号应为 {expected_id}。")
        with self._lock:
            state = self._copy_for_update(scenario_id)
            raters = state["submissions"][scenario_id]
            existing = raters.get(payload.annotator_id)
            record = _panel_record(payload, scenario_id, existing)
            if existing and "expected_conflicts" in existing and "expected_conflicts" not in record:
                raise APIError(422, "CONFLICT_REVIEW_REQUIRED", "原初标已评估冲突，修改时请明确提交冲突项。确认无冲突时提交空列表。")
            raters[payload.annotator_id] = record
            if not _same_material(list(raters.values())):
                raise APIError(409, "REVIEW_BINDING_MISMATCH", "同一截点的初标须使用相同的材料指纹和协议版本。")
            if existing and _panel_content(existing) == _panel_content(record):
                return deepcopy(existing)
            if existing:
                state["history"].append({"reason": "submission_revised", "submission": existing, "at": _utcnow()})
            self._retire(state, scenario_id, "submissions_changed")
            self._save(state)
            return deepcopy(record)

    def delete_submission(self, scenario_id: str, annotator_id: str) -> dict:
        with self._lock:
            by_rater = self._state["submissions"].get(scenario_id, {})
            if annotator_id not in by_rater:
                raise APIError(404, "SUBMISSION_NOT_FOUND", "未找到该标注人在此截点的初标记录。")
            state = self._copy_for_update(scenario_id)
            # An empty panel still owns the cutoff. Withdrawing the last submission
            # must not silently restore an old single-rater reference.
            del state["submissions"][scenario_id][annotator_id]
            self._retire(state, scenario_id, "submission_withdrawn")
            self._save(state)
            return {"deleted": True, "scenario_id": scenario_id, "annotator_id": annotator_id}

    def list_submissions(self) -> list[dict]:
        with self._lock:
            rows = []
            for sid in sorted(self._state["submissions"]):
                for rater in sorted(self._state["submissions"][sid]):
                    rows.append(self._state["submissions"][sid][rater])
            return deepcopy(rows)

    def submissions_for_scenario(self, scenario_id: str) -> list[dict]:
        with self._lock:
            by_rater = self._state["submissions"].get(scenario_id, {})
            return deepcopy([by_rater[r] for r in sorted(by_rater)])

    def upsert_adjudication(self, scenario_id: str, payload: AdjudicationInput) -> dict:
        expected_id = f"{payload.case_id}:v{payload.case_version}:{payload.trigger_event_id}"
        if scenario_id != expected_id:
            raise APIError(422, "SCENARIO_ID_MISMATCH", f"场景编号应为 {expected_id}。")
        with self._lock:
            initial_items = self.submissions_for_scenario(scenario_id)
            disagreements = _panel_disputes(initial_items)
            if not disagreements:
                raise APIError(409, "REVIEW_NOT_DISPUTED", "仅可仲裁至少两人完成初标且存在分歧的截点。")
            raters = [item["annotator_id"] for item in initial_items]
            if payload.adjudicator_id in raters:
                raise APIError(422, "REVIEW_ROLE_CONFLICT", "仲裁人不得兼任本截点的初标人。")
            if not payload.adjudication_rationale:
                raise APIError(422, "ADJUDICATION_REASON_REQUIRED", "请填写裁决理由。")
            if "expected_conflicts" in disagreements and "expected_conflicts" not in payload.model_fields_set:
                raise APIError(422, "CONFLICT_REVIEW_REQUIRED", "请明确裁决冲突项。确认无冲突时提交空列表。")
            digest = _panel_digest(initial_items)
            if payload.submissions_sha256 is not None and payload.submissions_sha256 != digest:
                raise APIError(409, "REVIEW_SUBMISSIONS_CHANGED", "初标原件已变更，请重新核对争议和证据。")
            existing = self._state["adjudications"].get(scenario_id)
            record = {
                **_panel_record(payload, scenario_id, existing),
                "resolved_from_annotators": raters, "source_disagreement_types": disagreements,
                "submissions_sha256": digest,
            }
            # Older forms omit this field when settling e.g. a decision dispute.
            # Retain a shared assessment (including []), but never infer one from silence.
            if "expected_conflicts" not in record and "expected_conflicts" in initial_items[0]:
                record["expected_conflicts"] = list(initial_items[0]["expected_conflicts"])
            if (existing and "expected_conflicts" in existing and "expected_conflicts" not in payload.model_fields_set
                    and existing["expected_conflicts"] != record.get("expected_conflicts")):
                raise APIError(422, "CONFLICT_REVIEW_REQUIRED", "原裁决已单独评估冲突，修改时请明确提交冲突项。")
            if (existing and payload.submissions_sha256 is None
                    and set(record["evidence_ids"]) != set(existing["evidence_ids"])):
                raise APIError(409, "REVIEW_BINDING_REQUIRED", "修改裁决证据时，请核对初标并提交当前初标摘要。")
            if not _same_material([*initial_items, record]):
                raise APIError(409, "REVIEW_BINDING_MISMATCH", "仲裁须与本截点全部初标使用相同的材料和协议。")
            if existing and _panel_content(existing) == _panel_content(record):
                return deepcopy(existing)
            state = self._copy_for_update(scenario_id)
            self._retire(state, scenario_id, "adjudication_revised")
            state["adjudications"][scenario_id] = record
            self._save(state)
            return deepcopy(record)

    def delete_adjudication(self, scenario_id: str) -> dict:
        with self._lock:
            if scenario_id not in self._state["adjudications"]:
                raise APIError(404, "ADJUDICATION_NOT_FOUND", "未找到该截点的仲裁记录。")
            state = self._copy_for_update(scenario_id)
            del state["adjudications"][scenario_id]
            self._save(state)
            return {"deleted": True, "scenario_id": scenario_id}

    def list_adjudications(self) -> list[dict]:
        with self._lock:
            return deepcopy([self._state["adjudications"][sid] for sid in sorted(self._state["adjudications"])])

    def map_adjudications(self) -> dict[str, dict]:
        with self._lock:
            return deepcopy(self._state["adjudications"])

    def agreement_report(self) -> dict:
        with self._lock:
            groups = {sid: raters for sid, raters in self._state["submissions"].items() if raters}
            report = compute_agreement_report(groups, self._state["adjudications"], include_reference_disagreements=True)
            protocols = {r["protocol_version"] for group in groups.values() for r in group.values()}
            if protocols:
                report["protocol_version"] = next(iter(protocols)) if len(protocols) == 1 else "mixed"
            for dispute in report["disputed_scenarios"]:
                dispute["submissions_sha256"] = _panel_digest(dispute["submissions"])
            return deepcopy(report)

    def resolve_gold_references(self, fallback_single: dict[str, dict] | None = None) -> dict[str, dict]:
        """Only cutoffs outside the panel can fall back to a single-rater reference."""
        with self._lock:
            resolved = {sid: {**item, "reference_source": "single_annotator"}
                        for sid, item in (fallback_single or {}).items() if sid not in self._state["submissions"]}
            for sid, by_rater in self._state["submissions"].items():
                items = [by_rater[r] for r in sorted(by_rater)]
                if len(items) < 2 or not _same_material(items):
                    continue
                adj = self._state["adjudications"].get(sid)
                if adj is not None:
                    resolved[sid] = {**adj, "annotator_id": adj["adjudicator_id"],
                                     "rationale": adj["adjudication_rationale"], "reference_source": "adjudicated_consensus"}
                elif not _panel_disputes(items):
                    resolved[sid] = {**items[0], "annotator_id": ",".join(sorted(by_rater)),
                                     "resolved_from_annotators": sorted(by_rater),
                                     "reference_source": "unanimous_multi_rater"}
            return deepcopy(resolved)

    def export_annotations_jsonl(self) -> str:
        """Export independent initial submissions as standard Plan §6.4 annotations.jsonl."""
        # Version 1 always serialized [] even for a question the form never asked.
        rows = ({"panel_format_version": 2, **r} for r in self.list_submissions())
        return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)

    def export_adjudication_jsonl(self) -> str:
        """Export consensus adjudications as standard Plan §6.4 adjudication.jsonl."""
        rows = self.list_adjudications()
        return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows)

    def export_consensus_jsonl(self) -> str:
        """Export resolved multi-rater consensus (unanimous + adjudicated, excluding single-rater fallback)."""
        resolved = self.resolve_gold_references(None)
        return "".join(json.dumps(resolved[sid], ensure_ascii=False, sort_keys=True) + "\n" for sid in sorted(resolved))
