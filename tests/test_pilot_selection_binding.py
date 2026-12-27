"""The precommitted dev draw is a different object from the whole-family scope."""

import hashlib
import json
import sys

import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_split import scenario_manifest_lines
from mdt_demo.research.experiments import digest
from mdt_demo.research.llm_checkpoint import RESULTS
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.schemas import ResearchCase
from scripts import plan_formal_experiment as planner, run_llm_benchmark as benchmark
from scripts.build_repro_pack import build_repro_pack
from test_pilot_planning import pilot_batch
from test_review_replay import _sha, _tree, _write_csv


def _manifest(rows):
    return hashlib.sha256("".join(scenario_manifest_lines(rows)).encode()).hexdigest()


@pytest.fixture
def selected(pilot_batch, tmp_path, monkeypatch):
    # Reuse the fixture's offline provider and split, but run exactly one cutoff
    # per family, in two separate batches supplied to the planner in reverse order.
    cohort, original = pilot_batch
    parent = cohort / "scenario_manifest.jsonl"
    dev = [json.loads(line) for line in parent.read_bytes().splitlines() if json.loads(line)["split"] == "dev"]
    rows = [dev[0], dev[-1]]
    scope = tmp_path / "scope.jsonl"
    scope.write_text("".join(scenario_manifest_lines(dev)))
    archives, materials = [], []
    for i, row in enumerate(rows):
        directory = tmp_path / f"private_batch_{i}"
        monkeypatch.setattr(sys, "argv", [
            "benchmark", "--mode", "paired", "--base-url", "https://fixture.example.com/v1",
            "--model", "fixture", "--sleep-seconds", "0", "--output-dir", str(directory),
            "--frozen-cohort", str(cohort), "--split-filter", "dev", "--scenario-id", row["scenario_id"],
        ])
        assert benchmark.main() == 0
        archive = directory / RESULTS
        archives.append(archive)
        matrix = json.loads(archive.read_bytes())["matrices"][row["scenario_id"]]
        materials.append(review_material(ResearchCase.model_validate(matrix["frozen_case"]), matrix["trigger_event_id"]))
    tasks = tmp_path / "dev_tasks.jsonl"
    tasks.write_text("".join(json.dumps(m) + "\n" for m in materials))
    design = {
        "protocol_version": "acrin-dev-draw-v1", "families": len(rows), "split": "dev",
        "seed_sha256": digest("synthetic seed"), "feasible_assignments": "17", "draw_space_size": "17",
        "algorithm": "uniform_family_assignment_then_uniform_cutoff_v1",
        "dataset_sha256": _sha(cohort / "dataset_manifest.json"), "scope_sha256": _sha(scope),
        "parent_scenarios_sha256": _sha(parent),
    }
    selection = {
        "protocol_version": "acrin-dev-selection-v1", "design": design, "design_sha256": digest(design),
        "scenario_ids": [row["scenario_id"] for row in rows], "selected_scenario_manifest_sha256": _manifest(rows),
        # Synthetic commitments only. The planner does not open ZIPs or replay the draw.
        "assignment_rank": "0",
        "artifact_sha256": {"dev_tasks.jsonl": _sha(tasks), "ACRIN_pilot_A.zip": digest("packet A"),
                            "ACRIN_pilot_B.zip": digest("packet B")},
    }
    path = tmp_path / "private_selection.json"
    path.write_text(json.dumps(selection))
    options = dict(scope_manifest=scope, selection_path=path, expected_selection_sha256=_sha(path))
    return cohort, archives[::-1], options, tasks, dev, original


