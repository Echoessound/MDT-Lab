"""Plan a dev-only ACRIN family draw, or reproduce an independently committed draw."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.cohort_split import scenario_manifest_lines
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_sampling import EqualFamilyAssignments, FamilyAssignments, InfeasibleFamilyBalance
from mdt_demo.research.publication import _publication_lock
from scripts import audit_acrin_sources as sources
from scripts import plan_acrin_dev_coverage as coverage
from scripts.pilot_review_packets import review_packets


_SHA = re.compile(r"[a-f0-9]{64}")
_VERSION = "acrin-dev-draw-v1"
_ALGORITHMS = {
    "uniform": "uniform_family_assignment_then_uniform_cutoff_v1",
    "equal-family": "equal_family_marginals_then_uniform_cutoff_v1",
}
_SELECTION = "selection.json"
_IMPLEMENTATION = (
    "scripts/prepare_acrin_pilot.py", "scripts/plan_acrin_dev_coverage.py", "scripts/audit_acrin_sources.py",
    "scripts/prepare_acrin_calibration.py", "scripts/pilot_review_packets.py",
    "src/mdt_demo/research/pilot_sampling.py", "src/mdt_demo/research/pilot_budget.py",
    "src/mdt_demo/research/blind_review.py", "src/mdt_demo/research/blind_csv.py",
    "src/mdt_demo/research/acrin_source_audit.py", "src/mdt_demo/research/experiments.py",
    "src/mdt_demo/research/cohort_split.py", "src/mdt_demo/research/engine.py",
)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _manifest_sha(rows):
    return _sha("".join(scenario_manifest_lines(rows)).encode())


def _design(audit, rows, families, seed_sha256, assignment="uniform"):
    """Count family-to-cell assignments without consulting outcomes or drawing any sample."""
    if type(families) is not int or families not in coverage.SIZES:
        raise ValueError("须指定已测算的开发规模。")
    if seed_sha256 is not None and not _SHA.fullmatch(seed_sha256):
        raise ValueError("种子文件摘要无效。")
    report = coverage.coverage_report(audit, sources._pool(rows))
    target = next(d for d in report["designs"] if d["families"] == families)
    allocation = target["coverage_with_reserve"]
    if not allocation:
        raise ValueError("没有满足覆盖及余量要求的配额。")
    quotas = {(kind, band): n for kind, cells in allocation["by_trigger"].items() for band, n in cells.items()}
    groups = defaultdict(lambda: defaultdict(list))
    seen = set()
    for row in rows:
        sid = row["scenario_id"]
        if (row["split"] != "dev" or row["temporal_audit_passed"] is not True or sid in seen
                or sources._NOTICE in row["temporal_audit_warnings"]):
            raise ValueError("开发候选池范围有误。")
        seen.add(sid)
        cell = row["trigger_event_type"], coverage.history_band(row["visible_event_count"])
        groups[row["case_family_id"]][cell].append(sid)
    options = {family: set(cells) for family, cells in groups.items()}
    uniform = FamilyAssignments(options, quotas)
    assignments = EqualFamilyAssignments(options, quotas) if assignment == "equal-family" else uniform
    counts = assignments.inclusion_counts()
    if (not assignments.count or sum(quotas.values()) != families
            or sum(counts.values()) != families * assignments.count):
        raise ValueError("配额与入选计数不一致。")
    # Exact integer counts are strings to retain precision in JSON clients.
    population = Counter(counts.values())
    design = {
        "protocol_version": _VERSION, "split": "dev", "seed_sha256": seed_sha256,
        "dataset_sha256": audit["dataset_sha256"], "parent_scenarios_sha256": audit["parent_scenarios_sha256"],
        **{key: report[key] for key in ("scope_sha256", "calibration_sha256", "source_zip_sha256", "pool_sha256")},
        "candidate_manifest_sha256": _manifest_sha(rows),
        "eligible_scenarios": len(rows), "eligible_families": len(groups),
        "families": families, "per_trigger": target["per_trigger"], "coverage_with_reserve": allocation,
        "request_bounds": target["request_bounds"], "transport_retries": 1, "repeats": 1,
        "algorithm": _ALGORITHMS[assignment],
        "feasible_assignments": str(uniform.count), "draw_space_size": str(assignments.count),
        "family_inclusion": [
            {"assignments": str(count), "families": population[count],
             "probability": round(count / assignments.count, 8)}
            for count in sorted(population)
        ],
        "handbook_excerpt_sha256": sources.packets.EXCERPT_SHA256,
        "implementation_sha256": {name: _sha((ROOT / name).read_bytes()) for name in _IMPLEMENTATION},
    }
    return design, assignments, groups


def _index(limit, seed, design_sha, *purpose):
    """Domain-separated deterministic draws, with rejection to avoid modulo bias."""
    if not 0 < limit <= 2**256:
        raise ValueError("抽样容量无效。")
    ceiling = 2**256 - 2**256 % limit
    attempt = 0
    while True:
        value = int(digest([_VERSION, seed, design_sha, *purpose, attempt]), 16)
        if value < ceiling:
            return value % limit
        attempt += 1


def _draw(design, assignments, groups, rows, cases, seed_bytes):
    """Choose a single cutoff within each assigned family and cell, then shuffle task order."""
    key = digest(design)
    seed = seed_bytes.decode("ascii").rstrip("\n")
    rank = _index(assignments.count, seed, key, "assignment")
    if design["algorithm"] == _ALGORITHMS["equal-family"]:
        # Randomize tie-breaking independently of the round. Conditional on any
        # order, each family still occurs in exactly the same number of rounds.
        order = sorted(groups)
        for i in range(len(order) - 1, 0, -1):
            j = _index(i + 1, seed, key, "family_order", i)
            order[i], order[j] = order[j], order[i]
        assignment = assignments.unrank(rank, order=order)
    else:
        assignment = assignments.unrank(rank)
    selected = {}
    for family, cell in assignment.items():
        ids = sorted(groups[family][cell])
        sid = ids[_index(len(ids), seed, key, "cutoff", family, *cell)]
        selected[sid] = (family, cell)
    # --scenario-id filters the frozen manifest without changing its order.
    chosen = [row for row in rows if row["scenario_id"] in selected]
    if (len(chosen) != design["families"] or len({r["case_family_id"] for r in chosen}) != len(chosen)
            or _manifest_sha(rows) != design["candidate_manifest_sha256"]):
        raise ValueError("入选范围与预登记不一致。")
    actual = {r["case_family_id"]: (r["trigger_event_type"], coverage.history_band(r["visible_event_count"]))
              for r in chosen}
    quota = design["coverage_with_reserve"]["by_trigger"]
    if any(selected[r["scenario_id"]] != (r["case_family_id"], actual[r["case_family_id"]]) for r in chosen):
        raise ValueError("所选开发截点与病例族分格不符。")
    if (actual != assignment or Counter(actual.values()) != Counter({
            (kind, band): n for kind, bands in quota.items() for band, n in bands.items() if n
    })):
        raise ValueError("所选开发截点的病例族或分格不符合方案。")
    by_version = {(c.case_id, c.version): c for c in cases}
    tasks = []
    for row in chosen:
        case = by_version[row["case_id"], row["case_version"]]
        frozen = freeze_context(case, row["trigger_event_id"])
        task = material_from_frozen(frozen)
        if (task["scenario_id"] != row["scenario_id"] or task["input_sha256"] != row["blind_material_sha256"]
                or digest(frozen.model_dump(mode="json")) != row["frozen_input_sha256"]):
            raise ValueError("入选截点与已审核材料不一致。")
        tasks.append(task)
    # Both readers see the same shuffled order, with no quota or model metadata.
    for i in range(len(tasks) - 1, 0, -1):
        j = _index(i + 1, seed, key, "review_order", i)
        tasks[i], tasks[j] = tasks[j], tasks[i]
    files = review_packets(tasks)
    selection = {
        "protocol_version": "acrin-dev-selection-v1", "design": design, "design_sha256": key,
        "assignment_rank": str(rank), "scenario_ids": [row["scenario_id"] for row in chosen],
        "selected_scenario_manifest_sha256": _manifest_sha(chosen),
        "artifact_sha256": {name: _sha(raw) for name, raw in files.items()},
    }
    files[_SELECTION] = (json.dumps(selection, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    return files


def _publish(directory, files, raw_dir):
    """Only create a new release. A failed build must not leave partial reviewer materials."""
    target = directory.resolve()
    protected = [ROOT / "data", ROOT / "outputs/experiments", sources.packets.RELEASE, sources.packets.DESTINATION]
    if raw_dir is not None:
        protected.append(raw_dir)
    if (directory.is_symlink() or target.exists() or any(target.is_relative_to(p.resolve()) for p in protected)
            or any((p / name).exists() for p in target.parents
                   for name in ("SHA256SUMS", "SHA256SUMS_ALL", "dataset_manifest.json", "reproduce.md", _SELECTION))):
        raise ValueError("请选择发布目录和原始材料以外的新目录。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as temp:
        staged = Path(temp) / "release"
        staged.mkdir(mode=0o700)
        for name, raw in files.items():
            (staged / name).write_bytes(raw)
        with _publication_lock(target.parent):
            if target.exists() or target.is_symlink():
                raise ValueError("发布目录已存在。")
            staged.rename(target)


def _verify(directory, files, expected):
    if (directory.is_symlink() or _sha(files[_SELECTION]) != expected
            or {child.name for child in directory.iterdir()} != files.keys()):
        raise ValueError("名单摘要或交付文件范围不一致。")
    for name, raw in files.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != raw:
            raise ValueError("实际交付与重建结果不同。")


def run(args):
    seed = None
    commitment = args.seed_sha256
    if args.mode != "plan":
        if args.seed_file.is_symlink() or not args.seed_file.is_file():
            raise ValueError("缺少独立种子文件。")
        seed = args.seed_file.read_bytes()
        if not re.fullmatch(rb"[0-9a-f]{64}\n?", seed):
            raise ValueError("种子文件应为 64 位小写十六进制文本。")
        commitment = _sha(seed)
    audit, rows, cases = sources._verified_candidates(args.from_raw)
    design, assignments, groups = _design(audit, rows, args.families, commitment, args.assignment)
    summary = {
        "design": design, "design_sha256": digest(design), "sample_drawn": False,
        "provider_requests_sent": 0, "test_scenarios_evaluated": 0,
    }
    if args.mode == "plan":
        return summary
    if summary["design_sha256"] != args.expected_design_sha256:
        raise ValueError("审核方案或种子不一致。")
    files = _draw(design, assignments, groups, rows, cases, seed)
    if args.mode == "build":
        _publish(args.directory, files, args.from_raw)
    else:
        _verify(args.directory, files, args.expected_selection_sha256)
    return {**summary, "sample_drawn": True, "mode": args.mode,
            "selection_sha256": _sha(files[_SELECTION]), "tasks_sha256": _sha(files["dev_tasks.jsonl"])}


def main():
    parser = argparse.ArgumentParser(description="仅对已核验的 ACRIN 开发候选池做分层抽样和盲标交接。")
    modes = parser.add_subparsers(dest="mode", required=True)
    for mode, caption in (("plan", "只计算配额和入选概率，不抽样"), ("build", "新建开发名单和两份独立盲标包"),
                          ("verify", "从原表复算并逐字节比对交付目录")):
        command = modes.add_parser(mode, help=caption)
        command.add_argument("--families", type=int, choices=coverage.SIZES, required=True)
        command.add_argument("--assignment", choices=tuple(_ALGORITHMS), default="uniform",
                             help="uniform 为可行分配等概率，equal-family 为病例族等概率，三个阶段须一致")
        command.add_argument("--from-raw", type=Path, metavar="DIR", help="只用官方原表 ZIP 重建")
        if mode == "plan":
            command.add_argument("--seed-sha256", help="独立方事先提供的种子文件 SHA-256")
        else:
            command.set_defaults(seed_sha256=None)
            command.add_argument("--seed-file", required=True, type=Path)
            command.add_argument("--expected-design-sha256", required=True)
            command.add_argument("--directory", type=Path, required=True)
            if mode == "verify":
                command.add_argument("--expected-selection-sha256", required=True)
    args = parser.parse_args()
    try:
        result = run(args)
    except InfeasibleFamilyBalance:
        print("开发抽样核验失败。当前分层配额无法让每个候选族等概率入选。请复核抽样方案，未生成名单。", file=sys.stderr)
        return 2
    except Exception:
        print("开发抽样核验失败，请检查原表、配额、独立种子及方案摘要、名单和交付目录。", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
