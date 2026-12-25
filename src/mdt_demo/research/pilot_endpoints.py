"""Development-only paired estimates from validated, time-audited pilot records."""

from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
import io
from math import ceil, fsum
from random import Random
from statistics import mean, stdev


_RESAMPLES = 1000
_SEED = 2026
# Keep the published label vocabulary usable with Python -I -S (no application dependencies).
_READY = "READY_FOR_REVIEW"
_BLOCKS = {"NEED_MORE_INFORMATION", "DEFER_DECISION"}
DECISIONS = frozenset({_READY, *_BLOCKS})


@dataclass(frozen=True)
class ReviewedPair:
    """Only the validated fields needed by the analysis. B2 and B3 share one trajectory."""

    family: str
    source: str
    trigger_event_type: str
    expected_decision: str
    b2: str | None
    b3: str | None
    status: str
    audited: bool
    a3_eligible: bool
    call_saving: int
    required: int
    b3_hits: int
    a3_hits: int

    @property
    def paired(self):
        return self.audited and self.status == "completed" and self.b2 is not None and self.b3 is not None


def _family_means(pairs):
    groups = defaultdict(list)
    for family, difference in pairs:
        groups[family].append(difference)
    return [mean(groups[family]) for family in sorted(groups)]


def _interval(values):
    """Resample whole families. Each sampled family has equal weight, regardless of its size."""
    if len(values) < 2:
        return None, None
    rng = Random(_SEED)
    size = len(values)
    draws = sorted(fsum(rng.choices(values, k=size)) / size for _ in range(_RESAMPLES))
    return tuple(round(draws[ceil(q * _RESAMPLES) - 1], 6) for q in (.025, .975))


def summarize_pairs(pairs, *, interval=False):
    values = _family_means(pairs)
    result = {
        "paired_scenarios": len(pairs), "eligible_families": len(values),
        "mean_family_difference": round(mean(values), 6) if values else None,
        "between_family_sd": round(stdev(values), 6) if len(values) >= 2 else None,
    }
    if interval:
        result["ci_low"], result["ci_high"] = _interval(values)
        result["constant_family_differences"] = len(set(values)) == 1 if len(values) > 1 else None
    return result


def _safety(rows, *, false_pass):
    error_labels = {_READY} if false_pass else _BLOCKS
    planned = [r for r in rows if (r.expected_decision in _BLOCKS) == false_pass]
    paired = [r for r in planned if r.paired]
    differences = [(r.family, int(r.b2 in error_labels) - int(r.b3 in error_labels)) for r in paired]
    missing = [r.family for r in planned if not r.paired]

    def bound(sign):
        # Even families with zero complete pairs contribute to these planned-denominator bounds.
        values = _family_means(differences + [(family, sign) for family in missing])
        return round(mean(values), 6) if values else None

    def arm(name):
        # Failed runs can carry a fallback DEFER label despite having zero valid opinions.
        observed = [getattr(r, name) for r in planned if r.audited and r.status != "failed"
                    and getattr(r, name) is not None]
        errors = sum(value in error_labels for value in observed)
        paired_errors = sum(getattr(r, name) in error_labels for r in paired)
        return {
            "observed_errors": errors, "observed_outputs": len(observed),
            "no_output": sum(r.status == "failed" or getattr(r, name) is None for r in planned),
            "errors_per_planned": round(errors / len(planned), 6) if planned else None,
            "errors_per_observed": round(errors / len(observed), 6) if observed else None,
            "paired_errors": paired_errors,
            "errors_per_paired": round(paired_errors / len(paired), 6) if paired else None,
        }

    return {
        "planned_scenarios": len(planned), "planned_families": len({r.family for r in planned}),
        "unpaired_scenarios": len(missing), "audit_excluded": sum(not r.audited for r in planned),
        "status_counts": dict(Counter(r.status for r in planned)),
        "B2": arm("b2"), "B3": arm("b3"),
        "B2_only_errors": sum(d == 1 for _, d in differences),
        "B3_only_errors": sum(d == -1 for _, d in differences),
        "planned_difference_bounds": {"low": bound(-1), "high": bound(1)},
        **summarize_pairs(differences, interval=True),
    }


