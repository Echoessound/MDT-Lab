"""Recompute the G05 development endpoints from a detached nine-file pack, offline."""

import argparse
import csv
import hashlib
import json
from pathlib import Path
import re
import sys

# Under python -I -S, import only the checked-out reader and estimator, never pack code.
if __name__ == "__main__":
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / "src"), str(root)]

from mdt_demo.research import pilot_endpoints as endpoints
from mdt_demo.research.pilot_execution import check_execution
from mdt_demo.research.pilot_run_audit import check_binding, check_usage, failed_before_http
from scripts.pilot_table_checks import check_paper_tables
from scripts.verify_repro_integrity import PACK_FILES, _check_pack_links, _unique_fields


_TRAJECTORIES = {"B0", "B1", "B3", "A1", "A3", "A4"}
_METHODS = _TRAJECTORIES | {"B2"}
_ROLES = {"oncology", "radiology", "surgery", "pathology"}
_SHA = re.compile(r"[0-9a-f]{64}")


def _digest(value):
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _match(row, **expected):
    # JSON true == 1 in Python. Counts and audit flags must retain their declared types.
    if _digest({k: row[k] for k in expected}) != _digest(expected):
        raise ValueError("字段不一致")


def _index(raw):
    result = {}
    for line in raw.splitlines():
        row = json.loads(line, object_pairs_hook=_unique_fields)
        sid = row["scenario_id"]
        if not isinstance(sid, str) or not sid or sid in result:
            raise ValueError("截点编号无效或重复")
        _match(row, split="dev", temporal_audit_passed=True)
        result[sid] = row
    if not result:
        raise ValueError("缺少开发截点")
    return result


def _sources(dataset, scenarios):
    """Recover the first non-synthetic source in frozen order, not the execution channel."""
    catalog = {}
    for source in dataset["provenance_catalog"]:
        key = source["source_name"], source["artifact_sha256"]
        flag = source["synthetic"]
        if type(flag) is not bool or catalog.setdefault(key, flag) is not flag:
            raise ValueError("病例来源不明确")
    result = {}
    family_map = {}
    for sid, row in scenarios.items():
        case, version, trigger = row["case_id"], row["case_version"], row["trigger_event_id"]
        family = row["case_family_id"]
        if (type(version) is not int or version < 1 or sid != f"{case}:v{version}:{trigger}"
                or not isinstance(family, str) or not family or family_map.setdefault(case, family) != family
                or type(row["visible_event_count"]) is not int or row["visible_event_count"] < 1
                or not all(_SHA.fullmatch(row[k]) for k in ("frozen_input_sha256", "blind_material_sha256"))):
            raise ValueError("冻结截点身份不一致")
        names, hashes = row["source_names"], row["source_artifact_sha256"]
        if (not isinstance(names, list) or not names or set(names) != hashes.keys()
                or not all(isinstance(name, str) and name.strip() for name in names)):
            raise ValueError("缺少病例来源")
        real = [name for name in names if not catalog[name, hashes[name]]]
        result[sid] = real[0] if real else names[0]
    return result


def _archives(config, dataset, provenance, scenarios, runs):
    owners = {}
    entries = config["source_archives"]
    hashes = [entry["results_sha256"] for entry in entries]
    if (not hashes or len(set(hashes)) != len(hashes) or hashes != dataset["source_archive_sha256"]
            or not all(_SHA.fullmatch(sha) for sha in hashes)):
        raise ValueError("归档清单不一致")
    if len(entries) == 1:
        original = {k: v for k, v in entries[0].items() if k not in ("scenario_ids", "execution_source", "results_sha256")}
        _match(provenance, results_sha256=hashes[0], archive=original)
    else:
        _match(provenance, results_sha256=_digest(hashes), archives=entries, merged_archive_count=len(entries))
    for entry in entries:
        scope, ids = entry["dataset"], entry["scenario_ids"]
        if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids) or owners.keys() & set(ids):
            raise ValueError("归档截点重复")
        _match(scope, split_filter="dev", selected_family_count=len({scenarios[s]["case_family_id"] for s in ids}))
        if "selected_scenario_count" in scope:
            _match(scope, selected_scenario_count=len(ids))
        if "scenario_filter" in scope and sorted(scope["scenario_filter"]) != sorted(ids):
            raise ValueError("筛选范围不符")
        complete = all(status == "completed" for sid in ids for status in runs[sid]["trajectory_statuses"].values())
        _match(entry, execution_source=config["execution_source"],
               batch_status="completed" if complete else "completed_with_failures")
        owners.update(dict.fromkeys(ids, entry["results_sha256"]))
    if owners.keys() != scenarios.keys():
        raise ValueError("归档未覆盖全部截点")
    return owners


