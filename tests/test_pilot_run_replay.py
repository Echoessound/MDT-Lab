"""Keep the selected draw and request limit verifiable outside the organizer environment."""

import json
import shutil
import subprocess
import sys

import pytest

from mdt_demo.research.experiments import digest
from scripts.build_pilot_reader import publish_reader
from scripts.build_repro_pack import build_repro_pack
from scripts.replay_pilot_pack import replay_pack
from test_batch_repro_extensions import FULL_FILES, _jsonl
from test_pilot_pack_replay import _refresh_hashes, _run, pack, pilot_batch, reviewed_archive
from test_pilot_run_checkpoint import pilot_release, selected_batch, selected_pack
from test_review_replay import _sha, _tree


def test_older_pilot_pack_cannot_claim_precommitted_sampling(pack):
    assert "dev_run_usage" not in _run(pack)
    for flag in ("--expected-selection-sha256", "--expected-run-binding-sha256", "--expected-execution-plan-sha256"):
        _run(pack, flag, "a" * 64, code=2)


def test_selection_only_pack_cannot_claim_a_run_time_model_commitment(selected_pack):
    directory, plan = selected_pack
    assert "execution_plan_sha256" not in plan and "execution_plan_sha256" not in _run(directory)
    _run(directory, "--expected-execution-plan-sha256", "f" * 64, code=2)


@pytest.mark.parametrize("pilot_release", ["six-cells"], indirect=True)
def test_six_cells_at_planned_scale_with_interleaved_role_models(selected_pack, pilot_release):
    source, plan = selected_pack
    check = pilot_release["preflight"]
    assert check["by_history"] == {"1-3": 9, "4-8": 14, "9+": 5}
    assert check["request_limit"] == check["request_bounds"]["routed_request_bound"] == 1148
    assert check["request_bounds"]["default_request_limit"] == 1848
    assert plan["settings"]["interleave_methods"] and len(plan["settings"]["role_models"]) == 5
    assert len({tuple(r["trajectory_execution_order"]) for r in _jsonl(source / "run_index.jsonl")}) > 1
    replay = _run(source, "--expected-reproduce-sha256", _sha(source / "reproduce.md"),
                  "--expected-selection-sha256", check["selection_sha256"],
                  "--expected-run-binding-sha256", check["run_binding_sha256"])
    assert replay["method_rows"] == 196 and replay["scenario_count"] == replay["family_count"] == 28
    usage = replay["dev_run_usage"]
    assert usage["attempt_count"] == usage["latest_trajectory_count"] == 168
    cells = usage["execution_by_cell"]
    assert cells == plan["execution_by_cell"] and len(cells) == 6
    assert {(c["trigger_event_type"], c["history_band"]): c["planned_scenarios"] for c in cells} == {
        ("observation", "1-3"): 7, ("imaging", "4-8"): 7, ("treatment", "1-3"): 2,
        ("treatment", "4-8"): 5, ("follow_up", "4-8"): 2, ("follow_up", "9+"): 5,
    }
    assert all(c["all_completed_scenarios"] == c["planned_scenarios"] and not c["failed_role_calls"] for c in cells)
    for field in ("llm_calls", "prompt_tokens", "completion_tokens", "wall_clock_ms"):
        assert sum(c["cumulative_usage"][field] for c in cells) == usage["cumulative_usage"][field]


@pytest.mark.parametrize("selected_batch", ["failures"], indirect=True)
def test_failed_roles_are_counted_once_and_recovered_retries_only_cost_requests(selected_pack, tmp_path):
    source, plan = selected_pack
    replay = replay_pack(source)
    usage = replay["dev_run_usage"]
    assert usage["execution_by_cell"] == plan["execution_by_cell"]
    assert usage["cumulative_usage"]["retry_count"] == 1
    raw = json.loads((tmp_path / "batch" / "llm_paired_results.json").read_bytes())
    roles_failed = sum(t["failed_calls"] for m in raw["matrices"].values() for t in m["trajectories"].values())
    cells = usage["execution_by_cell"]
    assert sum(c["planned_scenarios"] for c in cells) == 8
    assert sum(c["failed_role_calls"]["LLM_AUTHENTICATION_ERROR"] for c in cells) == roles_failed
    assert sum(c["cumulative_usage"]["llm_calls"] for c in cells) == raw["suite_metrics"]["llm_calls"]
    for cell in cells:
        assert cell["all_completed_scenarios"] == cell["a3_b3_completed_scenarios"] == 0
        n = cell["planned_scenarios"]
        assert cell["trajectory_status_counts"] == {"completed": 4 * n, "failed": n, "incomplete": n}
        assert set(cell["failed_role_calls"]) == {"LLM_AUTHENTICATION_ERROR"}
        assert cell["cumulative_usage"]["prompt_tokens"] is None
    report = (tmp_path / "report" / "pilot_report.md").read_text()
    assert "LLM_AUTHENTICATION_ERROR" in report and "A3 和 B3 均完成" in report
    assert "private-" not in report + json.dumps(replay)


