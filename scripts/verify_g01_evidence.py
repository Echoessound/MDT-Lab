"""Verify the new G01 smoke journal locally. No credentials, model clients, DNS or writes."""

import argparse
import json
from pathlib import Path

from mdt_demo.research.smoke_evidence import EvidenceError
from mdt_demo.research.smoke_replay import verify_smoke


def main():
    parser = argparse.ArgumentParser(description="从 G01 留证记录离线复算请求、有效意见、门控、时序和用量。")
    parser.add_argument("--evidence", required=True, type=Path, help="本轮 g01_smoke_evidence.jsonl")
    parser.add_argument("--report", type=Path, help="比对同轮 g01_smoke_report.json 的全部原始字节")
    parser.add_argument("--expected-smoke-plan-sha256", help="发起请求前独立留存的计划摘要")
    parser.add_argument("--expected-evidence-sha256", help="写入完成后独立留存的原件摘要")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--require-provider", action="store_true", help="要求两个外部摘要、真实传输标记和三场景完成")
    checks.add_argument("--inspect-incomplete", action="store_true", help="若中断在完整记录之间，仅核对已见的登记和结果")
    args = parser.parse_args()
    if args.require_provider and not (args.expected_smoke_plan_sha256 and args.expected_evidence_sha256):
        parser.error("--require-provider 需要独立留存的两项摘要。")
    try:
        result = verify_smoke(args.evidence, expected_plan_sha256=args.expected_smoke_plan_sha256,
                              report=args.report,
                              expected_evidence_sha256=args.expected_evidence_sha256,
                              inspect_incomplete=args.inspect_incomplete)
    except (EvidenceError, OSError, ValueError, TypeError, LookupError, AttributeError, RuntimeError, ArithmeticError):
        parser.exit(2, "G01 复算失败，请核对原提交、计划和留证文件的完整性及摘要。\n")
    print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
    if not result["journal_complete"]:
        return 3
    if args.require_provider and result["execution_source"] != "provider_http":
        return 3
    return 0 if result["connection_passed"] and result["all_scenarios_completed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
