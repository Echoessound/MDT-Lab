"""Feasibility of trigger and history quotas on the audited ACRIN dev subset.

No family is sampled. The only inputs to quota matching are family membership,
trigger type, and number of visible events (including the trigger).
"""

import argparse
from collections import Counter
from itertools import chain, combinations, product
import json
from pathlib import Path
import sys

if not __package__:
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]

from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_budget import balanced_request_bounds
from scripts import audit_acrin_sources as sources


TRIGGERS = sources.packets.TRIGGERS
BANDS = ("1-3", "4-8", "9+")
SIZES = (20, 24, 28, 36)


def history_band(length):
    if type(length) is not int or length < 1:
        raise ValueError("可见事件数须为正整数。")
    return BANDS[(length > 3) + (length > 8)]


def _cells(pool):
    counts = Counter()
    families = {cell: set() for cell in product(TRIGGERS, BANDS)}
    for family, kind, length in pool:
        if kind not in TRIGGERS or not isinstance(family, str) or not family.strip():
            raise ValueError("病史分层需要已核验的病例族、触发类型和可见事件数。")
        cell = kind, history_band(length)
        families[cell].add(family)
        counts[cell] += 1
    table = {kind: {band: {"scenarios": counts[kind, band], "families": len(families[kind, band])}
                    for band in BANDS} for kind in TRIGGERS}
    return table, families


def _constraints(families):
    # Hall's condition on all groups of nonempty cells. Identical slots in each
    # cell share their neighbors, so only whole-cell subsets need to be checked.
    cells = [cell for cell, group in families.items() if group]
    return [(subset, len(set.union(*(families[cell] for cell in subset))))
            for size in range(1, len(cells) + 1) for subset in combinations(cells, size)]


def _slack(constraints, demand):
    # For a feasible plan this minimum equals the number of arbitrary families
    # that may be removed BEFORE allocation, allowing full rematching.
    return min((available - sum(demand[cell] for cell in subset)
                for subset, available in constraints if any(demand[cell] for cell in subset)), default=0)


def _options(available, quota):
    for short in range(min(available[0], quota) + 1):
        for medium in range(min(available[1], quota - short) + 1):
            long = quota - short - medium
            if long <= available[2]:
                yield short, medium, long


def _compare(families, quota):
    constraints = _constraints(families)
    choices = [_options([len(families[kind, band]) for band in BANDS], quota) for kind in TRIGGERS]
    feasible = robust = 0
    best = {}
    for allocation in product(*choices):
        demand = dict(zip(product(TRIGGERS, BANDS), chain.from_iterable(allocation), strict=True))
        slack = _slack(constraints, demand)
        if slack < 0:
            continue
        feasible += 1
        totals = tuple(map(sum, zip(*allocation)))
        # Minimize squared deviations from equal history margins. Then prefer
        # greater robustness and finally use the published row/column order.
        score = (sum((len(BANDS) * n - sum(totals)) ** 2 for n in totals), -slack, allocation)
        for label in ("closest", "coverage_with_reserve"):
            if label == "coverage_with_reserve":
                if slack < 1 or any(demand[cell] < 2 for cell, group in families.items() if group):
                    continue
                robust += 1
            if label not in best or score < best[label][0]:
                best[label] = score, {
                    "by_history": dict(zip(BANDS, totals)),
                    "by_trigger": {k: dict(zip(BANDS, row)) for k, row in zip(TRIGGERS, allocation)},
                    "removable_families_before_matching": slack,
                }
    return {
        "feasible_quota_tables": feasible,
        "coverage_with_reserve_tables": robust,
        **{label: best[label][1] if label in best else None for label in ("closest", "coverage_with_reserve")},
    }


def plan(*, transport_retries=1, repeats=1, raw_dir=None):
    audit, pool = sources._verified_development() if raw_dir is None else sources._verified_development(raw_dir)
    return coverage_report(audit, pool, transport_retries=transport_retries, repeats=repeats)


def coverage_report(audit, pool, *, transport_retries=1, repeats=1):
    checked = audit["cutoffs"]["capacity"]["visible_without_notice"]["exclude_reversed_families"]
    table, families = _cells(pool)
    if (len(pool) != checked["scenarios"] or len({item[0] for item in pool}) != checked["families"]
            or any(sum(cell["scenarios"] for cell in table[kind].values()) != checked["by_trigger"][kind]["scenarios"]
                   or len(set.union(*(families[kind, band] for band in BANDS))) != checked["by_trigger"][kind]["families"]
                   for kind in TRIGGERS)):
        raise ValueError("分层与原表复算的候选范围不一致。")
    designs = []
    for size in SIZES:
        quota = size // len(TRIGGERS)
        comparison = _compare(families, quota)
        if bool(comparison["feasible_quota_tables"]) != (size <= checked["max_balanced_total"]):
            raise ValueError("分层匹配与按触发类型复算的上限不一致。")
        designs.append({
            "families": size, "per_trigger": quota, **comparison,
            "request_bounds": balanced_request_bounds(TRIGGERS, quota, transport_retries=transport_retries,
                                                       repeats=repeats) if comparison["feasible_quota_tables"] else None,
        })
    return {
        "protocol_version": "acrin-dev-coverage-v1", "scope_sha256": audit["scope_sha256"],
        "calibration_sha256": audit["calibration_sha256"], "source_zip_sha256": audit["sources"]["zip_sha256"],
        "pool_sha256": digest(sorted(pool)), "pool": checked, "visible_events_including_trigger": table,
        "transport_retries": transport_retries, "repeats": repeats, "designs": designs,
        "sample_drawn": False, "provider_requests_sent": 0,
    }


def main():
    parser = argparse.ArgumentParser(description="离线测算 ACRIN 开发集的分层配额与请求上界，不抽样或调用模型。")
    parser.add_argument("--from-raw", type=Path, metavar="DIR", help="只从两份官方 ZIP 复建，无需历史输出目录")
    parser.add_argument("--transport-retries", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--repeats", type=int, default=1)
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("重复次数须为正整数。")
    try:
        result = plan(transport_retries=args.transport_retries, repeats=args.repeats, raw_dir=args.from_raw)
    except Exception:
        print("开发先导测算失败，请在本地核验原始资料、开发范围及配对配置。", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
