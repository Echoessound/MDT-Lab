"""Rebuild the three published development Mock baselines with no archived inputs."""

import argparse
from collections import Counter
import csv
import hashlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from mdt_demo.api_schemas import APIError
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_freeze import inside_frozen_cohort, manifest_files, prepare_cohort, select_split
from mdt_demo.research.cohort_split import scenario_manifest_lines
from scripts.build_acrin_6668_sample import build
from scripts.build_external_cohort_baseline import evaluate_dev_baseline, prepare_external_inputs


COHORTS = ("acrin_unseen", "tcia_nsclc", "tcga_luad")
CATALOG = ROOT / "data/public_cohorts/datasets.json"
PINS = ROOT / "docs/dev_baseline_sha256.json"


class ReproductionError(ValueError):
    """Safe messages only. Do not include source records or import exceptions."""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _verify(pins: dict, name: str, data: bytes) -> str:
    digest = _sha(data)
    if digest != pins.get(name):
        raise ReproductionError(f"{name} 与发布指纹不符。")
    return digest


def _acrin_inputs(cache: Path, work: Path):
    # Preserve the original 193-family assignment. The third window is excluded
    # *after* the split because it had previously been used for preflight.
    raw = {n: (cache / f"acrin_6668_set{n}.zip").read_bytes() for n in (1, 2)}
    windows = [(1, 0, 12), (1, 12, 30), (1, 42, 50), (1, 92, 50), (1, 142, 47), (2, 0, 50), (2, 50, 12)]
    specs, excluded = [], []
    seen, eligible = set(), {}
    for index, (number, offset, limit) in enumerate(windows):
        data = build(raw[number], file_set=number, skip_subjects=offset, max_cases=limit, excluded=excluded)
        cases = json.loads(data)["cases"]
        ids = {c["case_id"] for c in cases}
        if len(ids) != len(cases) or seen & ids:
            raise ValueError("ACRIN 原表窗口内或窗口间存在重复登记。")
        seen.update(ids)
        if index >= 2:
            path = work / f"window_{index}.json"
            path.write_bytes(data)
            specs.append(("research_json", path, len(ids)))
        if index >= 3:
            eligible.update(dict.fromkeys(ids, number))
    if (len(excluded), len(seen), len(eligible)) != (16, 235, 143):
        raise ValueError("ACRIN 排除、登记或历史预检后的病例数不符。")
    return specs, eligible


def _roster_digest(rows: list[dict], eligible: dict, split: dict) -> str:
    counts = Counter(r["case_id"] for r in rows)
    warnings = Counter(r["case_id"] for r in rows if "same_day_ordering_notice" in r["temporal_audit_warnings"])
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(("case_id", "case_family_id", "split", "source_file_set", "cutoffs", "same_day_warnings"))
    for cid in sorted(eligible):
        family = split["case_to_family"][cid]
        writer.writerow((cid, family, split["family_to_split"][family], eligible[cid], counts[cid], warnings[cid]))
    return _sha(buf.getvalue().encode("utf-8-sig"))


