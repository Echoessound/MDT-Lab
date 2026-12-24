import csv
import json
import sys

import pytest

from mdt_demo.research.adjudication import compute_agreement_report, detect_disagreement_types
from mdt_demo.research.blind_csv import (
    ADJUDICATION_COLUMNS,
    BLANK_COLUMNS,
    build_blind_adjudication_bundle,
    load_blind_tasks,
    parse_adjudication_csv,
    parse_annotator_csv,
)
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.cohort_freeze import manifest_files, prepare_cohort, publish_cohort
from mdt_demo.research.experiments import load_cases
from mdt_demo.research.pilot_planning import build_pilot_plan
from mdt_demo.research.provider import RunLLM
from mdt_demo.research.seeds import seed_cases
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


@pytest.fixture
def two_cutoffs(tmp_path):
    case = seed_cases()[2]
    materials = [review_material(case, event) for event in ("E002", "E003")]
    path = tmp_path / "tasks.jsonl"
    path.write_text("".join(json.dumps(item) + "\n" for item in materials), encoding="utf-8")
    tasks = load_blind_tasks(path)
    blank = [{"scenario_id": sid, "input_sha256": task["input_sha256"]} for sid, task in tasks.items()]
    return path, _filled_rows(blank, tasks, "A"), _filled_rows(blank, tasks, "B")


def test_reference_only_disputes_block_gold_until_independently_resolved(tmp_path, two_cutoffs):
    tasks, a, b = two_cutoffs
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    out = tmp_path / "out"
    _write_csv(files[0], BLANK_COLUMNS, a)
    _write_csv(files[1], BLANK_COLUMNS, b)
    assert build_blind_adjudication_bundle(tasks, files, out)["gold_emitted"]
    b[0]["evidence_ids"] = "E002:imaging_complete"
    pair = "E002:progression_confirmed|E003:progression_confirmed"
    b[1]["expected_conflicts"] = json.dumps([pair])
    _write_csv(files[1], BLANK_COLUMNS, b)
    result = build_blind_adjudication_bundle(tasks, files, out)
    assert result["raw_agreement"] == 1
    assert result["unresolved_dispute_count"] == 2
    assert not result["gold_emitted"]
    assert not (out / "adjudication.jsonl").exists()
    with (out / "adjudication_sheet_blank.csv").open(encoding="utf-8", newline="") as fp:
        disputed = list(csv.DictReader(fp))
    assert [r["disagreement_types"] for r in disputed] == ["evidence_ids", "expected_conflicts"]
    assert f"[conflicts={pair}]" in disputed[1]["rater_summaries"]
    submitted = [json.loads(line) for line in (out / "annotations.jsonl").read_text().splitlines()]
    by_sid = {}
    for row in submitted:
        by_sid.setdefault(row["scenario_id"], {})[row["annotator_id"]] = row
    # Web callers retain their original three-dimension agreement queue.
    assert compute_agreement_report(by_sid, {})["disputed_count"] == 0
    resolved = tmp_path / "resolved.csv"
    for idx, row in enumerate(disputed):
        row.update(adjudicator_id="chair", expected_decision=a[idx]["expected_decision"],
                   required_agents="oncology;radiology", evidence_ids=a[idx]["evidence_ids"],
                   missing_fields="pathology_confirmed", adjudication_rationale="复核截点内的两份记录。")
        _write_csv(resolved, ADJUDICATION_COLUMNS, disputed)
        result = build_blind_adjudication_bundle(tasks, files, out, adjudication_csv=resolved)
        assert result["unresolved_dispute_count"] == 1 - idx
        assert result["gold_emitted"] == (idx == 1)
    gold = [json.loads(line) for line in (out / "adjudication.jsonl").read_text().splitlines()]
    assert [r["source_disagreement_types"] for r in gold] == [["evidence_ids"], ["expected_conflicts"]]
    assert all(r["reference_source"] == "adjudicated_consensus" for r in gold)
    assert all(r["resolved_from_annotators"] == ["A", "B"] for r in gold)
    assert gold[0]["evidence_ids"] == [a[0]["evidence_ids"]]
    assert gold[1]["expected_conflicts"] == []