def test_changed_cell_count_in_rehashed_plan_cannot_replace_results(selected_pack, tmp_path):
    source, plan = selected_pack
    before = _tree(source)
    gate = plan.pop("unseal_gate")
    plan["execution_by_cell"][0]["all_completed_scenarios"] -= 1
    gate["pilot_plan_sha256"] = digest(plan)
    altered = tmp_path / "altered.json"
    altered.write_text(json.dumps({**plan, "unseal_gate": gate}))
    with pytest.raises(ValueError, match="分格"):
        build_repro_pack(output_dir=source, llm_archive=tmp_path / "batch" / "llm_paired_results.json",
                         annotations_path=tmp_path / "review" / "adjudication.jsonl",
                         pilot_plan_path=altered, full_repro_pack=True)
    assert before == _tree(source)


@pytest.mark.parametrize("selected_batch", ["interrupted"], indirect=True)
def test_reader_keeps_superseded_reservation_and_unknown_usage(selected_pack, pilot_release, tmp_path):
    source, plan = selected_pack
    directory = tmp_path / "independent"
    directory.mkdir()
    detached = directory / "pack"
    source.rename(detached)
    assert {p.name for p in detached.iterdir()} == FULL_FILES
    for key in ("directory", "cohort", "scope", "source"):
        original = pilot_release[key]
        original.rename(original.with_suffix(".unavailable"))
    for name in ("batch", "report", "review"):
        (tmp_path / name).rename(tmp_path / (name + ".unavailable"))
    reader = directory / "reader.pyz"
    publish_reader(reader)
    before = _tree(directory)
    check = pilot_release["preflight"]
    command = [sys.executable, "-I", "-B", "-S", reader.name, "--pack", detached.name,
               "--expected-reproduce-sha256", _sha(detached / "reproduce.md"),
               "--expected-selection-sha256", check["selection_sha256"].upper(),
               "--expected-run-binding-sha256", check["run_binding_sha256"]]
    result = subprocess.run(command, cwd=directory, capture_output=True, text=True, timeout=20, check=True)
    assert not result.stderr
    replay = json.loads(result.stdout)
    assert replay["external_selection_checked"] is replay["external_run_binding_checked"] is True
    usage = replay["dev_run_usage"]
    assert usage["attempt_count"] == 49 and usage["latest_trajectory_count"] == 48
    assert usage["unconfirmed_http_attempts"] == 1
    latest, cumulative = usage["latest_usage"], usage["cumulative_usage"]
    assert latest == plan["latest_usage"] and cumulative == plan["cumulative_usage"]
    assert cumulative["llm_calls"] == latest["llm_calls"] + 1
    for side in ("prompt", "completion"):
        assert cumulative[side + "_tokens"] is None
        assert cumulative["known_" + side + "_tokens"] == latest[side + "_tokens"] > 0
    assert all(value not in result.stdout for value in (
        "private-", "SYN_EVT_", "synthetic_reader_", "synthetic_reason", str(tmp_path), "a3" * 32,
    ))
    records = (detached / "run_index.jsonl").read_text()
    assert all(key not in records for key in (
        '"input"', '"error"', '"started"', '"ended"', "offline-selection-fixture", "synthetic_reader_",
    ))
    for i in (-1, -3):
        wrong = command.copy()
        wrong[i] = "private-invalid"
        failure = subprocess.run(wrong, cwd=directory, capture_output=True, text=True, timeout=20)
        assert failure.returncode == 2 and not failure.stdout
        assert failure.stderr and "private-" not in failure.stderr and "Traceback" not in failure.stderr
    assert before == _tree(directory)


def _rewrite(directory, mutate, *, sync_settings=False):
    config = directory / "experiment_config.json"
    settings = json.loads(config.read_bytes())
    summary = json.loads((directory / "statistics_summary.json").read_bytes())
    entry, = settings["source_archives"]
    runs = _jsonl(directory / "run_index.jsonl")
    scenarios = _jsonl(directory / "scenario_manifest.jsonl")
    mutate(entry, runs, scenarios, summary["provenance"]["dev_run_usage"])
    if sync_settings:
        for key in ("role_models", "heterogeneous_roles", "interleave_methods", "rule_hints_mode"):
            settings[key] = entry[key]
    # Alter both copies and refresh all ordinary hashes so only the semantic checks can fail.
    summary["provenance"]["archive"] = {k: v for k, v in entry.items()
                                         if k not in ("scenario_ids", "execution_source", "results_sha256")}
    config.write_text(json.dumps(settings))
    for name, rows in (("run_index", runs), ("scenario_manifest", scenarios)):
        (directory / (name + ".jsonl")).write_text("".join(json.dumps(row) + "\n" for row in rows))
    _refresh_hashes(directory, summary)