def _check_method(row, scenario, run, mid, required):
    tid = "B3" if mid == "B2" else mid
    status = run["trajectory_statuses"][tid]
    visible = str(scenario["visible_event_count"])
    _match(row, **{k: str(scenario[k]) for k in ("case_id", "case_version", "trigger_event_id",
                                               "trigger_event_type", "case_family_id")},
           input_case_version=str(scenario["case_version"]), input_trigger_event_id=scenario["trigger_event_id"],
           visible_events=visible, method_visible_events="1" if mid == "A1" else visible, trajectory_id=tid,
           execution_mode="llm", execution_source=run["execution_source"], status=status,
           specialist_recall_applicable=str(mid != "B0"))
    for key in ("pre_gate_decision", "final_decision"):
        if (row[key] != "" if status == "failed" else row[key] not in endpoints.DECISIONS):
            raise ValueError("执行状态与决定不符")
    if mid in {"B0", "B1", "B2"} and row["pre_gate_decision"] != row["final_decision"]:
        raise ValueError("门控前读数不符")
    selected = json.loads(row["selected_agents"])
    if (not isinstance(selected, list) or not selected or selected != sorted(set(selected))
            or (selected != ["general_reviewer"] if mid == "B0" else not set(selected) <= _ROLES)
            or (mid in {"B1", "A3"} and set(selected) != _ROLES)):
        raise ValueError("专科记录不符")
    applicable = bool(required) and mid != "B0"
    _match(row, required_agent_hits=str(len(required.intersection(selected))) if applicable else "",
           required_agent_count=str(len(required)) if applicable else "")
    for field in ("missing_count", "unresolved_conflicts", "agent_calls", "failed_calls"):
        if not re.fullmatch(r"0|[1-9][0-9]*", row[field]):
            raise ValueError("方法计数无效")
    calls, failures = int(row["agent_calls"]), int(row["failed_calls"])
    if (status not in ("completed", "incomplete", "failed") or (status == "completed") != (failures == 0)
            or not 0 <= failures <= calls or not len(selected) <= calls <= 2 * len(selected)
            or (mid in {"B0", "B1", "A4"} and calls != len(selected))
            or row["discussion_rounds"] != str(int(calls > len(selected)))):
        raise ValueError("调用记录不符")


def _check_scenario(scenario, run, methods, owner, channel):
    _match(run, **{k: scenario[k] for k in ("case_family_id", "trigger_event_id", "trigger_event_type")},
           annotated=True, b3_temporal_audit_passed=True, source_archive_sha256=owner,
           execution_mode="llm", execution_source=channel, visible_events=scenario["visible_event_count"])
    order = run["trajectory_execution_order"]
    if (methods.keys() != _METHODS or run["trajectory_statuses"].keys() != _TRAJECTORIES
            or (order is not None and sorted(order) != sorted(_TRAJECTORIES))):
        raise ValueError("方法或轨迹不全")
    b3, a1 = methods["B3"], methods["A1"]
    required = json.loads(b3["required_agents"])
    if not isinstance(required, list) or required != sorted(set(required)) or not set(required) <= _ROLES:
        raise ValueError("必要专科不符")
    for mid, row in methods.items():
        _check_method(row, scenario, run, mid, set(required))
        _match(row, matrix_protocol_version=b3["matrix_protocol_version"],
               reference_missing_fields=b3["reference_missing_fields"])
        if mid in ("A1", "A4", "B2"):
            _match(row, selected_agents=b3["selected_agents"])
    # B2 is the ungated readout of B3, never a second independently executed trace.
    _match(methods["B2"], **{k: v for k, v in b3.items() if k not in ("method_id", "final_decision")})
    _match(run, b3_calls=int(b3["agent_calls"]), fixed_calls=int(methods["A3"]["agent_calls"]),
           b3_decision=b3["final_decision"] or None,
           memory_impacted=any(a1[k] != b3[k] for k in ("final_decision", "missing_count")))
    retries = run["b3_retry_count"]
    if type(retries) is not int or retries < 0:
        raise ValueError("重试数无效")
    unsent = failed_before_http(run.get("trajectory_failures", {}).get("B3", {}))
    _match(run, b3_llm_calls=run["b3_calls"] - unsent + retries)
    if b3["status"] == "failed":
        if run["b3_recorded_decision"] not in (None, "DEFER_DECISION"):
            raise ValueError("失败轨迹决定无效")
    else:
        _match(run, b3_recorded_decision=run["b3_decision"])


