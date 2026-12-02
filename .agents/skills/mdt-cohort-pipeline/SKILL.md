---
name: mdt-cohort-pipeline
description: >-
  Guides ingestion, canonical readiness checking, cohort freezing, and paired evaluation
  for public NSCLC cohorts (MSK-CHORD, ACRIN 6668, NLST, TCGA, TCIA, GENIE BPC).
  Use when importing public datasets, verifying readiness rules, or freezing dev/test splits.
---

# Public NSCLC Cohort Ingestion & Freeze Pipeline

All commands run from `/Users/echo/真正的代码库/毕业论文/mdt-demo`.

## Supported Cohorts & Adapters

1. **MSK-CHORD 2024 Longitudinal ZIP (`msk_chord_zip`)**: `src/mdt_demo/research/msk_chord.py` — covers `diagnosis`, `molecular_test`, `procedure`, `treatment`, `imaging`, `follow_up`/`progression`, isolating `OS_STATUS`/`OS_MONTHS` in `unplaced_records`.
2. **ACRIN 6668 FDG-PET (`research_json` via `scripts/build_acrin_6668_sample.py`)**: pre/post-treatment PET scans, local reads, radiotherapy, and follow-up receipts.
3. **NLST IDC (`nlst_idc_zip`)** & **AACR GENIE BPC (`read_genie`)**: `src/mdt_demo/research/cohort_tables.py`.
4. **TCIA NSCLC-Radiogenomics (`tcia_nsclc_csv`)**, **TCGA/cBioPortal (`tcga_cbioportal_tsv`)**, **Synthea (`synthea_csv`)**: `src/mdt_demo/research/datasets.py`.

## Verification Commands

1. **Canonical Readiness Check**: Verify source-traceable completeness derivation in `src/mdt_demo/research/canonical_rules.py` via:
   `.venv/bin/python -m pytest -q tests/test_canonical_and_msk_chord.py tests/test_workflow_designer.py`
2. **Cohort Registry & Batch Load (dry-run preview)**:
   `.venv/bin/python scripts/load_public_cohorts.py`
3. **Freeze `dev`/`test` Cohort by `case_family_id`**:
   `.venv/bin/python scripts/build_repro_pack.py --freeze-only --source "research_json:<path>:<limit>" --triggers all --split-seed 2026 --dev-ratio 0.30 --output-dir <cohort_dir>`
