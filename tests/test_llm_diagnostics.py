import json
import sys

import pytest

from mdt_demo.research.llm_diagnostics import diagnose_llm_archive, render_diagnostics_markdown
from scripts import diagnose_llm_archive as cli


@pytest.mark.parametrize(("extra_fields", "expected_counts", "confirmed", "expected_stop", "expected_unconfirmed"), [
    ({}, {"unreported": 2}, 1, 0, 1),
    ({"finish_reason": "stop"}, {"unreported": 1, "stop": 1}, 1, 1, 0),
    ({"finish_reason": "length"}, {"unreported": 1, "length": 1}, 2, 0, 0),
    ({"finish_reason": "SECRET-PATIENT-NARRATIVE"}, {"unreported": 1, "other": 1}, 1, 0, 0),
])
def test_diagnostics_detects_cap_hits_connect_errors_and_redacts_case_text(
        tmp_path, monkeypatch, extra_fields, expected_counts, confirmed, expected_stop, expected_unconfirmed):
    archive_path = tmp_path / "llm_paired_results.json"
    archive = {
        "protocol_version": "llm-paired-batch-v2",
        "batch_status": "completed_with_failures",
        "execution_source": "provider_http",
        "model": "deepseek-flash",
        "base_url": "https://api.deepseek.com",
        "response_format_mode": "json_object",
        "thinking_mode": "disabled",
        "prompt_version": "research-process-review-json-object-v2",
        "max_output_tokens_per_request": 800,
        "timeout_seconds": 30.0,
        "scenario_count": 1,
        "suite_metrics": {
            "llm_calls": 5,
            "retry_count": 2,
            "prompt_tokens": None,
            "completion_tokens": None,
            "known_prompt_tokens": 12000,
            "known_completion_tokens": 1800,
            "prompt_usage_requests": 3,
            "completion_usage_requests": 3,
            "wall_clock_ms": 9500.0,
        },
        "attempt_history": [
            {"id": 1, "scenario": "S1:v1:E1", "trajectory": "B0", "number": 1, "state": "completed"},
            {"id": 2, "scenario": "S1:v1:E1", "trajectory": "B3", "number": 1, "state": "failed"},
        ],
        "matrices": {
            "S1:v1:E1": {
                "suite_metrics": {"wall_clock_ms": 8000.0},
                "frozen_case": {"current_question": "SECRET-PATIENT-NARRATIVE"},
                "trajectories": {
                    "B0": {
                        "trajectory_id": "B0",
                        "status": "completed",
                        "visible_events": 4,
                        "llm_calls": 1,
                        "retry_count": 0,
                        "prompt_tokens": 4000,
                        "completion_tokens": 450,
                        "known_prompt_tokens": 4000,
                        "known_completion_tokens": 450,
                        "prompt_usage_requests": 1,
                        "completion_usage_requests": 1,
                        "temporal_audit_passed": True,
                        "validation_telemetry": {
                            "first_attempt_calls": 1,
                            "first_attempt_valid": 1,
                            "first_attempt_candidate_citations": 4,
                            "first_attempt_valid_citations": 4,
                            "first_attempt_candidate_claims": 4,
                            "first_attempt_valid_claims": 4,
                        },
                        "model_calls": [{
                            "agent_id": "general_reviewer",
                            "http_attempts": [
                                {"attempt": 1, "error_code": None, "error_kind": None, "wall_clock_ms": 3000.0, "prompt_tokens": 4000, "completion_tokens": 450},
                            ],
                        }],
                    },
                    "B3": {
                        "trajectory_id": "B3",
                        "status": "failed",
                        "error_code": "LLM_INVALID_OUTPUT",
                        "visible_events": 4,
                        "llm_calls": 3,
                        "retry_count": 2,
                        "prompt_tokens": None,
                        "completion_tokens": None,
                        "known_prompt_tokens": 8000,
                        "known_completion_tokens": 1600,
                        "prompt_usage_requests": 2,
                        "completion_usage_requests": 2,
                        "temporal_audit_passed": True,
                        "validation_telemetry": {
                            "first_attempt_calls": 1,
                            "first_attempt_valid": 0,
                            "first_attempt_candidate_citations": 0,
                            "first_attempt_valid_citations": 0,
                            "first_attempt_candidate_claims": 0,
                            "first_attempt_valid_claims": 0,
                        },
                        "model_calls": [{
                            "agent_id": "oncology",
                            "http_attempts": [
                                {"attempt": 1, "error_code": "LLM_NETWORK_ERROR", "error_kind": "connect_error", "wall_clock_ms": 700.0, "prompt_tokens": None, "completion_tokens": None},
                                {"attempt": 2, "error_code": "LLM_INVALID_OUTPUT", "error_kind": "output_truncated", "wall_clock_ms": 4000.0, "prompt_tokens": 4000, "completion_tokens": 800},
                                {"attempt": 3, "error_code": "LLM_INVALID_OUTPUT", "error_kind": None, "wall_clock_ms": 4100.0, "prompt_tokens": 4000, "completion_tokens": 800, **extra_fields},
                            ],
                        }],
                    },
                },
            }
        },
    }
    archive_path.write_text(json.dumps(archive), encoding="utf-8")

    report = diagnose_llm_archive(archive_path)
    assert report["completion_token_cap_hits"] == 2
    assert report["confirmed_truncations"] == confirmed
    assert report["stop_validation_failures"] == expected_stop
    assert report["unconfirmed_cap_coincident_invalid_outputs"] == expected_unconfirmed
    assert report["invalid_output_finish_reasons"] == expected_counts
    assert sum(report["finish_reason_counts"].values()) == 4
    assert report["temporal_audit"]["passed_trajectories"] == 2
    assert report["temporal_audit"]["failed_trajectories"] == 0
    assert report["ledgers"]["cumulative_attempt_history"]["llm_calls"] == 5
    assert report["ledgers"]["latest_matrix"]["llm_calls"] == 4
    assert report["visible_event_buckets"]["4-7"]["cap_hits"] == 2
    assert any("max_tokens=800" in rec for rec in report["recommendations"])
    assert any("传输错误" in rec for rec in report["recommendations"])

    md = render_diagnostics_markdown(report)
    assert "SECRET-PATIENT-NARRATIVE" not in json.dumps(report)
    assert "SECRET-PATIENT-NARRATIVE" not in md

    out_json = tmp_path / "diag.json"
    out_md = tmp_path / "diag.md"
    monkeypatch.setattr(sys, "argv", [
        "diag", "--archive", str(archive_path), "--output-json", str(out_json), "--output-md", str(out_md),
    ])
    assert cli.main() == 0
    assert out_json.is_file() and out_md.is_file()

    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="归档"):
        diagnose_llm_archive(bad)