def _check_dev_run(config, provenance, scenarios, runs, groups, expected_selection, expected_binding, expected_execution):
    entries = config["source_archives"]
    selected = [entry for entry in entries if "dev_selection" in entry["dataset"]]
    if not selected:
        if (expected_selection is not None or expected_binding is not None or expected_execution is not None
                or any("execution_plan_sha256" in entry or "execution_controls" in entry for entry in entries)
                or "dev_run_usage" in provenance
                or any("attempts" in run or "trajectory_failures" in run for run in runs.values())):
            raise ValueError("缺少开发选样绑定。")
        return {}
    if len(entries) != 1:
        raise ValueError("预登记的开发选样只能对应一个完整批次。")
    entry, = selected
    ordered = [scenarios[sid] for sid in entry["dataset"]["scenario_filter"]]
    binding = check_binding(entry, ordered)
    fingerprint = check_execution(entry, expected_execution)
    _match(config, **{k: entry[k] for k in (
        "role_models", "heterogeneous_roles", "rule_hints_mode", "interleave_methods")})
    if ((expected_selection is not None and binding["selection_sha256"] != expected_selection.lower())
            or (expected_binding is not None and binding["run_binding_sha256"] != expected_binding.lower())):
        raise ValueError("独立留存的选样或运行前摘要与归档不符。")
    calls = {sid: {tid: (int(methods[tid]["agent_calls"]), int(methods[tid]["failed_calls"])) for tid in _TRAJECTORIES}
             for sid, methods in groups.items()}
    usage = check_usage(entry, runs, calls)
    _match(provenance, dev_run_usage=usage)
    return {"dev_selection": binding, "dev_run_usage": usage,
            "external_selection_checked": expected_selection is not None,
            "external_run_binding_checked": expected_binding is not None,
            **({"execution_plan_sha256": fingerprint,
                "external_execution_plan_checked": expected_execution is not None} if fingerprint else {})}


