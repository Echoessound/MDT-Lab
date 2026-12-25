"""Read-only checksum audit of local MDT releases and nine-file reproduction packs."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import sys


CONFIG_HASHES = {
    "dataset_manifest_sha256": "dataset_manifest.json",
    "scenario_manifest_sha256": "scenario_manifest.jsonl",
    "run_index_sha256": "run_index.jsonl",
}
SUMMARY_HASHES = {
    **CONFIG_HASHES,
    "experiment_config_sha256": "experiment_config.json",
    "scores_csv_sha256": "scores.csv",
    "error_analysis_csv_sha256": "error_analysis.csv",
    "latex_table_sha256": "ablation_table.tex",
}
PACK_FILES = (*SUMMARY_HASHES.values(), "statistics_summary.json")
MANIFESTS = ("SHA256SUMS", "SHA256SUMS_ALL")
INVENTORY_VERSION = "mdt-repro-inventory-v1"
CHECKSUM_ROW = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)")
TABLE_ROW = re.compile(r"\|\s*`([^`]+)`\s*\|\s*`([0-9a-fA-F]{64})`\s*\|")


def _local_file(directory: Path, name: str) -> Path:
    """Constrain both lexical names and resolved targets to the manifest directory."""
    path = Path(name)
    if (path.is_absolute() or PureWindowsPath(name).drive or "\\" in name
            or ".." in path.parts or not name.isprintable()):
        raise ValueError("文件路径不安全")
    target = (directory / path).resolve(strict=True)
    if not target.is_relative_to(directory) or not target.is_file():
        raise ValueError("文件越界或类型无效")
    return target


def _sha(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _check_sums(directory: Path, manifest: str, required: set[str]) -> tuple[int, str]:
    raw = _local_file(directory, manifest).read_bytes()
    lines = raw.decode("utf-8").splitlines()
    if not lines:
        raise ValueError("空校验清单")
    seen = set()
    declared = set()
    for number, line in enumerate(lines, 1):
        match = CHECKSUM_ROW.fullmatch(line)
        if not match:
            raise ValueError(f"第 {number} 行校验格式无效")
        expected, name = match.groups()
        target = _local_file(directory, name)
        if target in seen:
            raise ValueError(f"第 {number} 行重复声明文件")
        seen.add(target)
        declared.add(Path(name).as_posix())
        if _sha(target) != expected.lower():
            raise ValueError(f"第 {number} 行文件指纹不符 ({name})")
    if missing := required - declared:
        raise ValueError(f"{manifest} 未覆盖 {', '.join(sorted(missing))}")
    return len(seen), hashlib.sha256(raw).hexdigest()


def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("JSON 中存在重复字段")
        fields[key] = value
    return fields


def _json_object(path: Path) -> dict:
    obj = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
    if not isinstance(obj, dict):
        raise ValueError(f"{path.name} 缺少 JSON 对象")
    return obj


def _check_dataset(directory: Path, scenario_sha: str) -> None:
    dataset = _json_object(_local_file(directory, "dataset_manifest.json"))
    version = dataset.get("manifest_version")
    if version == "dataset-manifest-v1":
        # Before v2 this inner fingerprint covered the canonical array, not the JSONL bytes.
        source = _local_file(directory, "scenario_manifest.jsonl")
        rows = [json.loads(line, object_pairs_hook=_unique_fields) for line in source.read_bytes().splitlines()]
        canonical = json.dumps(rows, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        scenario_sha = hashlib.sha256(canonical.encode()).hexdigest()
    elif version not in {"dataset-manifest-v2", "archive-dataset-manifest-v1"}:
        raise ValueError("不支持的数据集清单版本")
    if dataset.get("scenario_manifest_sha256") != scenario_sha:
        raise ValueError("dataset_manifest.json 的截点清单指纹不符")


def _check_pack(directory: Path) -> str:
    hashes = {name: _sha(_local_file(directory, name)) for name in PACK_FILES}
    _check_dataset(directory, hashes["scenario_manifest.jsonl"])
    config = _json_object(_local_file(directory, "experiment_config.json"))
    summary = _json_object(_local_file(directory, "statistics_summary.json"))
    return _check_pack_links(hashes, config, summary, _local_file(directory, "reproduce.md").read_bytes())


def _check_pack_links(hashes: dict, config: dict, summary: dict, raw: bytes) -> str:
    """Check the published cross-references without reopening inputs during detached replay."""
    provenance = summary.get("provenance")
    if not isinstance(provenance, dict):
        raise ValueError("统计摘要缺少 provenance")
    binding_keys = ("pilot_plan_sha256", "agreement_report_sha256")
    analysis_key = "reference_analysis_sha256"
    if "reference_analysis" in summary or analysis_key in config or analysis_key in provenance:
        analysis = summary.get("reference_analysis")
        if not isinstance(analysis, dict) or analysis.get("protocol_version") != "mdt-dev-reference-v1":
            raise ValueError("统计摘要缺少有效的 reference_analysis")
        canonical = json.dumps(analysis, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if hashlib.sha256(canonical.encode()).hexdigest() != provenance.get(analysis_key):
            raise ValueError("统计摘要的 reference_analysis_sha256 与配对分析不符")
        binding_keys += (analysis_key,)
    if any(key in config or key in provenance for key in binding_keys):
        for key in (*binding_keys, "annotations_sha256", "scored_annotations_sha256"):
            value = config.get(key)
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value) or provenance.get(key) != value:
                raise ValueError(f"experiment_config.json 与统计摘要的 {key} 缺失或不一致")
    for obj, fields, source in ((config, CONFIG_HASHES, "experiment_config.json"),
                                (provenance, SUMMARY_HASHES, "statistics_summary.json")):
        for key, name in fields.items():
            if obj.get(key) != hashes[name]:
                raise ValueError(f"{source} 的 {key} 与 {name} 不符")
    listed = {}
    for line in raw.decode("utf-8").splitlines():
        match = TABLE_ROW.fullmatch(line.strip())
        if not match:
            continue
        name, expected = match.groups()
        if name in listed:
            raise ValueError("reproduce.md 重复声明文件")
        listed[name] = expected.lower()
    if listed != hashes:
        raise ValueError("reproduce.md 中的八个文件指纹与复现包不符")
    return hashlib.sha256(raw).hexdigest()


def _check_inventory(path: Path, verified: dict[str, str], errors: list[str]) -> int:
    """Compare only discovered release roots. Never open a path supplied by the inventory."""
    data = _json_object(path)
    expected = data.get("sha256")
    if data.get("version") != INVENTORY_VERSION or not isinstance(expected, dict) or not expected:
        raise ValueError("发布基线的版本或指纹表无效")
    count = 0
    for name, digest in expected.items():
        entry = Path(name)
        if (not name.isprintable() or not entry.parts or entry.parts[0] not in {"data", "outputs"}
                or ".." in entry.parts or entry.as_posix() != name or "\\" in name
                or entry.name not in (*MANIFESTS, "reproduce.md")
                or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise ValueError("发布基线的路径或指纹无效")
        if name not in verified:
            errors.append(f"{name} · 基线中的发布文件缺失或未通过校验")
        elif verified[name] != digest:
            errors.append(f"{name} · 发布文件与基线指纹不符")
        else:
            count += 1
    return count


def verify_repro_integrity(repo_root: Path, *, inventory: Path | None = None) -> dict:
    """Discover local releases without executing archived code or opening scoring interfaces."""
    root = repo_root.resolve()
    errors = []
    verified = {}
    manifests = entries = packs = 0

    def walk_error(exc):
        errors.append(f"遍历失败 ({type(exc).__name__})")

    for tree in (root / "data", root / "outputs"):
        if tree.is_symlink():
            errors.append(f"{tree.name} 为符号链接，无法确认归档范围")
            continue
        if not tree.exists():
            continue
        for base, dirs, files in os.walk(tree, onerror=walk_error):
            dirs.sort()
            directory = Path(base)
            names = set(files) | set(dirs)
            is_pack = bool(names & {"reproduce.md", "run_index.jsonl", "experiment_config.json"})
            has_dataset = "dataset_manifest.json" in names
            paired = names & {"paired_results.csv", "paired_methods.csv"}
            required = paired | {"summary.json"} if paired else set()
            if has_dataset and not is_pack:
                required.update({"dataset_manifest.json", "scenario_manifest.jsonl"})
            # Live checkpoints and synthetic restart fixtures have no publication manifest.
            checksums = [name for name in MANIFESTS if name in names]
            if "llm_paired_results.json" in names and (checksums or "README.md" in names):
                required.update({"llm_paired_results.json", "llm_batch_status.json", "llm_checkpoint.sqlite3"})
            relative = directory.relative_to(root)
            try:
                if required and not checksums:
                    raise ValueError("冻结目录或配对结果目录缺少 SHA256SUMS")
                for filename in checksums:
                    count, digest = _check_sums(directory, filename, required)
                    verified[(relative / filename).as_posix()] = digest
                    entries += count
                    manifests += 1
                if is_pack:
                    verified[(relative / "reproduce.md").as_posix()] = _check_pack(directory)
                    packs += 1
                elif has_dataset:
                    _check_dataset(directory, _sha(_local_file(directory, "scenario_manifest.jsonl")))
            except (OSError, ValueError, RuntimeError) as exc:
                reason = type(exc).__name__ if isinstance(exc, (OSError, UnicodeError, RuntimeError)) else str(exc)
                errors.append(f"{directory.relative_to(root)} · {reason}")
    if not (manifests or packs) and not errors:
        errors.append("data 与 outputs 下未发现可核验的发布清单或复现包")
    report = {"manifests_verified": manifests, "entries_verified": entries, "packs_verified": packs}
    if inventory is not None:
        try:
            report["inventory_entries_verified"] = _check_inventory(inventory, verified, errors)
        except (OSError, ValueError, RuntimeError) as exc:
            reason = type(exc).__name__ if isinstance(exc, (OSError, UnicodeError, RuntimeError)) else str(exc)
            errors.append(f"发布基线 · {reason}")
            report["inventory_entries_verified"] = 0
    return {"passed": not errors, **report, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description="只读校验 data 与 outputs 中的 SHA256SUMS、SHA256SUMS_ALL 和九文件复现包。")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--inventory", type=Path, help="额外核对已发布清单和复现说明，检测整目录丢失或重新计算指纹")
    args = parser.parse_args()
    report = verify_repro_integrity(args.repo_root, inventory=args.inventory)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
