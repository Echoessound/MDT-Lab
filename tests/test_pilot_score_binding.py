"""Bind offline development scoring to a reproduced G03 agreement and its G05 plan."""

import json
import shlex
import sys

import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS, build_blind_adjudication_bundle
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.schemas import ResearchCase
from scripts import build_repro_pack as pack
from scripts.plan_formal_experiment import publish_plan
from scripts.verify_repro_integrity import _check_pack
from test_batch_repro_extensions import FULL_FILES, PAPER_FILES
from test_pilot_planning import pilot_batch
from test_review_replay import _sha, _tree, _write_csv


@pytest.fixture
def reviewed_archive(pilot_batch, tmp_path):
    cohort, archive = pilot_batch
    materials = [
        review_material(ResearchCase.model_validate(matrix["frozen_case"]), matrix["trigger_event_id"])
        for matrix in json.loads(archive.read_bytes())["matrices"].values()
    ]
    tasks = tmp_path / "tasks.jsonl"
    tasks.write_text("".join(json.dumps(row) + "\n" for row in materials), encoding="utf-8")
    raters = [tmp_path / "a.csv", tmp_path / "b.csv"]
    for index, path in enumerate(raters):
        _write_csv(path, BLANK_COLUMNS, [
            {"scenario_id": row["scenario_id"], "input_sha256": row["input_sha256"],
             "annotator_id": f"private_reader_{index}", "rationale": "private_reason",
             "expected_decision": "NEED_MORE_INFORMATION", "required_agents": "surgery"}
            for row in materials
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

    full_dir = tmp_path / "full"
    contents = {p.name: p.read_bytes() for p in full_dir.iterdir()}
    assert expected.items() <= json.loads(contents["experiment_config.json"]).items()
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


@pytest.mark.parametrize("change", ["archive", "consensus", "plan", "duplicate_key", "no_originals"])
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
