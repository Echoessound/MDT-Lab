"""Reproduce or verify the two independent, development-only ACRIN calibration packets."""

import argparse
import csv
import hashlib
import io
from itertools import combinations
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

from mdt_demo.research.blind_csv import BLANK_COLUMNS, load_blind_tasks
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_freeze import inside_frozen_cohort, replay_frozen_split
from mdt_demo.research.pilot_planning import _development_index

ROOT = Path(__file__).resolve().parents[1]
RELEASE = ROOT / "outputs/acrin_unseen_dev_calibration_v1/blind_review"
DESTINATION = ROOT / "outputs/acrin_review_packets_v1"
TASKS = "calibration_5_dev_tasks.jsonl"
# Pin the reviewed release independently of the supplied CSVs and their own hashes.
TASK_SHA256 = "25f1f1eec24f8e6b42fc623f54a1d6bd8408532009d13007c7e703d908c31782"
BLANK_SHA256 = "46da4425df5829510d86e60238e0e84d1d23ec052944a5dd20c2f8fb58a650e8"
# Re-review the excerpt for answers and organizer notes before approving new wording.
# Only the text distributed to reviewers is pinned, not the rest of the handbook.
EXCERPT_SHA256 = "a066fd604f5d5dc4b25afa11040cc41ac6dfbd3299dfefb5e457bf9825e9df8d"
SCOPE_SHA256 = "6036eafee07385bc31ced26a1fce8ff6d71986ca3fd853e088f01b39702d0f6d"
TRIGGERS = ("observation", "imaging", "treatment", "follow_up")


def _verified_tasks():
    parent = ROOT / "outputs/acrin_6668_increment_v1"
    cases, _, rows = replay_frozen_split(
        parent / "frozen_cohort", sorted((parent / "inputs").glob("*.json")), "dev",
    )
    index = {row["scenario_id"]: row for row in rows}
    versions = {(case.case_id, case.version): case for case in cases}
    tasks = load_blind_tasks(RELEASE / TASKS)
    if not tasks.keys() <= index.keys() or len({index[sid]["case_family_id"] for sid in tasks}) != len(tasks):
        raise ValueError("校准任务必须来自不同的开发病例族。")
    for sid, task in tasks.items():
        row = index[sid]
        material = review_material(versions[row["case_id"], row["case_version"]], row["trigger_event_id"])
        if (material != task or task["input_sha256"] != row["blind_material_sha256"]
                or row["temporal_audit_passed"] is not True):
            raise ValueError("校准任务与冻结截点不一致。")
    raw = (RELEASE / TASKS).read_bytes()
    if hashlib.sha256(raw).hexdigest() != TASK_SHA256 or [json.loads(line) for line in raw.splitlines()] != list(tasks.values()):
        raise ValueError("校准任务与已核验的发布版不一致。")
    return tasks, raw


def _capacity(rows):
    """Maximum equal quota across four trigger types with one cutoff per family."""
    families = {kind: set() for kind in TRIGGERS}
    counts = dict.fromkeys(TRIGGERS, 0)
    for row in rows:
        kind = row["trigger_event_type"]
        if row["split"] != "dev" or kind not in families or row["temporal_audit_passed"] is not True:
            raise ValueError("容量测算只接受四类通过冻结时序审核的开发截点。")
        families[kind].add(row["case_family_id"])
        counts[kind] += 1
    # Hall's theorem applied to q identical slots per type: for every nonempty
    # subset of k types, their combined pool must contain at least k*q families.
    quota = min(len(set.union(*(families[t] for t in group))) // size
                for size in range(1, len(TRIGGERS) + 1) for group in combinations(TRIGGERS, size))
    return {
        "scenarios": len(rows), "families": len(set.union(*families.values())),
        "by_trigger": {kind: {"scenarios": counts[kind], "families": len(families[kind])} for kind in TRIGGERS},
        "max_balanced_per_trigger": quota, "max_balanced_total": len(TRIGGERS) * quota,
    }


def development_capacity():
    """Report only aggregate availability; never read method outcomes or choose a sample."""
    tasks, _ = _verified_tasks()
    outputs = ROOT / "outputs"
    scope = _development_index(outputs / "acrin_6668_increment_v1/frozen_cohort",
                               outputs / "acrin_6668_increment_v1_unseen/organizer/scenario_manifest.jsonl")
    if scope.subset_sha != SCOPE_SHA256 or not tasks.keys() <= scope.dev.keys():
        raise ValueError("开发子集与已核验的发布版或校准任务不一致。")
    excluded = {scope.dev[sid]["case_family_id"] for sid in tasks}
    pool = [r for r in scope.dev.values() if r["case_family_id"] not in excluded]
    clean = [r for r in pool if "same_day_ordering_notice" not in r["temporal_audit_warnings"]]
    return {
        "protocol_version": "acrin-dev-capacity-v1", "scope_manifest_sha256": scope.subset_sha,
        "calibration_tasks_sha256": TASK_SHA256, "excluded_families": len(excluded),
        "excluded_scenarios": len(scope.dev) - len(pool), "remaining_dev": _capacity(pool),
        "without_same_day_notice": _capacity(clean),
    }


