"""Bind offline development scoring to a reproduced G03 agreement and its G05 plan."""

import csv
import json
import shlex
import sys

import pytest

from mdt_demo.research import evaluation
from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.experiments import digest
from mdt_demo.research.pilot_endpoints import analyze_scored_references
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.schemas import ResearchCase
from scripts import build_repro_pack as pack
from scripts.plan_formal_experiment import publish_plan
from scripts.verify_repro_integrity import _check_pack
from test_batch_repro_extensions import FULL_FILES, PAPER_FILES
from test_pilot_planning import pilot_batch
from test_review_replay import _sha, _tree, _write_csv


@pytest.fixture
def reviewed_archive(pilot_batch, tmp_path, request):
    cohort, archive = pilot_batch
    materials = [
        review_material(ResearchCase.model_validate(matrix["frozen_case"]), matrix["trigger_event_id"])
        for matrix in json.loads(archive.read_bytes())["matrices"].values()
    ]
    tasks = tmp_path / "tasks.jsonl"
    tasks.write_text("".join(json.dumps(row) + "\n" for row in materials), encoding="utf-8")
    labels = getattr(request, "param", ["NEED_MORE_INFORMATION"] * len(materials))
    raters = [tmp_path / "a.csv", tmp_path / "b.csv"]
    for index, path in enumerate(raters):
        _write_csv(path, BLANK_COLUMNS, [
            {"scenario_id": row["scenario_id"], "input_sha256": row["input_sha256"],
             "annotator_id": f"private_reader_{index}", "rationale": "private_reason",
             "expected_decision": label, "required_agents": "surgery"}
            for row, label in zip(materials, labels, strict=True)
        ])
    review = tmp_path / "review"
    assert build_blind_adjudication_bundle(tasks, raters, review)["gold_emitted"]
    consensus = review / "adjudication.jsonl"
    plan = build_pilot_plan(
        cohort, [archive], annotations_path=consensus, review_tasks_path=tasks, rater_csvs=raters,
        expected_report_sha256=_sha(review / "agreement_report.json"),
    )
    assert plan["test_scenarios_evaluated"] == 0 and plan["unseal_gate"]["status"] == "locked"
    location = tmp_path / "pilot plan"
    publish_plan(location, plan)
    return {"llm_archive": archive, "annotations_path": consensus, "pilot_plan_path": location / "pilot_plan.json"}


def test_bound_paper_tables_and_full_pack_reproduce_the_same_inputs(reviewed_archive, tmp_path, monkeypatch):
    inputs = reviewed_archive
    plan = json.loads(inputs["pilot_plan_path"].read_bytes())
    expected = {
        "pilot_plan_sha256": plan["unseal_gate"]["pilot_plan_sha256"],
        "agreement_report_sha256": _sha(tmp_path / "review/agreement_report.json"),
        "annotations_sha256": _sha(inputs["annotations_path"]),
    }
    for full, names in [(False, PAPER_FILES), (True, FULL_FILES)]:
        output = tmp_path / ("full" if full else "tables")
        pack.build_repro_pack(output_dir=output, full_repro_pack=full, **inputs)
        assert {p.name for p in output.iterdir()} == names
        stats = json.loads((output / "statistics_summary.json").read_bytes())
        assert expected.items() <= stats["provenance"].items()
        analysis = {k: v for k, v in plan["reference_analysis"].items() if k != "implementation_sha256"}
        assert stats["reference_analysis"] == analysis
        assert stats["provenance"]["reference_analysis_sha256"] == digest(analysis)

    full_dir = tmp_path / "full"
    contents = {p.name: p.read_bytes() for p in full_dir.iterdir()}
    assert expected.items() <= json.loads(contents["experiment_config.json"]).items()
    assert json.loads(contents["experiment_config.json"])["reference_analysis_sha256"] == digest(analysis)
    assert all(b"private_reader_" not in raw and b"private_reason" not in raw for raw in contents.values())
    command = next(shlex.split(line) for line in contents["reproduce.md"].decode().splitlines()
                   if "scripts/build_repro_pack.py" in line)
    assert command[command.index("--pilot-plan") + 1] == str(inputs["pilot_plan_path"].resolve())
    replay = tmp_path / "replayed"
    command[command.index("--output-dir") + 1] = str(replay)
    monkeypatch.setenv("SOURCE_DATE_EPOCH", command[1].split("=", 1)[1])
    monkeypatch.setattr(sys, "argv", command[command.index("scripts/build_repro_pack.py"):])
    assert pack.main() == 0
    assert {p.name: p.read_bytes() for p in replay.iterdir()} == contents
    assert _check_pack(replay) == _sha(replay / "reproduce.md")
    stats_path = replay / "statistics_summary.json"
    changed = json.loads(stats_path.read_bytes())
    changed["provenance"]["agreement_report_sha256"] = "0" * 64
    stats_path.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match="agreement_report_sha256"):
        _check_pack(replay)