def _tasks_digest(cases, rows: list[dict]) -> str:
    by_version = {(case.case_id, case.version): case for case in cases}
    digest = hashlib.sha256()
    for row in rows:
        if row["split"] != "dev" or row["temporal_audit_passed"] is not True:
            raise ValueError("只复算通过时序审核的开发集材料。")
        case = by_version[row["case_id"], row["case_version"]]
        task = review_material(case, row["trigger_event_id"])
        if task["input_sha256"] != row["blind_material_sha256"] or task["scenario_id"] != row["scenario_id"]:
            raise ValueError("盲审材料与冻结截点不符。")
        digest.update((json.dumps(task, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n").encode())
    return digest.hexdigest()


def reproduce(cohort: str, cache: Path, pins: dict, *, compare_current: bool = False) -> tuple[dict, dict[str, bytes]]:
    with TemporaryDirectory(prefix="mdt-dev-replay-") as tmp:
        if cohort == "acrin_unseen":
            specs, eligible = _acrin_inputs(cache, Path(tmp))
        else:
            dataset, _, _, specs = prepare_external_inputs(cohort, Path(tmp), cache, CATALOG)
        cases, manifest, rows = prepare_cohort(specs, trigger_scope="all", dev_ratio=0.30, seed=2026)
    # Before scoring, prove the family assignment and every frozen input against
    # the original release. A new seed or changed source must not select a new dev set.
    hashes = {name: _verify(pins, name, raw) for name, raw in manifest_files(manifest, rows).items()}
    split = manifest["split"]
    if split["cross_split_family_overlap"] or set(split["dev_families"]) & set(split["test_families"]):
        raise ValueError("病例族跨集重叠。")
    if cohort == "acrin_unseen":
        rows = [row for row in rows if row["case_id"] in eligible]
        name = "subset_manifest.jsonl"
        hashes[name] = _verify(pins, name, "".join(scenario_manifest_lines(rows)).encode())
    dev_cases, dev_rows = select_split(cases, rows, "dev")
    tasks = _tasks_digest(dev_cases, dev_rows)
    if cohort == "acrin_unseen":
        key = "acrin_6668_increment_v1_unseen"
        # The published summary records these logical paths. No output directory is read.
        sources = {
            "outputs/acrin_6668_increment_v1/frozen_cohort/dataset_manifest.json": hashes["dataset_manifest.json"],
            f"outputs/{key}/organizer/scenario_manifest.jsonl": hashes["subset_manifest.jsonl"],
            f"outputs/{key}/organizer/case_manifest.csv": _roster_digest(rows, eligible, split),
            f"outputs/{key}/blind_review/dev_tasks.jsonl": tasks,
        }
        dataset_id = None
    else:
        key, dataset_id = cohort, dataset.dataset_id
        sources = {
            "raw_source": dataset.files[0].sha256, "dataset_manifest": hashes["dataset_manifest.json"],
            "scenario_manifest": hashes["scenario_manifest.jsonl"], "dev_tasks": tasks,
        }
    summary, files = evaluate_dev_baseline(
        key, dev_cases, dev_rows, split, sources, dataset_id=dataset_id, replay_baseline=True,
    )
    for name in ("paired_results.csv", "summary.json"):
        hashes[name] = _verify(pins, name, files[name])
    calls = Counter()
    for row in csv.DictReader(io.StringIO(files["paired_results.csv"].decode())):
        calls[row["method_id"]] += int(row["agent_calls"])
    if dict(calls) != {m["method_id"]: m["total_calls"] for m in summary["methods"]}:
        raise ReproductionError("逐截点调用合计与摘要不符。")
    if compare_current:
        # Never compare a new rule against an unverified baseline or publish it under the old names.
        _, current = evaluate_dev_baseline(key, dev_cases, dev_rows, split, sources, dataset_id=dataset_id)
        files = {**files, "current.csv": current["paired_results.csv"]}
    return {
        "cohort": cohort, "split": "dev", "families": summary["family_count"],
        "scenarios": summary["scenario_count"], "method_rows": summary["method_rows"],
        "B3_calls": calls["B3"], "A3_calls": calls["A3"], "sha256": hashes,
    }, files


def _write_tables(directory: Path, tables: dict[str, dict[str, bytes]]) -> None:
    if directory.exists() or directory.is_symlink() or inside_frozen_cohort(directory):
        raise ReproductionError("请指定冻结队列之外尚不存在的新目录。")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=directory.parent) as tmp:
        staged = Path(tmp) / "tables"
        for cohort, files in tables.items():
            target = staged / cohort
            target.mkdir(parents=True)
            for name in ("paired_results.csv", "summary.json"):
                (target / name).write_bytes(files[name])
        staged.rename(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description="从本地原始发布文件复算开发集 Mock 基线，逐字节核对指纹。")
    parser.add_argument("--cache-dir", type=Path, default=ROOT / "data/raw/external")
    parser.add_argument("--cohort", choices=COHORTS, help="仅复核一个队列，默认复核全部三个。")
    parser.add_argument("--json", action="store_true", help="输出不含逐例资料的计数和指纹。")
    parser.add_argument("--tables-dir", type=Path, help="全部核验通过后，将开发集逐行表和摘要写入新目录。")
    args = parser.parse_args(argv)
    cohorts = (args.cohort,) if args.cohort else COHORTS
    results, tables = [], {}
    stage = "读取发布指纹"
    try:
        pins = json.loads(PINS.read_bytes())
        for stage in cohorts:
            result, tables[stage] = reproduce(stage, args.cache_dir, pins[stage])
            results.append(result)
        if args.tables_dir is not None:
            stage = "保存复算表"
            _write_tables(args.tables_dir, tables)
    except ReproductionError as error:
        parser.exit(2, f"{stage} · {error}\n")
    except FileNotFoundError as error:
        name = f" {Path(error.filename).name}" if error.filename else ""
        parser.exit(2, f"{stage} · 缺少本地文件{name}，未完成复算。\n")
    except (OSError, KeyError, ValueError, TypeError, APIError) as error:
        # Import validation exceptions may contain raw source fields.
        parser.exit(2, f"{stage} · 复算失败（{type(error).__name__}），请检查原始文件、登记版本和发布指纹。\n")
    if args.json:
        print(json.dumps({"passed": True, "cohorts": results}, indent=2, sort_keys=True))
    else:
        for row in results:
            print(f"{row['cohort']} · {row['families']} 族 / {row['scenarios']} 开发截点 / "
                  f"{row['method_rows']} 行 · B3 {row['B3_calls']} 次，A3 {row['A3_calls']} 次 · 指纹一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
