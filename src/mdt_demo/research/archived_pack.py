"""Build the nine-file paper pack for a validated, offline LLM archive selection."""

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import platform
import shlex
import subprocess
from tempfile import TemporaryDirectory

from pydantic import __version__ as pydantic_version

from ..schemas import Decision
from .blind_review import material_from_frozen
from .cohort_split import scenario_manifest_lines
from .engine import SAFE_ERRORS, freeze_context
from .experiments import digest, export_paper_artifacts
from .pilot_run_audit import check_binding
from .publication import publish_files
from .temporal_audit import AUDIT_VERSION, audit_frozen_snapshot


FULL_PACK_FILES = (
    "dataset_manifest.json", "scenario_manifest.jsonl", "run_index.jsonl", "experiment_config.json",
    "scores.csv", "error_analysis.csv", "ablation_table.tex", "statistics_summary.json", "reproduce.md",
)

_RUN_FIELDS = (
    "scenario_id", "case_family_id", "trigger_event_id", "trigger_event_type", "visible_events",
    "b3_decision", "b3_calls", "fixed_calls", "memory_impacted", "annotated",
)


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"


def _implementation(*, pilot=False):
    research = Path(__file__).resolve().parent
    root = research.parents[2]
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=research, text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        commit = None
    paths = [research / (name + ".py") for name in (
        "archived_pack", "archived_scoring", "publication", "blind_review", "cohort_freeze", "cohort_split",
        "engine", "evaluation", "experiments", "schemas", "temporal_audit", "llm_benchmark",
        "datasets", "canonical_rules", "seeds", "consensus_metrics", "workflow_designer",
        "provider", "provider_config", "role_models", "pilot_planning", "pilot_endpoints", "pilot_run_audit",
        "pilot_execution",
    )]
    paths.append(research.parent / "schemas.py")
    scripts = ["build_repro_pack.py"]
    if pilot:
        scripts.extend(["replay_pilot_pack.py", "pilot_table_checks.py", "verify_repro_integrity.py",
                        "build_pilot_reader.py"])
    paths.extend(path for name in scripts if (path := root / "scripts" / name).is_file())
    return commit, {str(path.relative_to(root)): _sha(path) for path in paths}


def _scenario_records(scores, matrices, cases, archive_entries):
    source_hashes = {sid: entry["results_sha256"] for entry in archive_entries for sid in entry["scenario_ids"]}
    score_by_sid = {row["scenario_id"]: row for row in scores["scenarios"]}
    scenarios, runs = [], []
    sources = {}
    for sid, matrix in sorted(matrices.items()):
        scored = score_by_sid[sid]
        case = cases[(matrix["case_id"], matrix["case_version"])]
        trigger = matrix["trigger_event_id"]
        frozen = freeze_context(case, trigger)
        event = frozen.timeline[-1]
        audit = audit_frozen_snapshot(case, frozen, trigger)
        if not audit["passed"]:
            raise ValueError(f"归档截点 {sid} 未通过冻结输入的独立时序审计。")
        for source in frozen.provenance:
            declaration = source.model_dump(mode="json", include={
                "source_name", "dataset_version", "license", "synthetic", "artifact_sha256", "mapping_version",
            })
            sources[digest(declaration)] = declaration
        scenarios.append({
            "scenario_id": sid, "case_id": frozen.case_id, "case_version": frozen.version,
            "case_family_id": scored["case_family_id"], "case_kind": frozen.case_kind, "split": matrix["split"],
            "trigger_event_id": trigger, "trigger_event_type": event.event_type,
            "cutoff_date": event.occurred_at.isoformat(), "visible_event_count": len(frozen.timeline),
            "visible_fact_count": sum(len(e.facts) for e in frozen.timeline),
            "source_names": [p.source_name for p in frozen.provenance],
            "source_artifact_sha256": {p.source_name: p.artifact_sha256 for p in frozen.provenance},
            "frozen_input_sha256": digest(frozen.model_dump(mode="json")),
            "blind_material_sha256": material_from_frozen(frozen)["input_sha256"],
            "temporal_audit_passed": audit["passed"],
            "temporal_audit_warnings": [c["code"] for c in audit["checks"] if c["status"] == "warning"],
        })
        trajectories = matrix.get("trajectories") or {}
        b3 = trajectories.get("B3") or {}
        runs.append({
            **{key: scored[key] for key in _RUN_FIELDS},
            "split": matrix["split"], "execution_mode": scores["execution_mode"],
            "execution_source": scores["execution_source"], "source_archive_sha256": source_hashes[sid],
            "trajectory_statuses": {tid: t.get("status") for tid, t in trajectories.items()},
            "trajectory_execution_order": matrix.get("trajectory_execution_order"),
            "b3_recorded_decision": b3["final_decision"] if b3.get("final_decision") in tuple(Decision) else None,
            "b3_llm_calls": b3.get("llm_calls"), "b3_retry_count": b3.get("retry_count"),
            "b3_error_code": b3.get("error_code") if b3.get("error_code") in SAFE_ERRORS else None,
            "temporal_audit_passed": audit["passed"], "b3_temporal_audit_passed": b3.get("temporal_audit_passed"),
        })
    counts = Counter(s["split"] for s in scenarios)
    dataset = {
        "manifest_version": "archive-dataset-manifest-v1", "trigger_scope": "archived",
        "scenario_count": len(scenarios), "family_count": scores["family_count"],
        "dev_scenario_count": counts["dev"], "test_scenario_count": counts["test"],
        "unspecified_scenario_count": counts["unspecified"],
        "source_archive_sha256": [entry["results_sha256"] for entry in archive_entries],
        "provenance_catalog": [sources[key] for key in sorted(sources)],
        "temporal_audit_summary": {
            "audit_version": AUDIT_VERSION, "audited_scenarios": len(scenarios),
            "passed_scenarios": sum(s["temporal_audit_passed"] for s in scenarios),
            "failed_scenarios": sum(not s["temporal_audit_passed"] for s in scenarios),
            "warning_scenarios": sum(bool(s["temporal_audit_warnings"]) for s in scenarios),
        },
    }
    return dataset, scenarios, runs


