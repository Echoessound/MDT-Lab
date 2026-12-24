"""Exercise the development-only planner end to end with temporary independent CSVs."""

import csv
import hashlib
import json
import sys

import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.schemas import ResearchCase
from scripts.plan_formal_experiment import main, render_report
from test_pilot_planning import pilot_batch


def test_cli_replays_the_originals_and_refuses_to_reuse_old_gold(pilot_batch, tmp_path, monkeypatch):
    cohort, archive = pilot_batch
    tasks, output = tmp_path / "tasks.jsonl", tmp_path / "plan"
    materials = [
        review_material(ResearchCase.model_validate(m["frozen_case"]), m["trigger_event_id"])
        for m in json.loads(archive.read_bytes())["matrices"].values()
    ]
    tasks.write_text("".join(json.dumps(item) + "\n" for item in materials))
    paths = [tmp_path / "a.csv", tmp_path / "b.csv"]
    for i, path in enumerate(paths):
        with path.open("w", newline="") as fp:
            writer = csv.DictWriter(fp, fieldnames=BLANK_COLUMNS)
            writer.writeheader()
            for row in materials:
                writer.writerow({
                    "scenario_id": row["scenario_id"], "input_sha256": row["input_sha256"],
                    "annotator_id": f"private_reader_{i}", "rationale": "private_reason",
                    "expected_decision": "NEED_MORE_INFORMATION", "required_agents": "surgery",
                })
    review = tmp_path / "review"
    assert build_blind_adjudication_bundle(tasks, paths, review)["gold_emitted"]
    consensus = review / "adjudication.jsonl"
    args = ["plan", "--cohort", str(cohort), "--archives", str(archive), "--review-tasks", str(tasks),
            "--rater-csv", str(paths[0]), "--rater-csv", str(paths[1]), "--annotations", str(consensus),
            "--output-dir", str(output)]
    monkeypatch.setattr(sys, "argv", args)
    assert main() == 0
    assert main() == 0
    files = {p.name: p.read_bytes() for p in output.iterdir()}
    plan = json.loads(files["pilot_plan.json"])
    report = files["pilot_report.md"].decode()
    assert plan["review_replay"]["consensus_sha256"] == hashlib.sha256(consensus.read_bytes()).hexdigest()
    assert plan["review_replay"]["cohens_kappa"] is None
    assert "review_originals_not_replayed" not in plan["unseal_gate"]["blockers"]
    assert "重现 3 条共识" in report and "κ 不适用" in report and "开发参考配对分析" in report
    assert plan["reference_analysis"]["overall"]["false_pass"]["constant_family_differences"] is True
    assert plan["precision"]["pilot_sd_paired_difference_families"] is None
    assert "各族差值相同" in report and "零宽区间不能证明等效" in report
    assert "private_" not in report + json.dumps(plan)
    assert plan["test_scenarios_evaluated"] == 0 and plan["unseal_gate"]["status"] == "locked"
    pinned_output = tmp_path / "pinned"
    report_sha = hashlib.sha256((review / "agreement_report.json").read_bytes()).hexdigest()
    pinned_args = [*args[:-1], str(pinned_output), "--expected-report-sha256", report_sha]
    monkeypatch.setattr(sys, "argv", pinned_args)
    assert main() == 0
    pinned = json.loads((pinned_output / "pilot_plan.json").read_bytes())
    assert pinned["review_replay"] == {**plan["review_replay"], "agreement_report_sha256": report_sha}
    assert report_sha in (pinned_output / "pilot_report.md").read_text()
    assert pinned["unseal_gate"]["pilot_plan_sha256"] != plan["unseal_gate"]["pilot_plan_sha256"]
    # Only the second reader's rationale changes. The consensus still replays byte-for-byte.
    paths[1].write_bytes(paths[1].read_bytes().replace(b"private_reason", b"private_revision"))
    unchanged_gold = consensus.read_bytes()
    assert build_blind_adjudication_bundle(tasks, paths, review)["gold_emitted"]
    assert consensus.read_bytes() == unchanged_gold
    rejected_output = tmp_path / "rejected"
    monkeypatch.setattr(sys, "argv", [*pinned_args, "--output-dir", str(rejected_output)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2 and not rejected_output.exists()
    monkeypatch.setattr(sys, "argv", args)
    # A new disagreement leaves the previous consensus file intact but unusable.
    paths[1].write_text(paths[1].read_text().replace("NEED_MORE_INFORMATION", "READY_FOR_REVIEW", 1))
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    assert files == {p.name: p.read_bytes() for p in output.iterdir()}
    with pytest.raises(ValueError, match="至少两份"):
        build_pilot_plan(cohort, [archive], annotations_path=consensus, review_tasks_path=tasks, rater_csvs=paths[:1])


def test_chair_cannot_rate_another_cutoff_in_the_same_batch(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    refs = tmp_path / "consensus.jsonl"
    rows = []
    for i, item in enumerate(json.loads(archive.read_bytes())["scenarios"]):
        chair, second = ("private_c", "private_b") if i else ("private_b", "private_c")
        rows.append({
            "scenario_id": item["scenario_id"], "input_sha256": item["blind_material_sha256"],
            "expected_decision": "NEED_MORE_INFORMATION", "required_agents": ["oncology"],
            "reference_source": "adjudicated_consensus", "protocol_version": "v1",
            "annotator_id": chair, "adjudicator_id": chair, "resolved_from_annotators": ["private_a", second],
        })
    refs.write_text("".join(json.dumps(item) + "\n" for item in rows))
    plan = build_pilot_plan(cohort, [archive], annotations_path=refs)
    assert "overlapping_review_roles" in plan["unseal_gate"]["blockers"]
    assert "兼任初标与仲裁" in render_report(plan)
    assert "private_" not in json.dumps(plan)
