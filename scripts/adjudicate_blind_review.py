"""CLI for offline dual-rater blind review validation, agreement metrics, and adjudication export."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from mdt_demo.api_schemas import APIError
from mdt_demo.research.blind_csv import build_blind_adjudication_bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="核验双人盲标 CSV、计算 Cohen's κ 并导出仲裁与金标准文件。")
    parser.add_argument("--tasks", type=Path, required=True, help="盲标任务 JSONL（如 dev_tasks.jsonl）")
    parser.add_argument("--rater-csv", type=Path, action="append", required=True,
                        help="独立标注人回填 CSV（至少传两次，对应不同标注人）")
    parser.add_argument("--adjudication-csv", type=Path, help="可选：已完成裁决的争议表 CSV")
    parser.add_argument("--output-dir", type=Path, required=True, help="输出目录（须位于冻结队列之外）")
    args = parser.parse_args()

    try:
        summary = build_blind_adjudication_bundle(
            args.tasks,
            args.rater_csv,
            args.output_dir,
            adjudication_csv=args.adjudication_csv,
        )
    except APIError as exc:
        parser.exit(2, f"{exc.code}: {exc.message}\n")
    except (OSError, ValueError) as exc:
        parser.exit(2, f"校验失败：{exc}\n")

    print(
        f"{summary['output_dir']} · 截点={summary['scenario_count']} · "
        f"原始一致率={summary['raw_agreement']} · Cohen_kappa={summary['cohens_kappa']} · "
        f"专科Jaccard={summary['specialist_mean_jaccard']} · "
        f"争议={summary['disputed_count']}（待仲裁={summary['unresolved_dispute_count']}） · "
        f"金标准已导出={'是' if summary['gold_emitted'] else '否'}"
    )
    return 0 if summary["unresolved_dispute_count"] == 0 else 3


if __name__ == "__main__":
    raise SystemExit(main())