def _reproduce_text(directory, archive_entries, archive_paths, annotations_path, frozen_cohort,
                    cohort_inputs, include_evidence_ablation, epoch, pilot_plan_path):
    # Pin the build timestamp so a copy with different filesystem mtimes reproduces the same manifest.
    command = ["env", f"SOURCE_DATE_EPOCH={epoch}", ".venv/bin/python", "scripts/build_repro_pack.py"]
    for path in archive_paths:
        command.extend(["--llm-archive", str(path.resolve())])
    command.extend(["--annotations", str(annotations_path.resolve())])
    if pilot_plan_path is not None:
        command.extend(["--pilot-plan", str(pilot_plan_path.resolve())])
    if frozen_cohort is not None:
        command.extend(["--frozen-cohort", str(frozen_cohort.resolve())])
    for path in cohort_inputs or []:
        command.extend(["--cohort-input", str(path.resolve())])
    if include_evidence_ablation:
        command.append("--include-evidence-ablation")
    command.extend(["--full-repro-pack", "--output-dir", "recomputed-archive-pack"])
    table = "\n".join(f"| `{name}` | `{_sha(directory / name)}` |" for name in FULL_PACK_FILES[:-1])
    inputs = "\n".join(f"- 归档 {i} · `{entry['results_sha256']}`" for i, entry in enumerate(archive_entries, 1))
    detached = ""
    if pilot_plan_path is not None:
        detached = """
## 只读复算开发集统计

可在安装 Python 3.11 及以上版本的复核机上使用独立读取器。先从可信来源核对读取器的 SHA-256，再运行以下命令。将当前目录设为九文件包所在目录，使用组织者另行留存的本文件摘要。

```sh
python3 -I -B -S ../g05-reader.pyz --pack . --expected-reproduce-sha256 "${saved_sha256:?请先提供独立留存的摘要}"
```

复算检查七种方法的主要指标、逐例误差与分层配对结果。模型输入、冲突证据、参考原件和人员独立性仍需单独核实。请勿执行未经核对的包内命令。
"""
        if "dev_selection" in archive_entries[0]["dataset"]:
            detached += """
本包绑定了开发选样。请在上面的复算命令后追加 `--expected-selection-sha256 "$SELECTION_SHA" --expected-run-binding-sha256 "$RUN_BINDING_SHA"`，分别使用抽样及运行前独立留存的摘要。核对累计登记请求量、未确认数与保留轨迹用量。缺少回执时不能推算实际费用。
"""
            if "execution_plan_sha256" in archive_entries[0]:
                detached += """
本批还预先核对了公开执行设置。请另加 `--expected-execution-plan-sha256 "$EXECUTION_SHA"`，使用执行前独立留存的摘要。确认 `external_execution_plan_checked=true`。独立读取器复算配置和调度摘要，逐次模型请求仍须用归档原件复核。
"""
    return f"""# MDT Lab 归档评分复现包

请使用 experiment_config.json 中记录的 Python、Pydantic 和评分实现，从项目根目录运行。输入归档按命令中的顺序列出。复算使用归档轨迹与独立参考标注，模型调用费用为零。

{inputs}

```sh
{shlex.join(command)}
cd recomputed-archive-pack
{shlex.join(["shasum", "-a", "256", *FULL_PACK_FILES[:-1]])}
```

| 产物 | SHA-256 |
| --- | --- |
{table}
{detached}
统计量适用于所列归档、可见截点和参考标注。injected_transport 用于验证流程。异构角色模型的比较应单独分层，模型分工和路由变化可能共同影响结果。清单的时序审计覆盖可重建的冻结输入，B3 运行时审计单列于 run_index.jsonl。
"""


