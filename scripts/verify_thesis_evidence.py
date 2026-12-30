"""Rebuild thesis tables from offline synthetic runs, pinned development inputs and the optional pilot."""

import argparse
from collections import Counter, defaultdict
import csv
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
from statistics import mean, median
import sys

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from mdt_demo.research.engine import current_fact_evidence_ids, evidence_registry, freeze_context
from mdt_demo.research.evaluation import METHOD_ORDER
from mdt_demo.research.experiments import digest
from mdt_demo.research.workflow_designer import MOCK_PROTOCOL, PUBLISHED_MOCK_PROTOCOL, infer_semantic_completeness
from scripts import audit_acrin_sources, reproduce_dev_baselines as baseline, verify_behavior_baselines as behavior


DRAFT = ROOT / "docs/G07论文方法与开发结果.md"
PILOT_SHA256 = "89a2c19961f7c94a8d7a04659f38ad6c2cab84df947eaf867f4abaab80eb342e"
CURRENT_CSV_SHA256 = {
    "acrin_unseen": "b43a3eee1897f0883f1e0556f1a734ecdf8648607302881c13ad15a796ee7ae0",
    "tcia_nsclc": "3f8a502f1a9b049e4ec47b945b8fe0287c4443cfa323f6c5602a151bffa8c909",
    "tcga_luad": "9cd5bbccf89374d3746553f79250ea78711377e27a4b02cb4cc15bbbbc18d69e",
}
NAMES = {"acrin_unseen": "ACRIN 6668", "tcia_nsclc": "TCIA NSCLC", "tcga_luad": "TCGA-LUAD"}
KINDS = {"observation": "观察", "imaging": "影像", "treatment": "治疗", "follow_up": "随访",
         "recurrence": "复发", "diagnosis": "诊断"}
READY, NEED, DEFER = "READY_FOR_REVIEW", "NEED_MORE_INFORMATION", "DEFER_DECISION"
GROUPS = ("behavior", "workload", "triggers", "decisions", "sources", "recency", "windows", "pilot", "usage")


def _require(condition):
    if not condition:
        raise ValueError("证据核对失败")


def _table(header, rows):
    def line(values):
        _require(len(values) == len(header))
        return "| " + " | ".join(map(str, values)) + " |"

    return "\n".join([line(header), line(["---"] + ["---:"] * (len(header) - 1)), *(line(row) for row in rows)])


def _index(data, version):
    """One complete eight-method block per verified frozen input. Never accept unscored or annotated rows."""
    result = defaultdict(dict)
    reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""))
    _require(reader.fieldnames and len(reader.fieldnames) == len(set(reader.fieldnames)) == 35)
    for row in reader:
        key, method = row["scenario_id"], row["method_id"]
        _require(None not in row and None not in row.values() and method not in result[key]
                 and row["execution_mode"] == "mock" and row["execution_source"] == "deterministic_rules"
                 and row["status"] == "completed" and row["failed_calls"] == "0"
                 and row["matrix_protocol_version"] == version and row["trigger_event_type"] in KINDS
                 and row["case_family_id"] and key == f"{row['case_id']}:v{row['case_version']}:{row['trigger_event_id']}"
                 and not any(row[k] for k in ("expected_decision", "required_agents", "reference_missing_fields")))
        result[key][method] = row
    _require(result and all(set(group) == set(METHOD_ORDER) for group in result.values()))
    return result


def _calls(row):
    agents = json.loads(row["selected_agents"])
    calls = int(row["agent_calls"])
    _require(type(agents) is list and 1 <= len(agents) == len(set(agents)) <= 4
             and row["discussion_rounds"] in {"0", "1"}
             and calls == len(agents) * (1 + int(row["discussion_rounds"])))
    return len(agents), calls