def test_cli_binds_complete_draw_in_parent_order_without_disclosing_list(selected, tmp_path, monkeypatch, capsys):
    cohort, archives, options, tasks, dev, original = selected
    path = options["selection_path"]
    output = tmp_path / "pilot"
    args = ["plan", "--cohort", str(cohort), "--archives", *map(str, archives),
            "--scope-manifest", str(options["scope_manifest"]), "--selection", str(path),
            "--expected-selection-sha256", _sha(path), "--output-dir", str(output), "--require-review-ready"]
    monkeypatch.setattr(sys, "argv", args)
    capsys.readouterr()
    assert planner.main() == 3
    captured = capsys.readouterr()
    plan = json.loads((output / "pilot_plan.json").read_bytes())
    report = (output / "pilot_report.md").read_text()
    selection = json.loads(path.read_bytes())
    assert plan["dev_selection"] == {
        "selection_sha256": _sha(path), "design_sha256": digest(selection["design"]),
        "selected_scenario_manifest_sha256": _manifest([dev[0], dev[-1]]),
    }
    assert _sha(path) in report and "prepare_acrin_pilot.py verify" in report
    assert "independent_dev_references_incomplete" in plan["unseal_gate"]["blockers"]
    assert plan["family_count"] == plan["scenario_count"] == 2 and plan["test_scenarios_evaluated"] == 0
    assert digest({k: v for k, v in plan.items() if k != "unseal_gate"}) == plan["unseal_gate"]["pilot_plan_sha256"]
    assert all(marker not in captured.out + captured.err + report + json.dumps(plan)
               for marker in (str(tmp_path), "private_", "LUNG-SYN-"))
    assert "dev_selection" not in build_pilot_plan(cohort, archives, scope_manifest=options["scope_manifest"])
    with pytest.raises(ValueError, match="未覆盖"):
        build_pilot_plan(cohort, archives[:1], **options)
    with pytest.raises(ValueError, match="范围以外"):
        build_pilot_plan(cohort, [original], **options)
    with pytest.raises(ValueError, match="重复截点"):
        build_pilot_plan(cohort, archives + archives[:1], **options)
    # A newline changes the externally pinned release despite identical parsed JSON.
    path.write_bytes(path.read_bytes() + b"\n")
    before = _tree(tmp_path)
    with pytest.raises(SystemExit) as exc:
        planner.main()
    assert exc.value.code == 2 and _tree(tmp_path) == before
    stderr = capsys.readouterr().err
    assert "摘要" in stderr and "private_" not in stderr and str(tmp_path) not in stderr


def test_scope_digest_and_manifest_must_match_even_with_new_external_hash(selected):
    cohort, archives, options, _, dev, _ = selected
    path = options["selection_path"]
    raw = path.read_bytes()
    for name in ("selection_path", "expected_selection_sha256", "scope_manifest"):
        with pytest.raises(ValueError, match="--selection|--scope-manifest"):
            build_pilot_plan(cohort, archives, **{k: v for k, v in options.items() if k != name})

    def reject(data):
        path.write_bytes(data)
        with pytest.raises(ValueError, match="开发选样"):
            build_pilot_plan(cohort, archives, **{**options, "expected_selection_sha256": _sha(path)})

    reject(b'{"design": {},' + raw[1:])
    reject(raw.replace(b'"families": 2', b'"families": 2, "families": 2'))
    row = json.loads(raw)
    for key in ("protocol_version", "design_sha256", "selected_scenario_manifest_sha256"):
        reject(json.dumps({**row, key: "0" * 64}).encode())
    for key in ("protocol_version", "scope_sha256", "dataset_sha256", "parent_scenarios_sha256", "families"):
        design = {**row["design"], key: 2.0 if key == "families" else "0" * 64}
        reject(json.dumps({**row, "design": design, "design_sha256": digest(design)}).encode())
    for bad in ({}, {"dev_tasks.jsonl": 0}, {"dev_tasks.jsonl": "z" * 64}):
        reject(json.dumps({**row, "artifact_sha256": bad}).encode())
    for rows in ([dev[-1], dev[0]], [dev[0], dev[0]], [dev[0], dev[1]]):
        # Keep the hash internally consistent, including for two cutoffs from one family.
        reject(json.dumps({**row, "scenario_ids": [r["scenario_id"] for r in rows],
                           "selected_scenario_manifest_sha256": _manifest(rows)}).encode())
    reject(json.dumps({**row, "scenario_ids": [row["scenario_ids"][0], "private_outside"]}).encode())


