"""Build the standalone G05 reader from a fixed set of Python sources, without any study data."""

import argparse
import hashlib
import io
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo


_ROOT = Path(__file__).resolve().parents[1]
_MODULES = (
    "scripts/replay_pilot_pack.py",
    "scripts/verify_repro_integrity.py",
    "scripts/pilot_table_checks.py",
    "src/mdt_demo/research/pilot_endpoints.py",
    "src/mdt_demo/research/pilot_execution.py",
    "src/mdt_demo/research/pilot_run_audit.py",
)
_MAIN = b"from scripts.replay_pilot_pack import main\nraise SystemExit(main())\n"


def build_reader():
    """Use fixed headers and uncompressed sources for byte-identical, inspectable builds."""
    files = {"__main__.py": _MAIN, "scripts/__init__.py": b"", "mdt_demo/__init__.py": b"",
             "mdt_demo/research/__init__.py": b""}
    for relative in _MODULES:
        path = _ROOT / relative
        if path.resolve(strict=True) != path or not path.is_file():
            raise ValueError("读取器源文件不可用")
        files[relative.removeprefix("src/")] = path.read_bytes()
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def publish_reader(output):
    """Publish a new file only, outside any release or reproduction pack."""
    if output.suffix.lower() != ".pyz":
        raise ValueError("请指定新的 .pyz 文件")
    parent = output.parent.resolve()
    if any((directory / name).exists() for directory in (parent, *parent.parents)
           for name in ("SHA256SUMS", "SHA256SUMS_ALL", "reproduce.md", "dataset_manifest.json")):
        raise ValueError("请在发布材料之外生成读取器")
    data = build_reader()
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=parent) as stage:
        staged = Path(stage) / "reader.pyz"
        staged.write_bytes(data)
        os.link(staged, parent / output.name)
    return hashlib.sha256(data).hexdigest()


def main():
    parser = argparse.ArgumentParser(description="生成只含 Python 源码的独立 G05 复算工具。")
    parser.add_argument("--output", required=True, type=Path, help="新的 .pyz 路径，不覆盖已有文件")
    args = parser.parse_args()
    try:
        print(publish_reader(args.output))
    except (OSError, ValueError, RuntimeError):
        print("构建失败。请核对读取器源码和新 .pyz 路径，使用发布目录之外的位置。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