@pytest.mark.parametrize("change", ["archive", "consensus", "plan", "duplicate_key", "no_originals", "denominator",
                                    "model_input", "valid_opinions"])
def test_binding_mismatch_stops_before_replacing_existing_results(reviewed_archive, pilot_batch, tmp_path, change):
    inputs = reviewed_archive
    output = tmp_path / "existing"
    pack.build_repro_pack(output_dir=output, **inputs)
    plan_path = inputs["pilot_plan_path"]
    if change == "archive":
        archive = inputs["llm_archive"]
        archive.write_bytes(archive.read_bytes() + b"\n")
    elif change == "consensus":
        consensus = inputs["annotations_path"]
        consensus.write_bytes(consensus.read_bytes().replace(b"\n", b"\r\n"))
    elif change == "plan":
        plan = json.loads(plan_path.read_bytes())
        plan["request_budget"] = 100
        plan_path.write_text(json.dumps(plan))
    elif change == "duplicate_key":
        plan_path.write_bytes(b'{"scenario_count": 0,' + plan_path.read_bytes()[1:])
    elif change in ("denominator", "model_input", "valid_opinions"):
        plan = json.loads(plan_path.read_bytes())
        gate = plan.pop("unseal_gate")
        if change == "denominator":
            plan["reference_analysis"]["overall"]["false_pass"]["B3"]["observed_outputs"] -= 1
        else:
            archive = inputs["llm_archive"]
            data = json.loads(archive.read_bytes())
            matrix = next(iter(data["matrices"].values()))
            if change == "model_input":
                matrix["trajectories"]["B3"]["model_calls"][0]["input"]["current_question"] += " changed"
            else:
                next(m for m in matrix["methods"] if m["method_id"] == "B3")["valid_opinions"] = 0
            archive.write_text(json.dumps(data))
            plan["source_archives"][0]["sha256"] = _sha(archive)
        gate["pilot_plan_sha256"] = digest(plan)
        plan_path.write_text(json.dumps({**plan, "unseal_gate": gate}))
    else:
        cohort, archive = pilot_batch
        exploratory = build_pilot_plan(cohort, [archive], annotations_path=inputs["annotations_path"])
        plan_path.write_text(json.dumps(exploratory))

    before = _tree(tmp_path)
    with pytest.raises(ValueError):
        pack.build_repro_pack(output_dir=output, full_repro_pack=True, **inputs)
    assert _tree(tmp_path) == before


def test_pilot_plan_requires_archive_mode(tmp_path):
    output = tmp_path / "output"
    with pytest.raises(ValueError, match="--llm-archive"):
        pack.build_repro_pack(output_dir=output, pilot_plan_path=tmp_path / "unused.json")
    assert not output.exists()


