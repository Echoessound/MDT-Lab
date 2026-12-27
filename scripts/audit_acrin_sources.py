"""Reconcile ACRIN development events to TCIA forms and quantify timing sensitivities.

Organizer-only, aggregate output. No model archive or reviewer answers are needed.
The full source is used for retrospective discrepancy counts only. Every replayed
input is rebuilt using freeze_context and bound to the published development row.
"""

import argparse
from collections import Counter, defaultdict
from datetime import timedelta
import hashlib
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory

if not __package__:
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]

from mdt_demo.research.acrin_source_audit import audit_source_events
from mdt_demo.research.acrin_timing import registration_event, require_visible_registration
from mdt_demo.research.archived_scoring import _unique_archive_keys
from mdt_demo.research.blind_review import material_from_frozen, review_material
from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, replay_frozen_split, select_split
from mdt_demo.research.cohort_split import scenario_manifest_lines
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_planning import _development_index
from mdt_demo.research.temporal_audit import audit_frozen_snapshot

from scripts import prepare_acrin_calibration as packets


_BINS = (0, 7, 14, 30, 60, 90)
_LABELS = ("0", "1-7", "8-14", "15-30", "31-60", "61-90", ">90")
_NOTICE = "same_day_ordering_notice"
# Published material digests, in calibration packet order. Reconstruct only
# from verified dev records, then require the original whole-file checksum.
_CALIBRATION_ORDER = (
    "86e23a24da8a5c2859affe0f6cae4074933168f9c4df580b1867d88a68d4a5ff",
    "92f3287e4d38b7108e8c4f8629c4b547e40ea39b3cd7050a7fe5eb61b7927014",
    "17751078b5fb72bccb80a19c4a8817fd1f1ee570a9051dc4fbf85e0b1f8f172f",
    "f3e67f801f04e56141db88eb9d34192445618812cb92a32ae929c417704d9015",
    "09267efb26ebe6258e902e4337d7ea05c543ce355229e1d9c7f2f81e5192ecc2",
)


def _distribution(pairs):
    """One observation per source row. Separately report medians with equal family weights."""
    bins = dict.fromkeys(_LABELS, 0)
    within = defaultdict(list)
    days = []
    for family, value in pairs:
        if type(value) is not int or value < 0:
            raise ValueError("原表日期间隔缺失、类型错误或为负。")
        within[family].append(value)
        days.append(value)
        bins[_LABELS[sum(value > end for end in _BINS)]] += 1
    positive = [d for d in days if d > 0]
    return {
        "records": len(days), "families": len(within), "positive": len(positive),
        "median_days": median(days) if days else None,
        "positive_median_days": median(positive) if positive else None,
        "median_of_family_medians_days": median(map(median, within.values())) if within else None,
        "min_days": min(days, default=None), "max_days": max(days, default=None), "bins_days": bins,
    }


def _paired_dates(case, start_column, end_column):
    # Both ends must belong to exactly the same physical form, even when two
    # different scans share a calendar day or an event suffix.
    records = defaultdict(dict)
    for event in case.timeline:
        column = event.source_fields["offset_days"]
        if column in (start_column, end_column):
            if not event.source_record_locator:
                raise ValueError("日期配对缺少源行定位符。")
            record = records[event.source_record_locator]
            if column in record:
                raise ValueError("同一源行出现重复日期事件。")
            record[column] = event.occurred_at
    for pair in records.values():
        if len(pair) != 2:
            raise ValueError("日期配对缺少同源记录。")
        yield pair[start_column], pair[end_column]


def _window_summary(matches):
    """Do not treat overlapping source windows as independent cutoffs."""
    return {
        "record_cutoff_pairs": len(matches),
        "scenarios": len({(family, trigger) for family, _, trigger in matches}),
        "forms": len({(family, form) for family, form, _ in matches}),
        "families": len({family for family, _, _ in matches}),
    }