def test_draw_metadata_checked_even_with_refreshed_digests(selected):
    cohort, archives, options, *_ = selected
    path = options["selection_path"]
    original = json.loads(path.read_bytes())
    equal = {"algorithm": "equal_family_marginals_then_uniform_cutoff_v1",
             "eligible_families": 20, "draw_space_size": "10"}

    def plan(**changes):
        design = changes.get("design", original["design"])
        path.write_text(json.dumps({**original, **changes, "design_sha256": digest(design)}))
        return build_pilot_plan(cohort, archives, **{**options, "expected_selection_sha256": _sha(path)})

    def reject(**changes):
        with pytest.raises(ValueError, match="开发选样"):
            plan(**changes)

    for key, bad_values in {
        "split": ("test", "unspecified", None),
        "seed_sha256": (None, "", "a" * 63, "F" * 64, "g" * 64),
        "algorithm": ("unspecified", None),
        "draw_space_size": (None, "16", "18", 17),
        "feasible_assignments": (True, 1, "0", "01", "-1", "1.0", "７"),
    }.items():
        for value in bad_values:
            reject(design={**original["design"], key: value})
    for value in (True, None, 1, "-1", "+1", " 1", "1 ", "1.0", "00", "01", "７", "17", "100"):
        reject(assignment_rank=value)
    for key in original["artifact_sha256"]:
        artifacts = original["artifact_sha256"].copy()
        del artifacts[key]
        reject(artifact_sha256=artifacts)
        reject(artifact_sha256={**artifacts, key: "A" * 64})
    reject(artifact_sha256={**original["artifact_sha256"], "unexpected": digest("unexpected")})
    for value in (None, 1, "0", "01", "1.0", "３"):
        reject(design={**original["design"], **equal, "draw_space_size": value})
    for invalid in (None, True, 1, 20.0, 21):
        reject(design={**original["design"], **equal, "eligible_families": invalid})
    for mode in ({}, equal):
        incomplete = {**original["design"], **mode}
        del incomplete["draw_space_size"]
        reject(design=incomplete)
    reject(design={**original["design"], **equal}, assignment_rank="10")
    reject(design={**original["design"], **equal, "feasible_assignments": "7"}, assignment_rank="7")
    assert plan(assignment_rank="16")["scenario_count"] == 2
    assert plan(design={**original["design"], **equal}, assignment_rank="9")["scenario_count"] == 2


def test_review_originals_and_scoring_follow_the_same_draw(selected, tmp_path):
    cohort, archives, options, tasks, dev, _ = selected
    raters = [tmp_path / "a.csv", tmp_path / "b.csv"]
    for i, path in enumerate(raters):
        _write_csv(path, BLANK_COLUMNS, [
            {"scenario_id": row["scenario_id"], "input_sha256": row["blind_material_sha256"],
             "annotator_id": f"private_reader_{i}", "rationale": "private_reason",
             "expected_decision": "NEED_MORE_INFORMATION", "required_agents": "surgery"}
            for row in [dev[0], dev[-1]]
        ])
    review = tmp_path / "review"
    assert build_blind_adjudication_bundle(tasks, raters, review)["gold_emitted"]
    ref = review / "adjudication.jsonl"
    originals = dict(annotations_path=ref, rater_csvs=raters, review_tasks_path=tasks,
                     expected_report_sha256=_sha(review / "agreement_report.json"))
    plan = build_pilot_plan(cohort, archives, **options, **originals)
    unpinned = {k: v for k, v in originals.items() if k != "expected_report_sha256"}
    exploratory = build_pilot_plan(cohort, archives, **options, **unpinned)
    assert exploratory["unseal_gate"]["status"] == "locked"
    assert "selection_review_report_not_verified" in exploratory["unseal_gate"]["blockers"]
    assert "selection_review_report_not_verified" not in plan["unseal_gate"]["blockers"]
    assert "--expected-report-sha256" in planner.render_report(exploratory)
    assert exploratory["reference_analysis"] == plan["reference_analysis"]
    legacy = build_pilot_plan(cohort, archives, **unpinned)
    assert "selection_review_report_not_verified" not in legacy["unseal_gate"]["blockers"]
    assert plan["review_replay"]["tasks_sha256"] == _sha(tasks)
    assert plan["annotated_scenarios"] == 2
    out = tmp_path / "plan"
    planner.publish_plan(out, plan)
    pack = tmp_path / "score"
    build_repro_pack(output_dir=pack, llm_archive=archives, annotations_path=ref,
                     pilot_plan_path=out / "pilot_plan.json", full_repro_pack=True)
    assert json.loads((pack / "experiment_config.json").read_bytes())["pilot_plan_sha256"] == (
        plan["unseal_gate"]["pilot_plan_sha256"])
    refs = [json.loads(line) for line in ref.read_bytes().splitlines()]
    extra = {**refs[0], **{k: dev[1][k] for k in ("scenario_id", "case_id", "case_version", "trigger_event_id")},
             "input_sha256": dev[1]["blind_material_sha256"]}
    for rows in (refs[:1], [*refs, extra], [refs[0], extra]):
        altered = tmp_path / "different.jsonl"
        altered.write_text("".join(json.dumps(r) + "\n" for r in rows))
        with pytest.raises(ValueError, match="完整且仅覆盖"):
            build_pilot_plan(cohort, archives, annotations_path=altered, **options)
    tasks.write_bytes(tasks.read_bytes().replace(b"\n", b"\r\n"))
    assert build_blind_adjudication_bundle(tasks, raters, review)["gold_emitted"]
    originals["expected_report_sha256"] = _sha(review / "agreement_report.json")
    with pytest.raises(ValueError, match="任务摘要"):
        build_pilot_plan(cohort, archives, **options, **originals)
