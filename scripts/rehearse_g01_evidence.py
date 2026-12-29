"""Standalone offline G01 rehearsal. Only synthetic seed inputs and an in-process HTTP transport."""

import argparse
import json
from pathlib import Path

import httpx
from pydantic import SecretStr

from mdt_demo.research.experiments import digest
from mdt_demo.research.provider_config import LLMConfigInput
from mdt_demo.research.role_models import BENCHMARK_ROLES, RoleModel
from mdt_demo.research.smoke_evidence import EvidenceError, JOURNAL, REHEARSAL_FAULTS, REPORT, record_smoke
from mdt_demo.research.smoke_plan import smoke_plan
from mdt_demo.research.smoke_replay import verify_smoke


def _simulator(fault):
    failed_once = False

    def response(request):
        nonlocal failed_once
        messages = json.loads(request.content)["messages"]
        if len(messages) == 1:
            payload = {"ok": True}
        else:
            ctx = json.loads(messages[1]["content"])
            if ctx["agent_id"] == "oncology" and ctx["trigger_event"]["event_id"] == "E003":
                if fault == "unavailable" or (fault == "retry" and not failed_once):
                    failed_once = True
                    return httpx.Response(503)
            refs = ctx["evidence_registry"]
            missing = ctx["missing_information"]
            blocked = any(c["dimension"] == "source_fact_conflict" for c in ctx["conflicts"])
            payload = {
                "agent_id": ctx["agent_id"], "summary": "合成流程演练，仅复述可见事实。",
                "decision": ("DEFER_DECISION" if blocked else
                             "NEED_MORE_INFORMATION" if missing else "READY_FOR_REVIEW"),
                "missing_information": missing, "confidence": "medium",
                "evidence_ids": [r["evidence_id"] for r in refs],
                "claims": [{k: r[k] for k in ("evidence_id", "fact_key", "value")} for r in refs],
            }
        # No upstream service and no usage receipt. Unknown totals stay unknown.
        return httpx.Response(200, json={
            "choices": [{"message": {"content": json.dumps(payload, ensure_ascii=False)}, "finish_reason": "stop"}],
        })

    return httpx.MockTransport(response)


def rehearse(directory: Path, fault: str):
    if fault not in REHEARSAL_FAULTS:
        raise ValueError("不支持该演练模式。")
    config = LLMConfigInput(base_url="https://synthetic.example.org/v1", model="synthetic-process-review",
                            max_output_tokens=800, api_key=SecretStr("offline-fixture"))
    roles = {role: RoleModel(config, "json_schema", "provider_default", 1) for role in BENCHMARK_ROLES}
    plan = smoke_plan(roles, public_dns=False, sleep_seconds=0)
    # A simulated address only satisfies destination checks. No system resolver or sockets are used.
    sha = record_smoke(directory, roles, sleep_seconds=0, expected_plan_sha256=digest(plan),
                       transport=_simulator(fault), injected_fault=fault, resolver=lambda _host: ["93.184.216.34"])
    receipt = verify_smoke(directory / JOURNAL, report=directory / REPORT)
    if (receipt["execution_source"] != "injected_transport" or sha != receipt["evidence_sha256"]
            or receipt["plan_sha256"] != digest(plan)):
        raise EvidenceError("演练记录未能复核。")
    return {**receipt, "synthetic_rehearsal": True, "provider_requests_sent": 0}


def main():
    parser = argparse.ArgumentParser(description="仅用本地合成输入与模拟传输演练 G01 留证，模拟服务不报 token。")
    parser.add_argument("--output-dir", required=True, type=Path, help="使用尚不存在的目录")
    parser.add_argument("--fault", choices=REHEARSAL_FAULTS, default="none",
                        help="首个专科调用正常、首次 503 后恢复或连续 503")
    args = parser.parse_args()
    try:
        receipt = rehearse(args.output_dir, args.fault)
    except (EvidenceError, OSError, ValueError, TypeError, RuntimeError, LookupError, AttributeError):
        parser.exit(2, "演练失败，请核对实现版本和新目录。请勿覆盖已有记录。\n")
    print(json.dumps(receipt, ensure_ascii=False, sort_keys=True, allow_nan=False))
    return 0 if receipt["connection_passed"] and receipt["all_scenarios_completed"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
