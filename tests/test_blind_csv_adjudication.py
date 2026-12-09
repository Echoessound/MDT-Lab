import csv
import json
import sys

import pytest

from mdt_demo.research.blind_csv import load_blind_tasks
from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort
from mdt_demo.research.experiments import load_cases
from mdt_demo.research.provider import RunLLM
from scripts import (
    adjudicate_blind_review as adj_cli,
    build_repro_pack as pack,
    export_blind_tasks as exporter,
    run_llm_benchmark as batch,
)
from test_research_plan_milestones import _public_resolver, _smart_llm_transport


def _write_csv(path, fieldnames, rows):
    with path.open("w", encoding="utf-8", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def _filled_rows(blank_rows, tasks, annotator_id, *, decision_override=None):
    rows = []
    for idx, row in enumerate(blank_rows):
        sid = row["scenario_id"]
        first_ev = tasks[sid]["events"][0]
        first_key = next(iter(first_ev["facts"]))
        eid = f"{first_ev['event_id']}:{first_key}"
        decision = decision_override(idx, sid) if decision_override else "NEED_MORE_INFORMATION"
        rows.append({
            **row,
            "annotator_id": annotator_id,
            "protocol_version": "annotation-protocol-v1",
            "expected_decision": decision,
            "required_agents": "oncology;radiology",
            "evidence_ids": eid,
            "missing_fields": "pathology_confirmed",
            "expected_conflicts": "",
            "rationale": f"{annotator_id} 独立盲审记录。",
        })
    return rows


def test_blind_csv_validation_rejects_tampered_hashes_future_evidence_and_duplicate_raters(tmp_path):
    _, manifest, rows = prepare_cohort([("seed", None, 3)], trigger_scope="all", dev_ratio=0.3, seed=2026)
    frozen = tmp_path / "frozen"
    publish_cohort(frozen, manifest_files(manifest, rows))
    tasks_path = tmp_path / "dev_tasks.jsonl"
    blank_a = tmp_path / "A.csv"
    blank_b = tmp_path / "B.csv"
    exporter.export_blind_tasks(frozen, [], "dev", tasks_path, blank_csvs=[blank_a, blank_b])
    tasks = load_blind_tasks(tasks_path)
    with blank_a.open(encoding="utf-8", newline="") as fp:
        blank_rows = list(csv.DictReader(fp))
    fieldnames = list(blank_rows[0].keys())

    # 1. Tampered input_sha256 rejected
    bad_hash_rows = _filled_rows(blank_rows, tasks, "rater_a")
    bad_hash_rows[0]["input_sha256"] = "0" * 64
    _write_csv(blank_a, fieldnames, bad_hash_rows)
    _write_csv(blank_b, fieldnames, _filled_rows(blank_rows, tasks, "rater_b"))
    with pytest.raises(Exception) as exc:
        adj_cli.build_blind_adjudication_bundle(tasks_path, [blank_a, blank_b], tmp_path / "out_bad_hash")
    assert "ANNOTATION_INPUT_MISMATCH" in str(exc.value)

    # 2. Out-of-scope / future evidence_id rejected
    bad_ev_rows = _filled_rows(blank_rows, tasks, "rater_a")
    bad_ev_rows[0]["evidence_ids"] = "FUTURE_EVT:pathology_confirmed"
    _write_csv(blank_a, fieldnames, bad_ev_rows)
    with pytest.raises(Exception) as exc:
        adj_cli.build_blind_adjudication_bundle(tasks_path, [blank_a, blank_b], tmp_path / "out_bad_ev")
    assert "ANNOTATION_EVIDENCE_OUT_OF_SCOPE" in str(exc.value)

    # 3. Duplicate annotator_id across files rejected
    _write_csv(blank_a, fieldnames, _filled_rows(blank_rows, tasks, "rater_same"))
    _write_csv(blank_b, fieldnames, _filled_rows(blank_rows, tasks, "rater_same"))
    with pytest.raises(ValueError, match="重复"):
        adj_cli.build_blind_adjudication_bundle(tasks_path, [blank_a, blank_b], tmp_path / "out_dup")


def test_dispute_adjudication_and_offline_llm_repro_pack_end_to_end(tmp_path, monkeypatch):
    input_path = tmp_path / "cases.json"
    cases = load_cases("seed", None, 3)[0]
    input_path.write_text(json.dumps({"cases": [c.model_dump(mode="json") for c in cases]}), encoding="utf-8")
    _, manifest, rows = prepare_cohort([("research_json", input_path, 3)], trigger_scope="all", dev_ratio=0.3, seed=2026)
    frozen = tmp_path / "frozen"
    publish_cohort(frozen, manifest_files(manifest, rows))
    tasks_path = tmp_path / "dev_tasks.jsonl"
    csv_a = tmp_path / "A.csv"
    csv_b = tmp_path / "B.csv"
    exporter.export_blind_tasks(frozen, [input_path], "dev", tasks_path, blank_csvs=[csv_a, csv_b])
    tasks = load_blind_tasks(tasks_path)
    with csv_a.open(encoding="utf-8", newline="") as fp:
        blank_rows = list(csv.DictReader(fp))
    fieldnames = list(blank_rows[0].keys())

    # Create 1 disputed cutoff on index 0
    _write_csv(csv_a, fieldnames, _filled_rows(blank_rows, tasks, "rater_a"))
    _write_csv(
        csv_b,
        fieldnames,
        _filled_rows(
            blank_rows,
            tasks,
            "rater_b",
            decision_override=lambda idx, _sid: "READY_FOR_REVIEW" if idx == 0 else "NEED_MORE_INFORMATION",
        ),
    )

    adj_dir = tmp_path / "adj_bundle"
    monkeypatch.setattr(sys, "argv", [
        "adj", "--tasks", str(tasks_path), "--rater-csv", str(csv_a), "--rater-csv", str(csv_b),
        "--output-dir", str(adj_dir),
    ])
    assert adj_cli.main() == 3  # pending adjudication
    assert (adj_dir / "annotations.jsonl").is_file()
    assert (adj_dir / "agreement_report.json").is_file()
    assert (adj_dir / "adjudication_sheet_blank.csv").is_file()
    assert not (adj_dir / "adjudication.jsonl").exists()

    agreement = json.loads((adj_dir / "agreement_report.json").read_text(encoding="utf-8"))
    assert agreement["disputed_count"] == 1
    assert agreement["unadjudicated_disputes"] == 1

    # Resolve the dispute in adjudication CSV
    with (adj_dir / "adjudication_sheet_blank.csv").open(encoding="utf-8", newline="") as fp:
        dispute_rows = list(csv.DictReader(fp))
    assert len(dispute_rows) == 1
    dispute_sid = dispute_rows[0]["scenario_id"]
    first_ev = tasks[dispute_sid]["events"][0]
    first_key = next(iter(first_ev["facts"]))
    dispute_rows[0].update({
        "adjudicator_id": "chair_md",
        "protocol_version": "annotation-protocol-v1",
        "expected_decision": "NEED_MORE_INFORMATION",
        "required_agents": "oncology;radiology",
        "evidence_ids": f"{first_ev['event_id']}:{first_key}",
        "missing_fields": "pathology_confirmed",
        "adjudication_rationale": "仲裁复核后确认缺少病理确认。",
    })
    resolved_csv = tmp_path / "adjudication_resolved.csv"
    _write_csv(resolved_csv, list(dispute_rows[0].keys()), dispute_rows)

    monkeypatch.setattr(sys, "argv", [
        "adj", "--tasks", str(tasks_path), "--rater-csv", str(csv_a), "--rater-csv", str(csv_b),
        "--adjudication-csv", str(resolved_csv), "--output-dir", str(adj_dir),
    ])
    assert adj_cli.main() == 0
    gold_path = adj_dir / "adjudication.jsonl"
    assert gold_path.is_file()

    # Now produce an injected LLM paired archive for dev and score it offline with adjudication.jsonl
    llm_dir = tmp_path / "llm_dev"
    monkeypatch.setenv("MDT_LLM_API_KEY", "test-credential")
    monkeypatch.setattr(batch, "RunLLM", lambda cfg, **kwargs: RunLLM(
        cfg, resolver=_public_resolver, transport=_smart_llm_transport(), **kwargs
    ))
    monkeypatch.setattr(sys, "argv", [
        "benchmark", "--mode", "paired", "--frozen-cohort", str(frozen), "--cohort-input", str(input_path),
        "--split-filter", "dev", "--base-url", "https://example.com/v1", "--model", "injected-model",
        "--sleep-seconds", "0", "--output-dir", str(llm_dir),
    ])
    assert batch.main() == 0

    scored_dir = tmp_path / "scored"
    monkeypatch.setattr(sys, "argv", [
        "pack", "--llm-archive", str(llm_dir / "llm_paired_results.json"),
        "--annotations", str(gold_path), "--output-dir", str(scored_dir),
    ])
    assert pack.main() == 0
    assert (scored_dir / "scores.csv").is_file()
    assert (scored_dir / "ablation_table.tex").is_file()
    assert (scored_dir / "error_analysis.csv").is_file()
    stats = json.loads((scored_dir / "statistics_summary.json").read_text(encoding="utf-8"))
    assert stats["annotated_scenario_count"] == len(tasks)
