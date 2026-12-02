"""Small regression samples for release mapping and historical cutoffs."""

from mdt_demo.research.cohort_tables import GENIE_INDEX, GENIE_PATIENT, NLST, event, read_genie
from mdt_demo.research.datasets import prepare_import
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.schemas import ResearchCase


def test_genie_documented_empty_offset_and_cancer_specific_join(tmp_path):
    (tmp_path / GENIE_PATIENT).write_text("record_id,cohort,naaccr_sex_code\nP1,NSCLC,Female\n")
    (tmp_path / GENIE_INDEX).write_text(
        "record_id,cohort,first_index_ca_days,ca_seq,age_dx,stage_dx\n"
        "P1,NSCLC,,1,64,III\nP1,NSCLC,0,2,64,IV\n")
    (tmp_path / "cancer_panel_test_level_dataset.csv").write_text(
        "record_id,cohort,dx_cpt_rep_days,ca_seq\nP1,NSCLC,8,1\nP1,NSCLC,15,2\n")
    cases, rejected, hashes, _ = read_genie(tmp_path)
    assert not rejected and len(cases) == 1 and len(hashes) == 3
    case = ResearchCase.model_validate(cases[0])
    assert [e.facts["offset_days"] for e in case.timeline] == [0, 8]
    assert case.unplaced_records[0].facts["stage_dx"] == "III"
    frozen = freeze_context(case, case.timeline[0].event_id)
    assert len(frozen.timeline) == 1 and not frozen.unplaced_records


def test_nlst_identifiers_remain_compatible_with_first_public_release():
    row = event(NLST, "participants.csv", 7, "screen0", "imaging", "筛查", 0, "scr_days0", "入组日")
    assert row["event_id"] == "screen0_7" and row["source_record_id"] == "screen0_7"
    assert "imaging_complete" not in row["facts"]


def test_pancancer_relative_anchor_and_retrospective_fields():
    raw = ("PATIENT_ID\tAGE\tSEX\tCANCER_TYPE_ACRONYM\tDAYS_TO_INITIAL_PATHOLOGIC_DIAGNOSIS\tOS_MONTHS\tOS_STATUS\n"
           "P1\t63\tFemale\tLUAD\t0\t6.2\t1:DECEASED\n"
           "P2\t63\tMale\tLUAD\t\t3\t0:LIVING\n").encode()
    preview = prepare_import("tcga_cbioportal_tsv", raw, 10)
    assert preview.summary["case_count"] == 1 and preview.summary["rejected_count"] == 1
    case = ResearchCase.model_validate(preview.cases[0])
    assert case.timeline[0].confidence == "derived" and case.timeline[0].original_timestamp == "day 0"
    frozen = freeze_context(case, case.timeline[0].event_id)
    assert not frozen.unplaced_records and len(frozen.timeline) == 1
    assert all("DECEASED" not in str(e.facts) for e in frozen.timeline)