def _intervals(cases):
    scans, forms, reversals = [], [], []
    reversed_families = set()
    affected, interior, before_same_day = [], [], []
    affected_days, interior_days = set(), set()
    notices = Counter()
    for case in cases:
        family = case.case_id
        events_per_day = Counter(event.occurred_at for event in case.timeline)
        for start, end in _paired_dates(case, "IMe10d", "IMe11d"):
            scans.append((family, (end - start).days))
        for start, end in _paired_dates(case, "T1e2d", "T1e3d"):
            if end < start:
                reversed_families.add(family)
                reversals.append((start - end).days)
        for receipt in case.timeline:
            if receipt.event_type != "follow_up":
                continue
            received = receipt.facts.get("offset_days")
            assessed = receipt.facts.get("assessment_offset_days")
            if type(received) is not int or type(assessed) is not int or received < assessed:
                raise ValueError("随访评估与收表日期无法核验。")
            days = received - assessed
            forms.append((family, days))
            if events_per_day[receipt.occurred_at] > 1:
                notices["same_day" if days == 0 else "positive"] += 1
            if "progression_assessment" not in receipt.facts:
                continue
            notices["with_assessment"] += 1
            assessment = receipt.occurred_at - timedelta(days=days)
            # Compare dates only. Never move a form or its result into a prior snapshot.
            for trigger in case.timeline:
                if (trigger.occurred_at == receipt.occurred_at and trigger.event_id < receipt.event_id):
                    # Same-day event IDs determine replay order, not clinical chronology.
                    before_same_day.append((family, receipt.source_record_locator, trigger.event_id))
                if assessment <= trigger.occurred_at < receipt.occurred_at:
                    match = (family, receipt.source_record_locator, trigger.event_id)
                    affected.append(match)
                    affected_days.add((family, trigger.occurred_at))
                    if assessment < trigger.occurred_at:
                        interior.append(match)
                        interior_days.add((family, trigger.occurred_at))
    return {
        "pet_scan_to_read": _distribution(scans),
        "follow_up_assessment_to_receipt": {
            **_distribution(forms), "with_progression_assessment": notices["with_assessment"],
            "receipt_order_notices": {"zero_interval": notices["same_day"], "positive_interval": notices["positive"]},
            "assessment_day_inclusive_to_before_receipt": _window_summary(affected),
            "strictly_between_dates": _window_summary(interior),
            "distinct_family_days": {"assessment_day_inclusive_to_before_receipt": len(affected_days),
                                     "strictly_between_dates": len(interior_days)},
            "receipt_day_before_by_event_id": _window_summary(before_same_day),
            "overlap_with_inclusive_window_scenarios": len(
                {(f, t) for f, _, t in before_same_day} & {(f, t) for f, _, t in affected}
            ),
        },
        "reversed_radiotherapy": {
            "pairs": len(reversals), "families": len(reversed_families),
            "max_reversal_days": max(reversals, default=None),
        },
    }, reversed_families


def _cutoffs(cases, dev, calibration, reversed_families):
    return _cutoffs_and_pool(cases, dev, calibration, reversed_families)[0]


def _cutoffs_and_pool(cases, dev, calibration, reversed_families):
    summary, candidates = _cutoffs_and_rows(cases, dev, calibration, reversed_families)
    return summary, _pool(candidates)


def _pool(rows):
    """Expose only the three design variables used by the quota calculation."""
    return [(row["case_family_id"], row["trigger_event_type"], row["visible_event_count"]) for row in rows]