def test_publication_cannot_overwrite_the_pilot_plan(reviewed_archive, tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    plan = output / "experiment_config.json"
    plan.write_bytes(reviewed_archive["pilot_plan_path"].read_bytes())
    before = _tree(output)
    inputs = {**reviewed_archive, "pilot_plan_path": plan}
    with pytest.raises(ValueError):
        pack.build_repro_pack(output_dir=output, full_repro_pack=True, **inputs)
    assert _tree(output) == before


@pytest.mark.parametrize("pilot_batch", ["failed"], indirect=True)
def test_failed_shared_trajectory_does_not_inflate_pair_coverage(reviewed_archive, tmp_path):
    output = tmp_path / "no-output"
    pack.build_repro_pack(output_dir=output, full_repro_pack=True, include_evidence_ablation=True, **reviewed_archive)
    stats = json.loads((output / "statistics_summary.json").read_bytes())
    safety = stats["reference_analysis"]["overall"]["false_pass"]
    assert safety["planned_scenarios"] == safety["unpaired_scenarios"] == 3
    assert safety["planned_families"] == 2 and safety["eligible_families"] == 0
    assert safety["planned_difference_bounds"] == {"low": -1, "high": 1}
    assert safety["ci_low"] is safety["ci_high"] is None
    with (output / "scores.csv").open(newline="") as stream:
        paired = [row for row in csv.DictReader(stream) if row["method_id"] in {"B2", "B3"}]
    assert len(paired) == 6 and all(not r["final_decision"] and r["status"] == "failed" for r in paired)
    for mid in ("B2", "B3"):
        method = next(m for m in stats["methods"] if m["method_id"] == mid)
        assert method["no_output_count"] == safety[mid]["no_output"] == 3
        assert method["evaluable_false_pass_denominator"] == safety[mid]["observed_outputs"] == 0
        assert method["evaluable_false_pass_rate"] is safety[mid]["errors_per_observed"] is None
    runs = [json.loads(line) for line in (output / "run_index.jsonl").read_text().splitlines()]
    assert all(row["b3_decision"] is None and row["b3_recorded_decision"] == "DEFER_DECISION" for row in runs)
    a5 = stats["provenance"]["evidence_ablation"]
    assert a5["no_valid_opinion_scenarios"] == a5["decision_counts"]["DEFER_DECISION"] == 3
    contrast = next(c for c in stats["paired_statistics"]["contrasts"] if c["contrast_id"] == "B3_vs_A5")
    assert contrast["metric_denominator"] == 3 and contrast["metric_numerator"] == 0


@pytest.mark.parametrize("pilot_batch", ["incomplete"], indirect=True)
def test_partial_shared_trajectory_remains_observed_but_unpaired(reviewed_archive, tmp_path):
    output = tmp_path / "partial"
    pack.build_repro_pack(output_dir=output, **reviewed_archive)
    stats = json.loads((output / "statistics_summary.json").read_bytes())
    overall = stats["reference_analysis"]["overall"]
    safety = overall["false_pass"]
    assert safety["status_counts"] == {"incomplete": 3}
    assert safety["B2"]["observed_outputs"] == safety["B3"]["observed_outputs"] == 3
    assert safety["B2"]["no_output"] == safety["B3"]["no_output"] == 0
    assert safety["paired_scenarios"] == overall["routing"]["paired_scenarios"] == 0
    assert safety["planned_difference_bounds"] == {"low": -1, "high": 1}


def test_empty_required_roles_leave_safety_pairs_eligible(pilot_batch):
    # Exercise the scoring layer directly. Independent CSV raters must still specify a role.
    _, archive = pilot_batch
    sid, matrix = next(iter(json.loads(archive.read_bytes())["matrices"].items()))
    case = ResearchCase.model_validate(matrix["frozen_case"])
    results = evaluation.evaluate_library(
        [case], trigger_scope="archived", matrices={sid: matrix},
        annotations={sid: {"expected_decision": "READY_FOR_REVIEW", "required_agents": []}},
    )
    overall = analyze_scored_references(results["scores_csv"], {sid: "seed"})["overall"]
    assert overall["over_deferral"]["paired_scenarios"] == overall["routing"]["empty_required_sets"] == 1
    assert overall["routing"]["paired_scenarios"] == 0
    assert overall["routing"]["B3_minus_A3_recall"]["mean_family_difference"] is None


def test_scoring_rechecks_the_serialized_rows_before_publication(reviewed_archive, tmp_path, monkeypatch):
    original = evaluation._build_scores_csv

    def changed(rows):
        return original([{**r, "agent_calls": r["agent_calls"] + (r["method_id"] == "A3")} for r in rows])

    monkeypatch.setattr(evaluation, "_build_scores_csv", changed)
    target = tmp_path / "altered"
    with pytest.raises(ValueError, match="评分表复算"):
        pack.build_repro_pack(output_dir=target, **reviewed_archive)
    assert not target.exists()


@pytest.mark.parametrize("fault", ["analysis", "config", "missing"])
def test_pack_rejects_changed_analysis_after_outer_hashes_are_refreshed(reviewed_archive, tmp_path, fault):
    from test_verify_repro_integrity import _rewrite_sibling_hashes

    output = tmp_path / "pack"
    pack.build_repro_pack(output_dir=output, full_repro_pack=True, **reviewed_archive)
    path = output / ("experiment_config.json" if fault == "config" else "statistics_summary.json")
    data = json.loads(path.read_bytes())
    if fault == "analysis":
        data["reference_analysis"]["overall"]["false_pass"]["eligible_families"] += 1
    elif fault == "config":
        data["reference_analysis_sha256"] = "a" * 64
    else:
        del data["reference_analysis"]
    path.write_text(json.dumps(data))
    _rewrite_sibling_hashes(output, "archive-dataset-manifest-v1")
    with pytest.raises(ValueError, match="reference_analysis"):
        _check_pack(output)
