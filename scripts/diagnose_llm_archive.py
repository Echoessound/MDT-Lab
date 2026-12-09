"""CLI to run read-only offline diagnostics on an archived llm_paired_results.json."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from mdt_demo.research.llm_diagnostics import diagnose_llm_archive, render_diagnostics_markdown


def main() -> int:
    parser = argparse.ArgumentParser(description="对已归档的 llm_paired_results.json 执行只读离线诊断。")
    parser.add_argument("--archive", type=Path, required=True, help="llm_paired_results.json 路径")
    parser.add_argument("--output-json", type=Path, help="可选：写入诊断 JSON 路径")
    parser.add_argument("--output-md", type=Path, help="可选：写入诊断 Markdown 路径")
    args = parser.parse_args()

    try:
        report = diagnose_llm_archive(args.archive)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        parser.exit(2, f"诊断失败：{exc}\n")

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.output_md is not None:
        args.output_md.parent.mkdir(parents=True, exist_ok=True)
        args.output_md.write_text(render_diagnostics_markdown(report), encoding="utf-8")

    arch = report["archive"]
    ta = report["temporal_audit"]
    print(
        f"{args.archive} · 状态={arch['batch_status']} · "
        f"时序审计={ta['passed_trajectories']}/{ta['total_trajectories']} · "
        f"无效输出达到上限={report['completion_token_cap_hits']} · "
        f"确证长度截断={report['confirmed_truncations']} · "
        f"失败分类={len(report['failure_breakdown'])} 类"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
