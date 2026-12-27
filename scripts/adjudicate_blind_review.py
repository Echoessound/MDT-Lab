"""CLI for offline dual-rater blind review validation, agreement metrics, and adjudication export."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from mdt_demo.api_schemas import APIError
from mdt_demo.research.blind_csv import ReviewDigests, build_blind_adjudication_bundle, verify_blind_adjudication_bundle
from mdt_demo.research.review_intake import ReturnCheckError, check_rater_return

_INPUT_ERRORS = (APIError, OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError, ArithmeticError)


def main() -> int:
    parser = argparse.ArgumentParser(description="检查单份盲标 CSV，或用多人原件计算一致性并导出仲裁和共识文件。")
    parser.add_argument("--tasks", type=Path, required=True, help="盲标任务 JSONL（如 dev_tasks.jsonl）")
    parser.add_argument("--rater-csv", type=Path, action="append", required=True,
                        help="初标 CSV。单份检查只传一次，整批复核或仲裁至少传两次")
    parser.add_argument("--adjudication-csv", type=Path, help="可选：已完成裁决的争议表 CSV")
    destination = parser.add_mutually_exclusive_group(required=True)
    destination.add_argument("--check-rater", action="store_true", help="只读检查一份初标表，未填完时返回 3")
    destination.add_argument("--verify-dir", type=Path, help="只读复核已有目录的全部标准产物")
    destination.add_argument("--output-dir", type=Path, help="输出目录（须位于冻结队列之外）")
    parser.add_argument("--expected-report-sha256", help="只读复核时比对组织者独立留存的一致性报告摘要")
    parser.add_argument("--expected-tasks-sha256", help="发放时独立留存的任务 JSONL 文件摘要")
    parser.add_argument("--expected-rater-sha256", action="append", help="按 --rater-csv 的顺序逐份提供初标文件摘要")
    parser.add_argument("--expected-adjudication-sha256", help="独立留存的仲裁表原件摘要")
    args = parser.parse_args()
    if args.expected_report_sha256 is not None and args.verify_dir is None:
        parser.error("--expected-report-sha256 仅可与 --verify-dir 一起使用。")
    if args.expected_rater_sha256 and len(args.expected_rater_sha256) != len(args.rater_csv):
        parser.error("初标摘要须逐份对应全部 --rater-csv。")
    if args.expected_adjudication_sha256 is not None and args.adjudication_csv is None:
        parser.error("核对仲裁表摘要须提供 --adjudication-csv。")
    expected = ReviewDigests(args.expected_tasks_sha256, tuple(args.expected_rater_sha256 or ()),
                             args.expected_adjudication_sha256)

    if args.check_rater:
        if len(args.rater_csv) != 1 or args.adjudication_csv is not None:
            parser.error("--check-rater 只接收一份初标表，不接收仲裁表。")
        try:
            summary = check_rater_return(args.tasks, args.rater_csv[0], expected=expected)
        except ReturnCheckError as exc:
            parser.exit(2, f"{exc}\n")
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 3 if summary["incomplete_rows"] else 0

    if args.verify_dir is not None:
        try:
            summary = verify_blind_adjudication_bundle(
                args.tasks, args.rater_csv, args.verify_dir, adjudication_csv=args.adjudication_csv, expected=expected,
            )
        except _INPUT_ERRORS:
            # Parser diagnostics may contain private identifiers, answers and paths.
            parser.exit(2, "只读复核失败，请核对原件、初标顺序、仲裁表和本轮产物。\n")
        if (args.expected_report_sha256 is not None
                and args.expected_report_sha256.lower() != summary["agreement_report_sha256"]):
            parser.exit(2, "一致性报告与独立留存的摘要不符，请核对归档轮次。\n")
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 3 if summary["unresolved_dispute_count"] else 0

    pinned = expected != ReviewDigests()
    try:
        summary = build_blind_adjudication_bundle(
            args.tasks,
            args.rater_csv,
            args.output_dir,
            adjudication_csv=args.adjudication_csv,
            expected=expected,
        )
    except _INPUT_ERRORS as exc:
        if not pinned and isinstance(exc, APIError):
            parser.exit(2, f"{exc.code}: {exc.message}\n")
        if not pinned and isinstance(exc, (OSError, ValueError)):
            parser.exit(2, f"校验失败：{exc}\n")
        parser.exit(2, "汇总失败，请核对原件、摘要、初标顺序、仲裁表和输出目录。\n")

    if pinned:
        # A receipt can be retained separately without exposing local paths.
        summary.pop("output_dir")
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
        return 3 if summary["unresolved_dispute_count"] else 0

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