def _summarize(scope, files):
    """Decompose total calls and pair within each family before giving families equal weight."""
    old = _index(files["paired_results.csv"], PUBLISHED_MOCK_PROTOCOL)
    new = _index(files["current.csv"], MOCK_PROTOCOL)
    _require(scope["split"] == "dev" and old.keys() == new.keys() and len(old) == scope["scenarios"]
             and len(old) * len(METHOD_ORDER) == scope["method_rows"])
    by_family, by_trigger, counts = defaultdict(list), defaultdict(Counter), Counter()
    identity = ("case_family_id", "trigger_event_type", "visible_events", "frozen_input_sha256", "blind_material_sha256")
    for sid, rows in old.items():
        now = new[sid]
        for mid, previous in rows.items():
            current = now[mid]
            _require(all(previous[k] == current[k] == rows["B3"][k] for k in identity))
            if mid != "A2":
                _require(current == {**previous, "matrix_protocol_version": MOCK_PROTOCOL})
        b2, b3, a1, a3, a4 = (rows[mid] for mid in ("B2", "B3", "A1", "A3", "A4"))
        _require(b2["trajectory_id"] == b3["trajectory_id"] == "B3"
                 and b2["final_decision"] == b3["pre_gate_decision"]
                 and all(b2[k] == b3[k] for k in ("selected_agents", "discussion_rounds", "agent_calls")))
        first, routed = _calls(b3)
        fixed_first, fixed = _calls(a3)
        _require(fixed_first == 4)
        counts.update(initial=first, discussion=routed - first, routed=routed, fixed=fixed)
        by_trigger[b3["trigger_event_type"]][first, routed, fixed_first, fixed] += 1
        by_family[b3["case_family_id"]].append(fixed - routed)
        counts["both_need"] += b2["final_decision"] == b3["final_decision"] == NEED
        counts["gate_change"] += b2["final_decision"] != b3["final_decision"]
        counts["memory_change"] += any(a1[key] != b3[key] for key in ("final_decision", "missing_count"))
        counts["deferred"] += a4["final_decision"] == DEFER
        earlier, later = rows["A2"], now["A2"]
        counts["old_ready"] += earlier["final_decision"] == READY
        counts["new_ready"] += later["final_decision"] == READY
        counts["changed"] += earlier["final_decision"] != later["final_decision"]
        counts["missing_changed"] += earlier["rule_missing_fields"] != later["rule_missing_fields"]
        for row in (earlier, later):
            _require(int(row["missing_count"]) == len(json.loads(row["rule_missing_fields"])))

    _require(len(by_family) == scope["families"] and counts["routed"] == scope["B3_calls"]
             and counts["fixed"] == scope["A3_calls"] and all(len(c) == 1 for c in by_trigger.values()))
    deltas = [Fraction(sum(values), len(values)) for values in by_family.values()]
    direction = (sum(v > 0 for v in deltas), sum(v == 0 for v in deltas), sum(v < 0 for v in deltas))
    label = NAMES[scope["cohort"]]
    workload = (label, len(by_family), len(old), counts["initial"], counts["discussion"], counts["routed"],
                counts["fixed"], f"{1 - counts['routed'] / counts['fixed']:.1%}", f"{float(mean(deltas)):.3f}",
                " / ".join(map(str, direction)))
    triggers = []
    for kind in KINDS:
        if kind in by_trigger:
            (first, routed, fixed_first, fixed), n = next(iter(by_trigger[kind].items()))
            triggers.append((label, KINDS[kind], n, first, routed - first, routed, fixed, fixed - routed))
    decisions = (label, counts["both_need"], counts["gate_change"], counts["memory_change"], counts["deferred"],
                 counts["old_ready"], counts["new_ready"], counts["changed"], counts["missing_changed"])
    return workload, triggers, decisions, old, new


def _support(frozen, row, *, published):
    """Cross-check the actual A2 readout against dated evidence and field-level source locators."""
    comp = infer_semantic_completeness(frozen, row["trigger_event_id"], replay_baseline=published)
    missing = comp["post_inference_missing"] if comp["can_auto_enrich"] else comp["strict_missing"]
    _require(sorted(missing) == json.loads(row["rule_missing_fields"])
             and row["final_decision"] == (NEED if missing else READY))
    if comp["can_auto_enrich"]:
        _require(row["trajectory_id"] == "A2" and row["input_trigger_event_id"] == comp["extension_event_id"]
                 and int(row["input_case_version"]) == frozen.version + 1)
    else:
        _require(row["trajectory_id"] == "B3" and row["input_trigger_event_id"] == row["trigger_event_id"])
    registered = {ref["evidence_id"]: ref for ref in evidence_registry(frozen)}
    dates = {event.event_id: event.occurred_at for event in frozen.timeline}
    active = current_fact_evidence_ids(frozen)
    sources = {}
    for item in comp["semantic_inferred"]:
        key, source = item["fact_key"], item["source_event_id"]
        refs = item["supporting_evidence_ids"]
        _require(key not in sources and item["inferred_value"] is True and item["rule_id"]
                 and item["source_age_days"] == (frozen.timeline[-1].occurred_at - dates[source]).days
                 and item["source_evidence_id"] == refs[0])
        for eid in refs:
            ref = registered[eid]
            _require(ref["event_id"] == source and ref["source_field"] and ref["source_record_locator"]
                     and ref["value"] is not None and not ref["synthetic"] and (published or eid in active))
        sources[key] = source
    return sources