def test_equivalent_sets_and_reversed_pairs_keep_one_original_reference(tmp_path, two_cutoffs):
    tasks, a, b = two_cutoffs
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    out = tmp_path / "out"
    for row in a:
        row["annotator_id"] = "A,1"  # Preserve the full ID even when it contains a comma.
    a[0]["expected_conflicts"] = "疾病进展已确认;EGFR"
    b[0]["expected_conflicts"] = "egfr_status;source_progression_confirmed"
    a[1]["evidence_ids"] = "E002:progression_confirmed;E003:progression_confirmed"
    b[1]["evidence_ids"] = "E003:progression_confirmed;E002:progression_confirmed"
    for path, rows in zip(files, (a, b), strict=True):
        for row in rows:
            row["protocol_version"] = "pilot-v2"
        rows[1]["expected_conflicts"] = json.dumps([rows[1]["evidence_ids"].replace(";", "|")])
        _write_csv(path, BLANK_COLUMNS, rows)
    result = build_blind_adjudication_bundle(tasks, list(reversed(files)), out)
    assert result["disputed_count"] == 0
    assert json.loads((out / "agreement_report.json").read_text())["protocol_version"] == "pilot-v2"
    gold = json.loads((out / "adjudication.jsonl").read_text().splitlines()[1])
    assert gold["reference_source"] == "unanimous_multi_rater"
    assert gold["resolved_from_annotators"] == ["A,1", "B"]
    assert gold["annotator_id"] == "A,1,B"
    assert gold["protocol_version"] == "pilot-v2"
    assert gold["evidence_ids"] == a[1]["evidence_ids"].split(";")
    assert gold["expected_conflicts"] == json.loads(a[1]["expected_conflicts"])


@pytest.mark.parametrize(("left", "right"), [
    (["E002:progression_confirmed"], ["E003:progression_confirmed"]),
    (["E002:progression_confirmed|E003:progression_confirmed"],
     ["E002:progression_confirmed", "E003:progression_confirmed"]),
    (["E002:progression_confirmed|E003:progression_confirmed", "E002:imaging_complete|E003:imaging_complete"],
     ["E002:progression_confirmed|E003:imaging_complete", "E002:imaging_complete|E003:progression_confirmed"]),
])
def test_matching_conflict_fact_keys_do_not_hide_distinct_citations_or_pairings(left, right):
    submissions = [
        {"expected_decision": "DEFER_DECISION", "required_agents": ["radiology"], "expected_conflicts": items}
        for items in (left, right)
    ]
    assert detect_disagreement_types(submissions, include_reference_disagreements=True) == ["expected_conflicts"]


@pytest.mark.parametrize("issue", ["within_file", "between_files", "adjudication_version", "same_person"])
def test_csv_requires_one_protocol_and_an_independent_chair(tmp_path, two_cutoffs, issue):
    tasks, a, b = two_cutoffs
    files = [tmp_path / "A.csv", tmp_path / "B.csv"]
    out = tmp_path / "out"
    b[0]["expected_decision"] = "DEFER_DECISION"
    resolved = tmp_path / "resolved.csv"
    # Older adjudicator sheets use the original annotator_id and rationale header names.
    chair = {**a[0], "annotator_id": "chair"}
    if issue == "within_file":
        b[1]["protocol_version"] = "pilot-v2"
    elif issue == "between_files":
        for row in b:
            row["protocol_version"] = "pilot-v2"
    elif issue == "adjudication_version":
        chair["protocol_version"] = "pilot-v2"
    else:
        chair["annotator_id"] = " B "
    _write_csv(files[0], BLANK_COLUMNS, a)
    _write_csv(files[1], BLANK_COLUMNS, b)
    _write_csv(resolved, BLANK_COLUMNS, [chair])
    with pytest.raises(ValueError, match="不得兼任" if issue == "same_person" else "协议版本"):
        build_blind_adjudication_bundle(tasks, files, out, adjudication_csv=resolved)
    assert not out.exists()


