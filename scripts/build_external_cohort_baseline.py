"""Freeze checksum-pinned external NSCLC cohorts and run dev-only 8-method Mock baselines."""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from mdt_demo.research.cohort_freeze import (
    inside_frozen_cohort,
    manifest_files,
    prepare_cohort,
    publish_cohort,
    replay_frozen_split,
)
from mdt_demo.research.dataset_metadata import DatasetBatch
from mdt_demo.research.datasets import map_catalog_collection
from mdt_demo.research.evaluation import METHOD_ORDER, evaluate_library
from scripts.export_blind_tasks import export_blind_tasks

COHORT_SPECS: dict[str, tuple[str, str]] = {
    "tcia_nsclc": ("nsclc-radiogenomics-v4", "tcia_nsclc_csv"),
    "tcga_luad": ("tcga-luad-pancan-2018", "tcga_cbioportal_tsv"),
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_sha256sums(directory: Path, rel_paths: list[Path]) -> None:
    lines = []
    for rel in rel_paths:
        digest = _sha256_bytes((directory / rel).read_bytes())
        lines.append(f"{digest}  {rel.as_posix()}\n")
    (directory / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")


def build_external_cohort_baseline(
    cohort_key: str,
    *,
    cohort_dir: Path,
    exp_dir: Path,
    cache_dir: Path = ROOT / "data/raw/external",
    datasets_json: Path = ROOT / "data/public_cohorts/datasets.json",
    dev_ratio: float = 0.30,
    split_seed: int = 2026,
) -> dict:
    if cohort_key not in COHORT_SPECS:
        raise ValueError(f"不支持的外部队列：{cohort_key}")
    if inside_frozen_cohort(exp_dir):
        raise ValueError("实验结果目录不能位于冻结队列目录内。")
    dataset_id, source_key = COHORT_SPECS[cohort_key]
    releases = DatasetBatch.model_validate_json(datasets_json.read_bytes()).datasets
    dataset = next((d for d in releases if d.dataset_id == dataset_id), None)
    if dataset is None or not dataset.files:
        raise ValueError(f"发布清单中未找到数据集 {dataset_id}。")
    entry = dataset.files[0]
    raw_path = cache_dir / entry.filename
    if not raw_path.is_file():
        raise FileNotFoundError(f"本地缺少已校验原始文件：{raw_path}")
    raw = raw_path.read_bytes()
    if len(raw) != entry.byte_size or _sha256_bytes(raw) != entry.sha256:
        raise ValueError(f"{entry.filename} 未通过官方发布清单字节数与 SHA-256 校验。")

    prepared = map_catalog_collection(source_key, raw)
    mapped_cases = sorted(prepared.cases, key=lambda item: item["case_id"])
    if not mapped_cases:
        raise ValueError(f"{cohort_key} 映射后有效病例数为 0。")

    inputs_dir = cohort_dir / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    input_paths: list[Path] = []
    source_specs = []
    for idx in range(0, len(mapped_cases), 50):
        chunk = mapped_cases[idx : idx + 50]
        part_path = inputs_dir / f"{cohort_key}_part_{idx // 50 + 1:02d}.json"
        part_bytes = (
            json.dumps({"cases": chunk}, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode("utf-8")
        part_path.write_bytes(part_bytes)
        input_paths.append(part_path)
        source_specs.append(("research_json", part_path, len(chunk)))

    cases, manifest, rows = prepare_cohort(
        source_specs,
        trigger_scope="all",
        dev_ratio=dev_ratio,
        seed=split_seed,
    )
    split = manifest["split"]
    if split["cross_split_family_overlap"] != 0:
        raise ValueError("检测到跨划分病例族重叠。")
    if manifest["temporal_audit_summary"]["failed_scenarios"] != 0:
        raise ValueError("冻结时序审计存在越界截点。")

    frozen_dir = cohort_dir / "frozen_cohort"
    publish_cohort(frozen_dir, manifest_files(manifest, rows))

    # Export ONLY dev split blind-review materials (strictly 0 test scenarios)
    blind_dir = cohort_dir / "blind_review"
    dev_tasks_path = blind_dir / "dev_tasks.jsonl"
    blank_a_path = blind_dir / "annotator_A_blank.csv"
    blank_b_path = blind_dir / "annotator_B_blank.csv"
    dev_exported = export_blind_tasks(
        frozen_dir,
        input_paths,
        "dev",
        dev_tasks_path,
        blank_csvs=[blank_a_path, blank_b_path],
    )

    audit_dir = cohort_dir / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    dev_rows = [r for r in rows if r["split"] == "dev"]
    test_rows = [r for r in rows if r["split"] == "test"]
    audit_payload = {
        "cohort_key": cohort_key,
        "dataset_id": dataset.dataset_id,
        "dataset_name": dataset.name,
        "source_file": entry.filename,
        "source_byte_size": entry.byte_size,
        "source_sha256": entry.sha256,
        "mapping_summary": {
            "case_count": prepared.summary["case_count"],
            "event_count": prepared.summary["event_count"],
            "unplaced_count": prepared.summary["unplaced_count"],
            "rejected_count": prepared.summary["rejected_count"],
            "warnings": prepared.summary["warnings"],
        },
        "split_summary": {
            "family_count": manifest["family_count"],
            "scenario_count": manifest["scenario_count"],
            "dev_families": split["dev_family_count"],
            "dev_scenarios": len(dev_rows),
            "test_families": split["test_family_count"],
            "test_scenarios": len(test_rows),
            "cross_split_family_overlap": split["cross_split_family_overlap"],
            "temporal_audit_passed": manifest["temporal_audit_summary"]["passed_scenarios"],
            "temporal_audit_failed": manifest["temporal_audit_summary"]["failed_scenarios"],
            "dev_blind_tasks_exported": dev_exported,
            "test_blind_tasks_exported": 0,
        },
    }
    audit_path = audit_dir / "cohort_audit.json"
    audit_path.write_text(json.dumps(audit_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    cohort_readme = cohort_dir / "README.md"
    cohort_readme.write_text(
        "\n".join([
            f"# {dataset.name} 冻结与开发集盲标材料 (`{cohort_key}`)",
            "",
            f"- **来源校验**：`{entry.filename}`（{entry.byte_size} B，SHA-256 `{entry.sha256}`）",
            f"- **纳入与排除**：纳入 `{prepared.summary['case_count']}` 例（`{prepared.summary['event_count']}` 条事件、`{prepared.summary['unplaced_count']}` 组未定位资料已隔离），排除 `{prepared.summary['rejected_count']}` 例。",
            f"- **分层划分**：`dev` `{split['dev_family_count']}` 病例族 / `{len(dev_rows)}` 截点；`test` 严格留出 `{split['test_family_count']}` 病例族 / `{len(test_rows)}` 截点（跨集重叠 `0`，时序审计越界 `0`）。",
            "- **盲标范围**：`blind_review/` 仅含 `dev` 划分任务与空白表，未导出任何 `test` 留出截点。",
            "",
            "```sh",
            f"(cd {cohort_dir} && shasum -a 256 -c SHA256SUMS)",
            "```",
            "",
        ]),
        encoding="utf-8",
    )

    cohort_files_for_sum = [
        *[p.relative_to(cohort_dir) for p in input_paths],
        Path("frozen_cohort/dataset_manifest.json"),
        Path("frozen_cohort/scenario_manifest.jsonl"),
        Path("frozen_cohort/SHA256SUMS"),
        Path("blind_review/dev_tasks.jsonl"),
        Path("blind_review/annotator_A_blank.csv"),
        Path("blind_review/annotator_B_blank.csv"),
        Path("audit/cohort_audit.json"),
        Path("README.md"),
    ]
    _write_sha256sums(cohort_dir, cohort_files_for_sum)

    # Run deterministic 8-method Mock baseline strictly on dev split
    dev_cases, _, replay_dev_rows = replay_frozen_split(frozen_dir, input_paths, "dev")
    if [r["scenario_id"] for r in replay_dev_rows] != [r["scenario_id"] for r in dev_rows]:
        raise ValueError("开发集回放截点与冻结清单不一致。")
    dev_manifest = {r["scenario_id"]: r for r in replay_dev_rows}
    dev_roster = {c.case_id: split["case_to_family"][c.case_id] for c in dev_cases}
    result = evaluate_library(dev_cases, trigger_scope="all", annotations={}, case_family_map=dev_roster)

    exp_dir.mkdir(parents=True, exist_ok=True)
    reader = csv.DictReader(io.StringIO(result["scores_csv"]))
    extra_fields = ["frozen_input_sha256", "blind_material_sha256"]
    csv_buf = io.StringIO(newline="")
    writer = csv.DictWriter(csv_buf, fieldnames=[*reader.fieldnames, *extra_fields], lineterminator="\n")
    writer.writeheader()
    seen_pairs = set()
    for row in reader:
        sid, mid = row["scenario_id"], row["method_id"]
        if mid not in METHOD_ORDER or (sid, mid) in seen_pairs:
            raise ValueError(f"异常方法记录：{sid}/{mid}")
        seen_pairs.add((sid, mid))
        ref = dev_manifest[sid]
        writer.writerow({**row, "frozen_input_sha256": ref["frozen_input_sha256"], "blind_material_sha256": ref["blind_material_sha256"]})

    paired_csv_path = exp_dir / "paired_results.csv"
    paired_csv_path.write_text(csv_buf.getvalue(), encoding="utf-8", newline="\n")

    method_keys = [
        "method_id", "name", "scenario_count", "status_counts", "total_calls",
        "avg_calls", "call_saving_vs_fixed_pct", "avg_discussion_rounds",
        "decisions", "gate_interceptions",
    ]
    summary_payload = {
        "cohort": cohort_key,
        "dataset_id": dataset.dataset_id,
        "split": "dev",
        "family_count": result["family_count"],
        "scenario_count": result["scenario_count"],
        "method_rows": len(seen_pairs),
        "test_scenarios_evaluated": 0,
        "execution_mode": result["execution_mode"],
        "execution_source": result["execution_source"],
        "protocol_version": result["protocol_version"],
        "matrix_protocol_versions": result["matrix_protocol_versions"],
        "independent_annotations": result["annotated_scenario_count"],
        "memory_impact_scenarios": result["memory_impact_scenarios"],
        "source_sha256": {
            "raw_source": entry.sha256,
            "dataset_manifest": _sha256_bytes((frozen_dir / "dataset_manifest.json").read_bytes()),
            "scenario_manifest": _sha256_bytes((frozen_dir / "scenario_manifest.jsonl").read_bytes()),
            "dev_tasks": _sha256_bytes(dev_tasks_path.read_bytes()),
        },
        "methods": [{k: m[k] for k in method_keys} for m in result["methods"]],
    }
    summary_path = exp_dir / "summary.json"
    summary_path.write_text(json.dumps(summary_payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    b3 = next(m for m in summary_payload["methods"] if m["method_id"] == "B3")
    a3 = next(m for m in summary_payload["methods"] if m["method_id"] == "A3")
    exp_readme = exp_dir / "README.md"
    exp_readme.write_text(
        "\n".join([
            f"# {dataset.name} 开发集八组配对 Mock 基线 (`{cohort_key}`)",
            "",
            f"- **执行范围**：仅 `dev` 划分（`{result['family_count']}` 病例族 / `{result['scenario_count']}` 截点 / `{len(seen_pairs)}` 方法记录；`test_scenarios_evaluated = 0`；真实模型请求 `0` 次）。",
            f"- **路由对比**：`B3` 总调用 `{b3['total_calls']}`（均值 `{b3['avg_calls']}`） vs `A3` 固定全员 `{a3['total_calls']}`（均值 `{a3['avg_calls']}`），节省 `{b3['call_saving_vs_fixed_pct']}%`。",
            f"- **A2 语义补齐**：`READY_FOR_REVIEW={next(m for m in summary_payload['methods'] if m['method_id']=='A2')['decisions'].get('READY_FOR_REVIEW', 0)}` · `NEED_MORE_INFORMATION={next(m for m in summary_payload['methods'] if m['method_id']=='A2')['decisions'].get('NEED_MORE_INFORMATION', 0)}`。",
            f"- **纵向记忆影响截点**：`{result['memory_impact_scenarios']} / {result['scenario_count']}`。",
            "",
            "```sh",
            f"(cd {exp_dir} && shasum -a 256 -c SHA256SUMS)",
            "```",
            "",
        ]),
        encoding="utf-8",
    )
    _write_sha256sums(exp_dir, [Path("paired_results.csv"), Path("summary.json"), Path("README.md")])
    return summary_payload


def main() -> int:
    parser = argparse.ArgumentParser(description="冻结已校验外部公开队列并运行 dev-only 八组 Mock 基线。")
    parser.add_argument("--cohort", choices=sorted(COHORT_SPECS), required=True)
    parser.add_argument("--cohort-dir", type=Path, required=True)
    parser.add_argument("--exp-dir", type=Path, required=True)
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data/raw/external")
    parser.add_argument("--datasets-json", type=Path, default=ROOT / "data/public_cohorts/datasets.json")
    args = parser.parse_args()

    try:
        summary = build_external_cohort_baseline(
            args.cohort,
            cohort_dir=args.cohort_dir,
            exp_dir=args.exp_dir,
            cache_dir=args.cache_dir,
            datasets_json=args.datasets_json,
        )
    except (OSError, ValueError) as exc:
        parser.exit(2, f"构建失败：{exc}\n")

    b3 = next(m for m in summary["methods"] if m["method_id"] == "B3")
    a3 = next(m for m in summary["methods"] if m["method_id"] == "A3")
    print(
        f"{summary['cohort']} · dev={summary['family_count']} 族/{summary['scenario_count']} 截点 · "
        f"test={summary['test_scenarios_evaluated']} · B3={b3['total_calls']} vs A3={a3['total_calls']} "
        f"(节省 {b3['call_saving_vs_fixed_pct']}%)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