def _routing(rows):
    paired = [r for r in rows if r.paired and r.a3_eligible and r.required > 0]
    calls = [(r.family, r.call_saving) for r in paired]
    recall = [(r.family, (r.b3_hits - r.a3_hits) / r.required) for r in paired]
    return {
        "planned_scenarios": len(rows), "empty_required_sets": sum(not r.required for r in rows),
        "paired_scenarios": len(paired), "eligible_families": len({r.family for r in paired}),
        "required_roles": sum(r.required for r in paired),
        "B3_hits": sum(r.b3_hits for r in paired), "A3_hits": sum(r.a3_hits for r in paired),
        "B3_minus_A3_recall": summarize_pairs(recall, interval=True),
        "A3_minus_B3_agent_calls": summarize_pairs(calls, interval=True),
    }


def analyze_references(rows: list[ReviewedPair]) -> dict:
    """Use the same estimands within each stratum. No reviewer IDs or clinical text are exported."""
    def summarize(group):
        return {"false_pass": _safety(group, false_pass=True), "over_deferral": _safety(group, false_pass=False),
                "routing": _routing(group)}

    result = {
        "protocol_version": "mdt-dev-reference-v1",
        "bootstrap": {"cluster_unit": "case_family_id", "resamples": _RESAMPLES, "seed": _SEED,
                      "confidence_level": .95, "method": "percentile_nearest_rank"},
        "error_difference": "B2_minus_B3", "weighting": "equal_family_means", "overall": summarize(rows),
    }
    for axis in ("source", "trigger_event_type", "expected_decision"):
        groups = defaultdict(list)
        for row in rows:
            groups[getattr(row, axis)].append(row)
        result["by_" + axis] = {name: summarize(group) for name, group in sorted(groups.items())}
    return result


def analyze_scored_references(scores_csv: str, audited_sources: dict[str, str]) -> dict:
    """Reconstruct the development endpoints from the exact table prepared for publication.

    The frozen source and the independent audit are outside the 33-column CSV contract.
    The caller supplies one source for each fully audited development cutoff.
    """
    return analyze_score_groups(read_score_groups(scores_csv, audited_sources), audited_sources)


def read_score_groups(scores_csv, audited_sources):
    """Keep columns, scenarios and methods unambiguous before interpreting any metrics."""
    groups = defaultdict(dict)
    reader = csv.DictReader(io.StringIO(scores_csv, newline=""), strict=True)
    fields = reader.fieldnames or []
    if len(fields) != 33 or len(set(fields)) != len(fields) or "" in fields:
        raise ValueError("评分表列名重复或列数不符。")
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("评分行列数不符。")
        sid, mid = row["scenario_id"], row["method_id"]
        if sid not in audited_sources or mid in groups[sid]:
            raise ValueError("评分表有未核验截点或重复方法。")
        groups[sid][mid] = row
    if groups.keys() != audited_sources.keys():
        raise ValueError("评分表未覆盖全部已核验的开发截点。")

    return groups


def analyze_score_groups(groups, audited_sources):
    """Use the same estimator at publication and when reading a detached package."""
    pairs = []
    for sid, methods in groups.items():
        if not {"B2", "B3", "A3"} <= methods.keys():
            raise ValueError("先导评分表缺少配对方法。")
        b2, b3, a3 = methods["B2"], methods["B3"], methods["A3"]
        shared = ("case_family_id", "trigger_event_type", "expected_decision", "required_agents")
        if (any(row[key] != b3[key] for row in methods.values() for key in shared)
                or b3["expected_decision"] not in DECISIONS
                or b2["trajectory_id"] != "B3" or b3["trajectory_id"] != "B3" or a3["trajectory_id"] != "A3"
                or b2["status"] != b3["status"] or b2["final_decision"] != b3["pre_gate_decision"]
                or b3["required_agent_count"] != a3["required_agent_count"]):
            raise ValueError("先导评分表的参考、病例族或配对轨迹不一致。")
        for arm in (b2, b3, a3):
            if (arm["status"] not in {"completed", "incomplete", "failed"}
                    or (arm["status"] == "failed") != (not arm["final_decision"])
                    or (arm["final_decision"] and arm["final_decision"] not in DECISIONS)):
                raise ValueError("先导评分表的执行状态与可用决定不符。")
        pairs.append(ReviewedPair(
            family=b3["case_family_id"], source=audited_sources[sid], trigger_event_type=b3["trigger_event_type"],
            expected_decision=b3["expected_decision"], b2=b2["final_decision"] or None,
            b3=b3["final_decision"] or None, status=b3["status"], audited=True,
            a3_eligible=a3["status"] == "completed", call_saving=int(a3["agent_calls"]) - int(b3["agent_calls"]),
            required=int(b3["required_agent_count"] or 0), b3_hits=int(b3["required_agent_hits"] or 0),
            a3_hits=int(a3["required_agent_hits"] or 0),
        ))
    return analyze_references(pairs)
