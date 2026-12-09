import hashlib
import json
import sys

import pytest

from mdt_demo.research.dataset_metadata import DatasetBatch
from scripts import build_external_cohort_baseline as builder
from test_research_plan_milestones import tcia_bytes


def test_external_cohort_baseline_enforces_checksum_and_dev_only_boundaries(tmp_path, monkeypatch):
    raw_bytes = tcia_bytes(("R01-001", "R01-002", "R01-003", "R01-004", "R01-005", "R01-006"))
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    raw_path = cache_dir / "tcia_nsclc_clinical.csv"
    raw_path.write_bytes(raw_bytes)

    real_catalog = json.loads((builder.ROOT / "data/public_cohorts/datasets.json").read_text(encoding="utf-8"))
    for ds in real_catalog["datasets"]:
        if ds["dataset_id"] == "nsclc-radiogenomics-v4":
            ds["files"][0]["byte_size"] = len(raw_bytes)
            ds["files"][0]["sha256"] = hashlib.sha256(raw_bytes).hexdigest()
            ds["size_bytes"] = len(raw_bytes)
    DatasetBatch.model_validate(real_catalog)
    catalog_path = tmp_path / "datasets.json"
    catalog_path.write_text(json.dumps(real_catalog, ensure_ascii=False), encoding="utf-8")

    cohort_dir = tmp_path / "cohort"
    exp_dir = tmp_path / "exp"
    summary = builder.build_external_cohort_baseline(
        "tcia_nsclc",
        cohort_dir=cohort_dir,
        exp_dir=exp_dir,
        cache_dir=cache_dir,
        datasets_json=catalog_path,
    )
    assert summary["test_scenarios_evaluated"] == 0
    assert summary["execution_source"] == "deterministic_rules"
    assert summary["method_rows"] == summary["scenario_count"] * 8
    assert (cohort_dir / "frozen_cohort" / "SHA256SUMS").is_file()
    assert (cohort_dir / "blind_review" / "dev_tasks.jsonl").is_file()
    assert (cohort_dir / "blind_review" / "annotator_A_blank.csv").is_file()
    assert (cohort_dir / "blind_review" / "annotator_B_blank.csv").is_file()
    assert (exp_dir / "paired_results.csv").is_file()
    assert (exp_dir / "SHA256SUMS").is_file()

    # Checksum mismatch must fail cleanly
    raw_path.write_bytes(raw_bytes + b"\n")
    with pytest.raises(ValueError, match="SHA-256"):
        builder.build_external_cohort_baseline(
            "tcia_nsclc",
            cohort_dir=tmp_path / "cohort2",
            exp_dir=tmp_path / "exp2",
            cache_dir=cache_dir,
            datasets_json=catalog_path,
        )