def _cutoffs_and_rows(cases, dev, calibration, reversed_families):
    if not calibration or not calibration.keys() <= dev.keys():
        raise ValueError("校准范围不属于开发清单。")
    excluded = {dev[sid]["case_family_id"] for sid in calibration}
    if len(excluded) != len(calibration):
        raise ValueError("校准任务必须来自不同病例族。")
    seen, notice_days = set(), set()
    accepted, flagged = Counter(), Counter()
    pools = defaultdict(list)
    for case in cases:
        registration = registration_event(case)
        if registration is None:
            raise ValueError("缺少可复核的登记来源。")
        for trigger in case.timeline:
            frozen = freeze_context(case, trigger.event_id)
            material = material_from_frozen(frozen)
            sid = material["scenario_id"]
            row = dev.get(sid)
            audit = audit_frozen_snapshot(case, frozen, trigger.event_id)
            warnings = [c["code"] for c in audit["checks"] if c["status"] == "warning"]
            if (not row or sid in seen or row["scenario_id"] != sid or row["split"] != "dev"
                    or row["case_id"] != case.case_id or row["case_family_id"] != case.case_id
                    or type(row["case_version"]) is not int or row["case_version"] != case.version
                    or row["trigger_event_id"] != trigger.event_id or row["trigger_event_type"] != trigger.event_type
                    or row["cutoff_date"] != trigger.occurred_at.isoformat()
                    or type(row["visible_event_count"]) is not int or row["visible_event_count"] != len(frozen.timeline)
                    or row["temporal_audit_passed"] is not True or audit["passed"] is not True
                    or row["temporal_audit_warnings"] != warnings
                    or digest(frozen.model_dump(mode="json")) != row["frozen_input_sha256"]
                    or material["input_sha256"] != row["blind_material_sha256"]
                    or (sid in calibration and digest(material) != digest(calibration[sid]))):
                raise ValueError("开发截点覆盖、冻结输入、时序复核或校准材料不一致。")
            seen.add(sid)
            family = row["case_family_id"]
            visible = registration in frozen.timeline
            try:
                require_visible_registration(case, trigger.event_id)
            except ValueError:
                if visible:
                    raise
            else:
                if not visible:
                    raise ValueError("登记不可见时运行入口没有阻断。")
            accepted["visible" if visible else "blocked"] += 1
            notice = _NOTICE in warnings
            if notice:
                notice_days.add((family, trigger.occurred_at))
                accepted["ordering_notices"] += 1
            if family in reversed_families:
                flagged["scenarios"] += 1
                flagged["visible"] += visible
            if family in excluded or not visible:
                continue
            for label, include in (("visible", True), ("later", trigger.occurred_at > registration.occurred_at)):
                if include:
                    pools[label].append(row)
                    if not notice:
                        pools[label + "_without_notice"].append(row)
    if seen != dev.keys():
        raise ValueError("未完整重放开发截点。")
    summary = {
        "replayed": len(seen), "registration_visible": accepted["visible"], "blocked": accepted["blocked"],
        "same_day_notices": accepted["ordering_notices"], "family_days_with_notice": len(notice_days),
        "families_with_notice": len({family for family, _ in notice_days}),
        "reversed_family_scenarios": flagged["scenarios"],
        "reversed_family_visible": flagged["visible"],
        "reversed_family_calibration_overlap": len(excluded & reversed_families),
        "excluded_calibration_families": len(excluded),
        "capacity": {
            label: {
                "all": packets._capacity(pools[label]),
                "exclude_reversed_families": packets._capacity([
                    row for row in pools[label] if row["case_family_id"] not in reversed_families
                ]),
            }
            for label in ("visible", "visible_without_notice", "later", "later_without_notice")
        },
    }
    # Preserve the parent manifest order used by the runner's --scenario-id filter.
    eligible = {row["scenario_id"] for row in pools["visible_without_notice"]
                if row["case_family_id"] not in reversed_families}
    return summary, [row for sid, row in dev.items() if sid in eligible]


def _archived_inputs(root, pins):
    parent = root / "outputs/acrin_6668_increment_v1"
    release = root / "outputs/acrin_6668_increment_v1_unseen"
    scope = _development_index(parent / "frozen_cohort", release / "organizer/scenario_manifest.jsonl")
    if (scope.dataset_sha != pins["dataset_manifest.json"] or scope.parent_scenario_sha != pins["scenario_manifest.jsonl"]
            or scope.subset_sha != pins["subset_manifest.jsonl"] or scope.subset_sha != packets.SCOPE_SHA256):
        raise ValueError("父清单或未见子集指纹不符。")
    versions, _, _ = replay_frozen_split(parent / "frozen_cohort", sorted((parent / "inputs").glob("*.json")), "dev")
    selected = {(row["case_id"], row["case_version"]) for row in scope.dev.values()}
    cases = [case for case in versions if (case.case_id, case.version) in selected]
    return cases, scope.dev, (packets.RELEASE / packets.TASKS).read_bytes()