def test_matched_copies_and_regenerated_hashes_still_require_valid_selection_and_meter(selected_pack, tmp_path):
    source, _ = selected_pack
    result = replay_pack(source)
    assert result["external_run_binding_checked"] is result["external_selection_checked"] is False
    for fault in ("source", "order", "limit", "too_high", "bool", "missing", "repeat", "retries", "warning",
                  "visible", "unknown", "receipt", "tokens", "elapsed", "state", "duplicate", "omitted", "b2",
                  "extra", "total", "calls", "id", "cell", "failure", "private_code"):
        def corrupt(entry, runs, scenarios, usage):
            dataset = entry["dataset"]
            binding = dataset["dev_selection"]
            items = runs[0]["attempts"]
            row = items[0]
            if fault == "source":
                dataset["source"] = "seed"
            elif fault == "order":
                dataset["scenario_filter"].reverse()
            elif fault in ("limit", "too_high", "bool"):
                binding["request_limit"] = {"limit": 0, "too_high": 529, "bool": True}[fault]
            elif fault == "missing":
                del dataset["dev_selection"]
            elif fault == "repeat":
                entry["repeat_index"] = 2
            elif fault == "retries":
                entry["transport_retries"] = True
            elif fault == "warning":
                scenarios[0]["temporal_audit_warnings"].append("same_day_ordering_notice")
            elif fault == "visible":
                scenarios[0]["blind_material_sha256"] = "f" * 64
            elif fault == "unknown":
                row["unconfirmed"] = 1
            elif fault == "receipt":
                row["prompt_usage_requests"] += 1
            elif fault == "tokens":
                row["known_completion_tokens"] += 1
            elif fault == "elapsed":
                row["elapsed_us"] += 1000
            elif fault == "state":
                row["state"] = "failed"
            elif fault == "duplicate":
                items.append(row.copy())
            elif fault == "omitted":
                items.pop()
            elif fault == "b2":
                row["trajectory"] = "B2"
            elif fault == "extra":
                row["payload"] = "private-invalid"
            elif fault == "total":
                entry["suite_metrics"]["llm_calls"] += 1
            elif fault == "calls":
                row["llm_calls"] += 1
            elif fault == "cell":
                usage["execution_by_cell"][0]["a3_b3_completed_scenarios"] = 0
            elif fault in ("failure", "private_code"):
                code = "LLM_TIMEOUT" if fault == "failure" else "private-code"
                runs[0]["trajectory_failures"]["A3"][code] = 1
            else:
                row["id"] = items[-1]["id"]

        target = shutil.copytree(source, tmp_path / fault)
        _rewrite(target, corrupt)
        with pytest.raises(ValueError):
            replay_pack(target)


@pytest.mark.parametrize("pilot_release", ["six-cells"], indirect=True)
def test_reader_recomputes_seeded_order_and_role_consistency(selected_pack, tmp_path):
    source, _ = selected_pack
    for fault in ("seed", "bool_seed", "missing_order", "wrong_order", "swap_ids", "swap_attempts",
                  "other_scenario", "roles", "heterogeneous", "flag", "changed_hints", "role_config"):
        def corrupt(entry, runs, scenarios, usage):
            first = runs[0]
            items = first["attempts"]
            if fault == "seed":
                entry["interleave_seed"] += 1
            elif fault == "bool_seed":
                entry["interleave_seed"] = True
            elif fault == "missing_order":
                first["trajectory_execution_order"] = None
            elif fault == "wrong_order":
                first["trajectory_execution_order"].reverse()
            elif fault == "swap_ids":
                items[0]["id"], items[1]["id"] = items[1]["id"], items[0]["id"]
            elif fault == "swap_attempts":
                items[0], items[1] = items[1], items[0]
                items[0]["id"], items[1]["id"] = items[1]["id"], items[0]["id"]
            elif fault == "other_scenario":
                for a, b in zip(items, runs[1]["attempts"], strict=True):
                    a["id"], b["id"] = b["id"], a["id"]
            elif fault == "roles":
                del entry["role_models"]["surgery"]
            elif fault == "heterogeneous":
                entry["heterogeneous_roles"] = False
            elif fault == "flag":
                entry["interleave_methods"] = 1
            elif fault == "changed_hints":
                entry["rule_hints_mode"] = "off" if entry["rule_hints_mode"] == "on" else "on"
            else:
                entry["role_models"]["pathology"]["model"] = "other-model"

        target = shutil.copytree(source, tmp_path / fault)
        _rewrite(target, corrupt, sync_settings=fault not in ("changed_hints", "role_config"))
        with pytest.raises(ValueError):
            replay_pack(target)


def test_external_preflight_detects_in_bounds_budget_change(selected_pack, pilot_release):
    source, _ = selected_pack
    check = pilot_release["preflight"]

    def change(entry, runs, scenarios, usage):
        entry["dataset"]["dev_selection"]["request_limit"] += 1
        usage["request_slots_remaining"] += 1

    _rewrite(source, change)
    assert replay_pack(source, expected_selection_sha256=check["selection_sha256"])["passed"]
    with pytest.raises(ValueError, match="运行前摘要"):
        replay_pack(source, expected_run_binding_sha256=check["run_binding_sha256"])