@pytest.mark.parametrize("parser", [parse_annotator_csv, parse_adjudication_csv])
@pytest.mark.parametrize(("issue", "message"), [
    ("missing", "缺少必需列"), ("duplicate", "重复列"), ("empty", "空白"),
    ("short", "行列数"), ("long", "行列数"), ("bad_quote", "CSV 格式错误"),
])
def test_csv_rejects_ambiguous_headers_and_shifted_rows(tmp_path, two_cutoffs, parser, issue, message):
    tasks, a, _ = two_cutoffs
    path = tmp_path / "malformed.csv"
    header = list(BLANK_COLUMNS)
    row = [a[0][key] for key in header]
    if issue == "missing":
        header.remove("expected_conflicts")
    elif issue == "duplicate":
        header.append("evidence_ids")
    elif issue == "empty":
        header.append("")
    elif issue == "short":
        row.pop(6)
    elif issue == "long":
        row.append("extra")
    else:
        row[-1] = '"unterminated'
    path.write_text(",".join(header) + "\n" + ",".join(row) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        parser(path, load_blind_tasks(tasks))


@pytest.mark.parametrize("parser", [parse_annotator_csv, parse_adjudication_csv])
@pytest.mark.parametrize("entry", [None, 42, False, " ", ["E002:imaging_complete"], {"fact": "egfr"}])
def test_csv_does_not_coerce_malformed_conflict_entries_to_fact_labels(tmp_path, two_cutoffs, parser, entry):
    tasks, a, _ = two_cutoffs
    path = tmp_path / "invalid.csv"
    a[0]["expected_conflicts"] = json.dumps([entry])
    _write_csv(path, BLANK_COLUMNS, a)
    with pytest.raises(ValueError, match="字符串数组"):
        parser(path, load_blind_tasks(tasks))


@pytest.mark.parametrize("parser", [parse_annotator_csv, parse_adjudication_csv])
def test_csv_checks_both_endpoints_of_conflict_pairs_at_the_cutoff(tmp_path, two_cutoffs, parser):
    from mdt_demo.api_schemas import APIError

    tasks, a, _ = two_cutoffs
    path = tmp_path / "future.csv"
    a[0]["expected_conflicts"] = json.dumps(["E002:progression_confirmed|E003:progression_confirmed"])
    _write_csv(path, BLANK_COLUMNS, a)
    with pytest.raises(APIError) as exc:
        parser(path, load_blind_tasks(tasks))
    assert exc.value.code == "ANNOTATION_EVIDENCE_OUT_OF_SCOPE"


def test_unfinished_adjudication_rows_must_be_wholly_blank_and_unique(tmp_path, two_cutoffs):
    tasks, a, _ = two_cutoffs
    path = tmp_path / "resolved.csv"
    blank = {key: a[0][key] for key in ("scenario_id", "input_sha256")}
    _write_csv(path, ADJUDICATION_COLUMNS, [blank, blank])
    with pytest.raises(ValueError, match="重复包含仲裁场景"):
        parse_adjudication_csv(path, load_blind_tasks(tasks))
    _write_csv(path, ADJUDICATION_COLUMNS, [{**blank, "required_agents": "oncology"}])
    with pytest.raises(ValueError, match="缺少 adjudicator_id"):
        parse_adjudication_csv(path, load_blind_tasks(tasks))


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

    # The same G03 export must preserve both adjudicated and unanimous origins for G05.
    plan = build_pilot_plan(frozen, [llm_dir / "llm_paired_results.json"], annotations_path=gold_path)
    assert plan["review_provenance"] == {
        "consensus_records": len(tasks), "unverified_records": 0, "protocol_count": 1,
    }
    assert plan["test_scenarios_evaluated"] == 0
    assert "reference_consensus_unverified" not in plan["unseal_gate"]["blockers"]
    assert "simulated_or_unknown_source" in plan["unseal_gate"]["blockers"]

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