def _rebuild_inputs(cache, pins):
    """Recover exactly the same development inputs with no archived directory."""
    from scripts.reproduce_dev_baselines import _acrin_inputs, _verify

    with TemporaryDirectory(prefix="mdt-acrin-source-") as tmp:
        specs, eligible = _acrin_inputs(cache, Path(tmp))
        cases, manifest, rows = prepare_cohort(specs, trigger_scope="all", dev_ratio=.30, seed=2026)
    for name, raw in manifest_files(manifest, rows).items():
        _verify(pins, name, raw)
    split = manifest["split"]
    if split["cross_split_family_overlap"] or set(split["dev_families"]) & set(split["test_families"]):
        raise ValueError("病例族跨集重叠。")
    subset = [r for r in rows if r["case_id"] in eligible]
    _verify(pins, "subset_manifest.jsonl", "".join(scenario_manifest_lines(subset)).encode())
    selected, dev = select_split(cases, subset, "dev")
    by_digest = {r["blind_material_sha256"]: r for r in dev}
    if len(by_digest) != len(dev) or not set(_CALIBRATION_ORDER) <= by_digest.keys():
        raise ValueError("未能在开发子集中唯一定位历史校准材料。")
    versions = {(c.case_id, c.version): c for c in selected}
    tasks = []
    for key in _CALIBRATION_ORDER:
        row = by_digest[key]
        case = versions[row["case_id"], row["case_version"]]
        task = review_material(case, row["trigger_event_id"])
        tasks.append(json.dumps(task, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
    return selected, {r["scenario_id"]: r for r in dev}, "".join(tasks).encode()


def _verified_development(raw_dir=None):
    report, candidates, _ = _verified_candidates(raw_dir)
    return report, _pool(candidates)


def _verified_candidates(raw_dir=None):
    """One source replay for the capacity report and the development-only draw."""
    root = packets.ROOT
    pins = json.loads((root / "docs/dev_baseline_sha256.json").read_bytes())["acrin_unseen"]
    if pins["subset_manifest.jsonl"] != packets.SCOPE_SHA256:
        raise ValueError("未见开发范围与校准版本不符。")
    if raw_dir is None:
        cache = root / "data/raw/external"
        cases, dev, raw = _archived_inputs(root, pins)
    else:
        cache = Path(raw_dir)
        cases, dev, raw = _rebuild_inputs(cache, pins)
    if hashlib.sha256(raw).hexdigest() != packets.TASK_SHA256:
        raise ValueError("校准材料指纹不符。")
    calibration = {task["scenario_id"]: task for task in
                   (json.loads(line, object_pairs_hook=_unique_archive_keys) for line in raw.splitlines())}
    if len(calibration) != len(raw.splitlines()):
        raise ValueError("校准截点重复。")
    sources = audit_source_events(cases, cache)
    intervals, reversed_families = _intervals(cases)
    cutoffs, candidates = _cutoffs_and_rows(cases, dev, calibration, reversed_families)
    if (sources["events"] != cutoffs["replayed"]
            or sources["radiotherapy_pairs"]["reversed"] != intervals["reversed_radiotherapy"]["pairs"]):
        raise ValueError("原表计数与冻结重放不一致。")
    return {
        "protocol_version": "acrin-source-timing-dev-v1", "scope_sha256": pins["subset_manifest.jsonl"],
        "dataset_sha256": pins["dataset_manifest.json"], "parent_scenarios_sha256": pins["scenario_manifest.jsonl"],
        "calibration_sha256": packets.TASK_SHA256, "sources": sources, "intervals": intervals, "cutoffs": cutoffs,
    }, candidates, cases


def audit(raw_dir=None):
    return _verified_development(raw_dir)[0]


def main():
    parser = argparse.ArgumentParser(description="只读核验 ACRIN 开发集原表、日期间隔和候选容量，输出聚合 JSON。")
    parser.add_argument("--from-raw", type=Path, metavar="DIR", help="只从两份官方 ZIP 复建，无需历史输出目录")
    args = parser.parse_args()
    try:
        report = audit(args.from_raw)
    except Exception:
        print("ACRIN 原表时点核验失败，请核对原表、冻结材料、校准件和登记防护。", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