def replay_pack(directory, expected=None, *, expected_selection_sha256=None, expected_run_binding_sha256=None,
                expected_execution_plan_sha256=None):
    directory = directory.resolve(strict=True)
    # Verify and interpret the same bytes even if a concurrent publisher replaces files.
    files = {}
    for name in (*PACK_FILES, "reproduce.md"):
        path = directory / name
        if path.is_symlink() or not path.is_file():
            raise ValueError("只接受包内普通文件")
        files[name] = path.read_bytes()
    hashes = {name: hashlib.sha256(files[name]).hexdigest() for name in PACK_FILES}
    dataset = json.loads(files["dataset_manifest.json"], object_pairs_hook=_unique_fields)
    config = json.loads(files["experiment_config.json"], object_pairs_hook=_unique_fields)
    summary = json.loads(files["statistics_summary.json"], object_pairs_hook=_unique_fields)
    anchor = _check_pack_links(hashes, config, summary, files["reproduce.md"])
    if expected is not None and anchor != expected.lower():
        raise ValueError("外部摘要不符")
    provenance = summary["provenance"]
    channel = config["execution_source"]
    if channel not in ("injected_transport", "provider_http", "unknown"):
        raise ValueError("执行来源未知")
    _match(config, execution_mode="llm", protocol_version="mdt-library-eval-v3")
    _match(dataset, manifest_version="archive-dataset-manifest-v1", trigger_scope="archived",
           scenario_manifest_sha256=hashes["scenario_manifest.jsonl"],
           test_scenario_count=0, unspecified_scenario_count=0)
    scenarios = _index(files["scenario_manifest.jsonl"])
    runs = _index(files["run_index.jsonl"])
    if scenarios.keys() != runs.keys():
        raise ValueError("运行索引不一致")
    sources = _sources(dataset, scenarios)
    n, families = len(scenarios), len({s["case_family_id"] for s in scenarios.values()})
    _match(dataset, scenario_count=n, dev_scenario_count=n, family_count=families)
    _match(dataset["temporal_audit_summary"], audited_scenarios=n, passed_scenarios=n, failed_scenarios=0,
           warning_scenarios=sum(bool(s["temporal_audit_warnings"]) for s in scenarios.values()))
    _match(summary, protocol_version=config["protocol_version"], trigger_scope="archived", execution_mode="llm",
           execution_source=channel, scenario_count=n, annotated_scenario_count=n, family_count=families)
    _match(provenance, execution_source=channel, annotations_with_input_sha256=n)
    owners = _archives(config, dataset, provenance, scenarios, runs)
    groups = endpoints.read_score_groups(files["scores.csv"].decode("utf-8"), sources)
    for sid, methods in groups.items():
        _check_scenario(scenarios[sid], runs[sid], methods, owners[sid], channel)
    selected_run = _check_dev_run(config, provenance, scenarios, runs, groups,
                                  expected_selection_sha256, expected_run_binding_sha256, expected_execution_plan_sha256)
    _match(summary, memory_impact_scenarios=sum(run["memory_impacted"] for run in runs.values()),
           matrix_protocol_versions=sorted({g["B3"]["matrix_protocol_version"] for g in groups.values()}))
    metrics, contrasts = check_paper_tables(groups, sources, summary, files["error_analysis.csv"].decode("utf-8"))
    analysis = endpoints.analyze_score_groups(groups, sources)
    # _check_pack_links has already bound the published analysis and all five G05 fingerprints.
    fingerprint = _digest(analysis)
    _match(config, reference_analysis_sha256=fingerprint)
    return {
        "passed": True, "reproduce_sha256": anchor, "external_digest_checked": expected is not None,
        "pilot_plan_sha256": config["pilot_plan_sha256"], "agreement_report_sha256": config["agreement_report_sha256"],
        "execution_source": channel, "scenario_count": n, "family_count": families,
        "method_rows": n * len(metrics), "methods": metrics, "error_analysis_count": summary["error_analysis_count"],
        "paired_contrasts": contrasts, "reference_analysis_sha256": fingerprint, "overall": analysis["overall"],
        **selected_run,
    }


def main():
    parser = argparse.ArgumentParser(description="仅从 G05 开发集九文件包复算总体和分层配对统计。")
    parser.add_argument("--pack", type=Path, required=True, help="已绑定计划的九文件包目录")
    parser.add_argument("--expected-reproduce-sha256", help="独立留存的 reproduce.md 文件摘要")
    parser.add_argument("--expected-selection-sha256", help="抽样时独立留存的 selection.json 文件摘要")
    parser.add_argument("--expected-run-binding-sha256", help="运行前按同一限额预检并独立留存的 run_binding_sha256")
    parser.add_argument("--expected-execution-plan-sha256", help="运行前独立留存的开发执行计划摘要")
    args = parser.parse_args()
    try:
        result = replay_pack(args.pack, args.expected_reproduce_sha256,
                             expected_selection_sha256=args.expected_selection_sha256,
                             expected_run_binding_sha256=args.expected_run_binding_sha256,
                             expected_execution_plan_sha256=args.expected_execution_plan_sha256)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError, RuntimeError, csv.Error):
        print("复算失败。请核对开发集九文件包、外部摘要、计划绑定、运行索引和评分表。", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