def _acrin_sources(cases, old, new):
    """Classify the differences using event type and source column, never a patient identifier."""
    labels = {
        ("imaging", "IMe10d", "imaging_complete"): "扫描已登记，当前判读未见",
        ("imaging", "IMe11d", "imaging_complete"): "最新判读未满足影像规则",
        ("follow_up", "rec", "follow_up_complete"): "本次随访表缺少进展评估",
        ("follow_up", "rec", "imaging_complete"): "随访时最新影像缺少合格依据",
        ("observation", "rec", "observation_reviewed"): "未完成检查或未开始放疗的收表记录",
    }
    totals, changed = Counter(), Counter()
    families, ready_families = defaultdict(set), set()
    seen, reads, delays = set(), Counter(), defaultdict(list)
    assessment_gaps = []
    for case in cases:
        for trigger in case.timeline:
            sid = f"{case.case_id}:v{case.version}:{trigger.event_id}"
            earlier, later = old[sid]["A2"], new[sid]["A2"]
            frozen = freeze_context(case, trigger.event_id)
            _require(sid not in seen and not frozen.unplaced_records
                     and earlier["frozen_input_sha256"] == digest(frozen.model_dump(mode="json")))
            seen.add(sid)
            original = _support(frozen, earlier, published=True)
            revised = _support(frozen, later, published=False)
            removed = original.keys() - revised.keys()
            _require(original.keys() >= revised.keys() and len(removed) <= 1)
            if removed:
                key, = removed
                label = labels[trigger.event_type, trigger.source_fields["offset_days"], key]
                _require(original[key] != trigger.event_id and later["final_decision"] == NEED)
                totals[label] += 1
                changed[label] += earlier["final_decision"] == READY
                families[label].add(earlier["case_family_id"])
                if earlier["final_decision"] == READY:
                    ready_families.add(earlier["case_family_id"])
            if later["final_decision"] == READY and trigger.event_type == "follow_up":
                image = next(ev for ev in reversed(frozen.timeline) if ev.event_type == "imaging")
                _require(revised["imaging_complete"] == image.event_id
                         and image.source_fields["offset_days"] == "IMe11d"
                         and revised["follow_up_complete"] == trigger.event_id)
                gap = (trigger.occurred_at - image.occurred_at).days
                _require(gap == trigger.facts["offset_days"] - image.facts["offset_days"] and gap >= 0)
                delays[later["case_family_id"]].append(gap)
                # Retrospective comparison only. Do not move a receipt back to the assessment date.
                assessment_gaps.append(trigger.facts["assessment_offset_days"] - image.facts["offset_days"])
                reads[later["case_family_id"], image.event_id] += 1
    _require(seen == old.keys() == new.keys() and delays)
    reasons = [(label, totals[label], changed[label], totals[label] - changed[label], len(families[label]))
               for label in labels.values()]
    reasons.append(("合计（末列去重）", totals.total(), changed.total(), totals.total() - changed.total(),
                    len(set().union(*families.values()))))
    ages = [age for values in delays.values() for age in values]
    recency = [
        (label, len(values), len(delays), len(reads), min(values), f"{median(values):g}", max(values),
         sum(x < 0 for x in values), sum(x == 0 for x in values))
        for label, values in (("收表日", ages), ("评估日", assessment_gaps))
    ]
    windows = [
        (days, sum(gap <= days for gap in ages), sum(gap > days for gap in ages),
         sum(min(values) <= days for values in delays.values()), sum(max(values) <= days for values in delays.values()))
        for days in (30, 90, 180, 365)
    ]
    return reasons, recency, windows, len(ready_families), sum(n > 1 for n in reads.values()), max(reads.values())


def development(cache):
    pins = json.loads(baseline.PINS.read_bytes())
    workload, triggers, decisions, checksums = [], [], [], {}
    for cohort in baseline.COHORTS:
        scope, files = baseline.reproduce(cohort, cache, pins[cohort], compare_current=True)
        summary, groups, outcomes, old, new = _summarize(scope, files)
        workload.append(summary)
        triggers.extend(groups)
        decisions.append(outcomes)
        checksums[cohort] = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        _require(checksums[cohort]["current.csv"] == CURRENT_CSV_SHA256[cohort])
        if cohort == "acrin_unseen":
            # Independently check the original A0, IM, T1 and F1 forms. No selection is made.
            _, _, cases = audit_acrin_sources._verified_candidates(cache)
            reasons, recency, windows, changed_families, reused, most = _acrin_sources(cases, old, new)
            _require(reasons[-1][1:3] == (outcomes[-1], outcomes[-2]))

    return {
        "workload": _table(("开发集", "族", "截点", "B3 初审", "B3 讨论", "B3 合计", "A3 合计",
                            "相对减少", "按族平均差", "正 / 零 / 负"), workload),
        "triggers": _table(("开发集", "触发", "截点", "B3 初审", "B3 讨论", "B3 合计", "A3 合计", "差"), triggers),
        "decisions": _table(("开发集", "B2 和 B3 均补件", "门控改变标签", "A1 变化", "A4 暂缓",
                             "旧 A2 可复核", "新 A2 可复核", "A2 标签变化", "A2 缺件变化"), decisions),
        "sources": _table(("ACRIN 变化来源", "缺件变化", "可复核转补件", "仍补件", "涉及族"), reasons)
                   + f"\n\n由可复核转为补件的截点涉及 {changed_families} 个病例族。",
        "recency": _table(("基准日", "截点", "病例族", "不同判读", "最小值", "中位数", "最大值", "负值数", "同日数"),
                          recency) + f"\n\n其中 {reused} 份判读被多次引用，单份最多用于 {most} 个随访截点。",
        "windows": _table(("窗口（天）", "窗内截点", "窗外截点", "至少一次在窗内的族", "所有随访均在窗内的族"), windows),
    }, checksums