def _instructions(tasks, handbook):
    start = handbook.index("## 每个截点回答什么")
    end = handbook.index("**网页录入**", start)
    text = handbook[start:end].strip()
    if any(key in text for key in ("outputs/", "organizer/", "## 组织者", "http://", "https://")):
        raise ValueError("评阅说明含有组织者材料或外部链接。")
    if hashlib.sha256(text.encode()).hexdigest() != EXCERPT_SHA256:
        raise ValueError("评阅说明已变更，请重新核对盲标范围。")
    lines = [
        "# ACRIN 6668 开发集独立初标", "",
        f"请按顺序独立审阅以下 {len(tasks)} 个截点。逐条核对编号，在随包 CSV 的对应行填写，"
        "完成后将本人填写的表格单独交回组织者。原始可见记录见同包 JSONL，文末按相同顺序排版。",
        "", text, "", "## 本次可见材料", "",
        "来源为 Kinahan 等的 ACRIN 6668 Trial NSCLC-FDG-PET，TCIA，2019，Version 2。"
        "数据 DOI 10.7937/tcia.2019.30ilqfcl，许可 CC BY 3.0。已按研究截点筛选和排版。",
    ]
    for i, (sid, task) in enumerate(tasks.items(), 1):
        lines.extend(["", f"### {i:02d} · `{sid}`", "", f"材料指纹 `{task['input_sha256']}`", ""])
        for event in task["events"]:
            lines.extend([
                f"**{event['occurred_at']} · {event['title']}** 〔{event['event_type']} · {event['event_id']}〕", "",
                "| 可引用的证据编号 | 原始值 |", "| --- | --- |",
            ])
            for key, value in event["facts"].items():
                raw = json.dumps(value, ensure_ascii=False, allow_nan=False)
                lines.append(f"| `{event['event_id']}:{key}` | `{raw}` |")
            lines.append("")
    return ("\n".join(lines).rstrip() + "\n").encode()


def _packet(label, tasks, task_bytes, guide, blank):
    rows = list(csv.reader(io.StringIO(blank.decode("utf-8-sig")), strict=True))
    expected = [list(BLANK_COLUMNS), *[
        [sid, task["input_sha256"], *([""] * (len(BLANK_COLUMNS) - 2))] for sid, task in tasks.items()
    ]]
    if rows != expected or hashlib.sha256(blank).hexdigest() != BLANK_SHA256:
        raise ValueError("须使用同批、未填报的原始校准表。")
    return _review_zip(label, TASKS, task_bytes, guide, blank)


def _review_zip(label, task_name, task_bytes, guide, blank):
    """Package one reviewer's checked materials, with no organizer artifacts."""
    output = io.BytesIO()
    with ZipFile(output, "w") as archive:
        for name, data in (("独立评阅说明.md", guide), (task_name, task_bytes), (f"annotator_{label}_blank.csv", blank)):
            # Stored entries and fixed timestamps make a rerun independent of zlib and wall time.
            info = ZipInfo(name)
            info.create_system = 3  # Keep the original POSIX header on every platform.
            archive.writestr(info, data)
    return output.getvalue()


def prepare_packets(destination, *, build=False):
    if (destination.is_symlink() or inside_frozen_cohort(destination)
            or destination.resolve().is_relative_to(RELEASE.resolve())):
        raise ValueError("校准包须使用冻结目录和原始盲标材料目录以外的独立目录。")
    tasks, raw = _verified_tasks()
    guide = _instructions(tasks, (ROOT / "docs/开发集盲标手册.md").read_text(encoding="utf-8"))
    packets = {
        f"ACRIN_dev_{label}.zip": _packet(label, tasks, raw, guide, (RELEASE / f"annotator_{label}_blank.csv").read_bytes())
        for label in ("A", "B")
    }
    if build and not destination.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as staging:
            folder = Path(staging) / "packets"
            folder.mkdir()
            for name, data in packets.items():
                (folder / name).write_bytes(data)
            folder.rename(destination)
    for name, data in packets.items():
        path = destination / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
            raise ValueError(f"{name} 缺失或已有不同版本。新建时使用 --build 和新的输出目录。")
    return {name: hashlib.sha256(data).hexdigest() for name, data in packets.items()}


def main():
    parser = argparse.ArgumentParser(description="核验 ACRIN 开发集五截点双人盲标校准包，默认只读。")
    parser.add_argument("--output-dir", type=Path, default=DESTINATION)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--build", action="store_true", help="仅在目标目录不存在时新建两份校准包")
    mode.add_argument("--capacity", action="store_true", help="仅汇总排除校准病例族后的开发容量，不选样或建包")
    args = parser.parse_args()
    try:
        if args.capacity:
            print(json.dumps(development_capacity(), ensure_ascii=False, indent=2))
            return
        hashes = prepare_packets(args.output_dir, build=args.build)
    except (ValueError, OSError, csv.Error) as exc:
        parser.error(str(exc))
    for name, sha in hashes.items():
        print(f"{sha}  {name}")


if __name__ == "__main__":
    main()
