import io
from pathlib import Path
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from mdt_demo.api import create_app
from mdt_demo.research.cohort_tables import read_genie
from mdt_demo.research.datasets import prepare_import
from mdt_demo.research.msk_chord import build_msk_chord_sample_zip
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.workflow_designer import evaluate_ablation_matrix, infer_semantic_completeness


SAMPLE_ACRIN = Path(__file__).resolve().parents[1] / "data" / "acrin_6668" / "local_sample.json"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path, event_delay=0)) as client:
        yield client


def test_acrin_6668_readiness_progression_across_scan_and_read_cutoffs():
    prepared = prepare_import("research_json", SAMPLE_ACRIN.read_bytes(), max_cases=12)
    case002 = ResearchCase.model_validate(next(c for c in prepared.cases if c["case_id"] == "ACRIN-6668-002"))
    scan002 = infer_semantic_completeness(case002, "IM_00002_1_scan")
    assert scan002["strict_missing"] == ["imaging_complete", "pathology_confirmed"]
    # A0 enrollment preceded the scan, so pathology_confirmed is derived while imaging_complete waits for read.
    assert scan002["post_inference_missing"] == ["imaging_complete"]
    assert {m["method_id"]: m for m in evaluate_ablation_matrix(case002, "IM_00002_1_scan")["methods"]}["A2"]["final_decision"] == "NEED_MORE_INFORMATION"
    read002 = infer_semantic_completeness(case002, "IM_00002_2_read")
    assert read002["post_inference_missing"] == []
    assert {m["method_id"]: m for m in evaluate_ablation_matrix(case002, "IM_00002_2_read")["methods"]}["A2"]["final_decision"] == "READY_FOR_REVIEW"

    case = ResearchCase.model_validate(next(c for c in prepared.cases if c["case_id"] == "ACRIN-6668-005"))
    scan_comp = infer_semantic_completeness(case, "IM_00005_1_scan")
    assert scan_comp["strict_missing"] == ["imaging_complete", "pathology_confirmed"]
    # At IM_00005_1_scan (day 0), A0 enrollment (day 12) is still in the future.
    assert scan_comp["post_inference_missing"] == ["imaging_complete", "pathology_confirmed"]
    scan_matrix = {m["method_id"]: m for m in evaluate_ablation_matrix(case, "IM_00005_1_scan")["methods"]}
    assert scan_matrix["A2"]["final_decision"] == "NEED_MORE_INFORMATION"

    read_comp = infer_semantic_completeness(case, "IM_00005_2_read")
    assert read_comp["post_inference_missing"] == []
    assert read_comp["semantic_completeness_score"] == 100
    assert read_comp["can_auto_enrich"]
    read_matrix = {m["method_id"]: m for m in evaluate_ablation_matrix(case, "IM_00005_2_read")["methods"]}
    assert read_matrix["A2"]["final_decision"] == "READY_FOR_REVIEW"


def test_genie_bpc_accepts_day_zero_index_and_excludes_subsequent_tumors(tmp_path):
    (tmp_path / "patient_level_dataset.csv").write_text(
        "record_id,cohort,naaccr_sex_code\nP001,NSCLC,Female\nP002,NSCLC,Male\n",
        encoding="utf-8",
    )
    (tmp_path / "cancer_level_dataset_index.csv").write_text(
        "record_id,cohort,first_index_ca_days,ca_seq,age_dx,stage_dx,naaccr_histology_cd\n"
        "P001,NSCLC,0,0,64,Stage IIIA,8140\n"
        "P001,NSCLC,120,1,65,Stage IV,8140\n"
        "P002,NSCLC,NA,0,70,Stage II,8070\n",
        encoding="utf-8",
    )
    (tmp_path / "cancer_panel_test_level_dataset.csv").write_text(
        "record_id,cohort,dx_cpt_rep_days,ca_seq\n"
        "P001,NSCLC,14,0\n"
        "P001,NSCLC,140,1\n",
        encoding="utf-8",
    )
    accepted, rejected, _, counts = read_genie(tmp_path)
    assert len(accepted) == 1
    assert accepted[0]["case_id"] == "GENIE-BPC-P001"
    assert [ev["event_type"] for ev in accepted[0]["timeline"]] == ["diagnosis", "molecular_test"]
    assert accepted[0]["unplaced_records"][0]["facts"]["stage_dx"] == "Stage IIIA"
    assert len(rejected) == 1 and rejected[0]["case_id"] == "GENIE-BPC-P002"
    assert counts["patient_level_dataset.csv"] == 2


def test_msk_chord_zip_template_import_and_longitudinal_readiness(client):
    tpl = client.get("/api/v2/datasets/template?source=msk_chord_zip")
    assert tpl.status_code == 200
    prev = client.post("/api/v2/datasets/preview?source=msk_chord_zip&max_cases=10", content=tpl.content)
    assert prev.status_code == 200, prev.text
    pdata = prev.json()["data"]
    assert pdata["case_count"] == 2
    assert pdata["unplaced_count"] == 2

    commit = client.post(f"/api/v2/datasets/import/{pdata['preview_id']}")
    assert commit.status_code == 200
    cid = commit.json()["data"]["imported_case_ids"][0]
    case = ResearchCase.model_validate(client.get(f"/api/v2/cases/{cid}").json()["data"])
    assert case.case_kind == "synthetic"
    assert all("image_quality" not in e.facts for e in case.timeline)
    sample = next(e for e in case.timeline if e.event_type == "molecular_test")
    assert "molecular_complete" not in infer_semantic_completeness(case, sample.event_id)["recommended_facts"]
    assert len(case.unplaced_records) == 1
    assert "os_status" in case.unplaced_records[0].facts
    # Verify all 4 specialist event families exist across MSK-CHORD P-MSK-DEMO-001
    event_types = {ev.event_type for ev in case.timeline}
    assert {"diagnosis", "molecular_test", "procedure", "treatment", "imaging", "follow_up"} <= event_types

    # At imaging progression readout, canonical rules infer imaging_complete + follow_up_complete
    img_ev = next(ev for ev in case.timeline if ev.event_type == "imaging")
    comp = infer_semantic_completeness(case, img_ev.event_id)
    assert "imaging_complete" in comp["recommended_facts"]
    assert "pathology_confirmed" in comp["recommended_facts"]
    assert comp["post_inference_missing"] == []


def test_msk_chord_rejects_path_traversal_zip():
    buf = io.BytesIO()
    with ZipFile(buf, "w") as zf:
        zf.writestr("../evil.txt", "oops")
    with pytest.raises(Exception) as exc:
        prepare_import("msk_chord_zip", buf.getvalue(), 5)
    assert getattr(exc.value, "code", None) == "INVALID_DATASET_ZIP"
    assert len(build_msk_chord_sample_zip()) > 100
