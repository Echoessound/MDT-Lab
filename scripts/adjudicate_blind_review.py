"""CLI for offline dual-rater blind review validation, agreement metrics, and adjudication export."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from mdt_demo.api_schemas import APIError
from mdt_demo.research.blind_csv import build_blind_adjudication_bundle, verify_blind_adjudication_bundle


def main() -> int:
    parser = argparse.ArgumentParser(description="核验双人盲标 CSV、计算 Cohen's κ 并导出仲裁与金标准文件。")
    parser.add_argument("--tasks", type=Path, required=True, help="盲标任务 JSONL（如 dev_tasks.jsonl）")
    parser.add_argument("--rater-csv", type=Path, action="append", required=True,
                        help="独立标注人回填 CSV（至少传两次，对应不同标注人）")
    parser.add_argument("--adjudication-csv", type=Path, help="可选：已完成裁决的争议表 CSV")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--verify-dir", type=Path, help="只读复核已有目录的全部标准产物")
    destination.add_argument("--output-dir", type=Path, help="输出目录（须位于冻结队列之外）")
    parser.add_argument("--expected-report-sha256", help="只读复核时比对组织者独立留存的一致性报告摘要")
    args = parser.parse_args()
    if args.expected_report_sha256 is not None and args.verify_dir is None:
        parser.error("--expected-report-sha256 仅可与 --verify-dir 一起使用。")

    if args.verify_dir is not None:
        try:
            summary = verify_blind_adjudication_bundle(
                args.tasks, args.rater_csv, args.verify_dir, adjudication_csv=args.adjudication_csv,
            )
        except (APIError, OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            # Parser diagnostics may contain private identifiers, answers and paths.
            parser.exit(2, "只读复核失败，请核对原件、初标顺序、仲裁表和本轮产物。\n")
        if (args.expected_report_sha256 is not None
                and args.expected_report_sha256.lower() != summary["agreement_report_sha256"]):
            parser.exit(2, "一致性报告与独立留存的摘要不符，请核对归档轮次。\n")
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 3 if summary["unresolved_dispute_count"] else 0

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