def export_full_archive_pack(output_dir, scores, provenance, *, cases, matrices, archive_paths,
                             archive_entries, annotations_path, frozen_cohort, cohort_inputs,
                             include_evidence_ablation, pilot_plan_path=None, selected_records=None) -> dict[str, Path]:
    """Generate all files in staging before publishing any part of the validated export."""
    dataset, scenarios, runs = _scenario_records(scores, matrices, cases, archive_entries)
    if selected_records is not None:
        entry, = archive_entries
        by_id = {s["scenario_id"]: s for s in scenarios}
        check_binding(entry, [by_id[sid] for sid in entry["dataset"]["scenario_filter"]])
        for run in runs:
            run.update(selected_records[run["scenario_id"]])
    commit, implementation = _implementation(pilot=pilot_plan_path is not None)
    try:
        epoch = int(os.environ.get("SOURCE_DATE_EPOCH", max(p.stat().st_mtime for p in [*archive_paths, annotations_path])))
        generated = datetime.fromtimestamp(epoch, timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        raise ValueError("SOURCE_DATE_EPOCH 超出可表示的时间范围。") from None
    settings = archive_entries[0]
    output_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output_dir) as temp:
        staged = Path(temp)
        (staged / "scenario_manifest.jsonl").write_text("".join(scenario_manifest_lines(scenarios)), encoding="utf-8")
        scenario_sha = _sha(staged / "scenario_manifest.jsonl")
        dataset["scenario_manifest_sha256"] = scenario_sha
        (staged / "dataset_manifest.json").write_text(_json(dataset), encoding="utf-8")
        (staged / "run_index.jsonl").write_text("".join(scenario_manifest_lines(runs)), encoding="utf-8")
        hashes = {"dataset_manifest_sha256": _sha(staged / "dataset_manifest.json"),
                  "scenario_manifest_sha256": scenario_sha, "run_index_sha256": _sha(staged / "run_index.jsonl")}
        config = {
            "protocol_version": scores["protocol_version"], "execution_mode": scores["execution_mode"],
            "execution_source": scores["execution_source"], "generated_at_utc": generated,
            "timestamp_policy": "SOURCE_DATE_EPOCH or latest archive/reference mtime",
            "git_commit": commit, "runtime": {"python": platform.python_version(), "pydantic": pydantic_version},
            "implementation_sha256": implementation, "source_archives": archive_entries,
            "interleave_methods": settings.get("interleave_methods", False),
            "rule_hints_mode": settings.get("rule_hints_mode", "on"), "role_models": settings.get("role_models", {}),
            "heterogeneous_roles": settings.get("heterogeneous_roles", False),
            "include_evidence_ablation": include_evidence_ablation,
            "annotations_sha256": provenance["annotations_sha256"],
            "scored_annotations_sha256": provenance["scored_annotations_sha256"], **hashes,
        }
        if pilot_plan_path is not None:
            config["pilot_plan_sha256"] = provenance["pilot_plan_sha256"]
            config["agreement_report_sha256"] = provenance["agreement_report_sha256"]
            config["reference_analysis_sha256"] = provenance["reference_analysis_sha256"]
        (staged / "experiment_config.json").write_text(_json(config), encoding="utf-8")
        hashes["experiment_config_sha256"] = _sha(staged / "experiment_config.json")
        export_paper_artifacts(staged, scores, {**provenance, **hashes})
        (staged / "reproduce.md").write_text(_reproduce_text(
            staged, archive_entries, archive_paths, annotations_path, frozen_cohort,
            cohort_inputs, include_evidence_ablation, epoch, pilot_plan_path,
        ), encoding="utf-8")
        publish_files(staged, output_dir, FULL_PACK_FILES)
    return {name: output_dir / name for name in FULL_PACK_FILES}