def pilot_tables(raw):
    """The optional historical section is tied to the byte-identical, independently replayable G05 plan."""
    _require(hashlib.sha256(raw).hexdigest() == PILOT_SHA256)
    plan = json.loads(raw)
    _require(plan["unseal_gate"]["status"] == "locked" and plan["test_scenarios_evaluated"] == 0
             and plan["annotated_scenarios"] == 0 and plan["request_budget"] is None)
    methods = Counter()
    for counts in plan["method_status_counts"].values():
        methods.update(counts)
    trajectories = Counter(plan["trajectory_status_counts"])
    _require(methods == trajectories + Counter(plan["method_status_counts"]["B2"])
             and trajectories.total() == plan["latest_trajectory_count"])
    rows = [(name, c.total(), c["completed"], c["incomplete"], c["failed"])
            for name, c in (("方法读数", methods), ("去重轨迹", trajectories))]
    usage = []
    for name, key, n in (("末次保留", "latest_usage", trajectories.total()),
                         ("含被替代尝试", "cumulative_usage", plan["attempt_count"])):
        data = plan[key]
        _require(data["prompt_tokens"] is data["completion_tokens"] is None
                 and data["prompt_usage_requests"] == data["completion_usage_requests"])
        usage.append((name, n, data["llm_calls"], data["retry_count"], data["prompt_usage_requests"],
                      data["known_prompt_tokens"], data["known_completion_tokens"]))
    return {
        "pilot": _table(("统计单位", "总数", "完成", "部分完成", "失败"), rows),
        "usage": _table(("范围", "轨迹尝试", "HTTP 尝试", "重试", "输入与输出各有回执",
                         "已知输入 token", "已知输出 token"), usage),
    }


def _section(key, body):
    return f"<!-- G07 {key} -->\n{body}\n<!-- /G07 {key} -->"


def check_draft(draft, tables):
    for key, body in tables.items():
        _require(draft.count(f"<!-- G07 {key} -->") == draft.count(f"<!-- /G07 {key} -->") == 1
                 and _section(key, body) in draft)


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读复核论文的合成基准、开发集分层表与可选的历史先导表。")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--synthetic-only", action="store_true", help="仅核对合成基准，不读取原表。")
    scope.add_argument("--cache-dir", type=Path, default=ROOT / "data/raw/external")
    parser.add_argument("--pilot-plan", type=Path, help="另核对指定的历史先导原件 pilot_plan.json。")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--print-tables", action="store_true", help="仅输出重建表格，不检查文稿。")
    output.add_argument("--json", action="store_true", help="输出本次核对范围及指纹。")
    args = parser.parse_args(argv)
    if args.synthetic_only and args.pilot_plan:
        parser.error("仅核对合成基准时不能指定先导原件。")
    stage = "合成基准"
    try:
        tables = {"behavior": behavior.behavior_table(behavior.verify()["rows"])}
        checksums = {}
        if not args.synthetic_only:
            stage = "开发原表、配对与派生来源"
            cohort_tables, checksums = development(args.cache_dir)
            tables.update(cohort_tables)
        if args.pilot_plan:
            stage = "历史先导原件"
            tables.update(pilot_tables(args.pilot_plan.read_bytes()))
        stage = "论文表格"
        if args.print_tables:
            print("\n\n".join(_section(key, body) for key, body in tables.items()))
            return 0
        check_draft(DRAFT.read_text(encoding="utf-8"), tables)
    except Exception as error:
        # The original validation error can contain source values or private paths.
        parser.exit(2, f"{stage}核对失败（{type(error).__name__}），未确认本轮结果。\n")
    unchecked = [name for name in GROUPS if name not in tables]
    if args.json:
        print(json.dumps({
            "checked": list(tables), "unchecked": unchecked, "tables_sha256": digest(tables),
            "files_sha256": checksums, "pilot_sha256": PILOT_SHA256 if args.pilot_plan else None,
        }, indent=2, sort_keys=True))
    else:
        print(f"已核对 {len(tables)} 个表格区块。未核对项为 {'、'.join(unchecked) or '无'}。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
