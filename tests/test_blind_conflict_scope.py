"""Conflict references may cite only the evidence shown at the reviewed cutoff."""

import pytest

from mdt_demo.api_schemas import APIError
from mdt_demo.research.blind_review import review_material, validate_reference
from mdt_demo.research.evaluation import evaluate_library
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.workflow_designer import evaluate_ablation_matrix


@pytest.mark.parametrize("entry", [
    "E003:progression_confirmed",
    "E002:progression_confirmed|E003:progression_confirmed",
    "E003:progression_confirmed <-> E002:progression_confirmed",
    "E002:imaging_complete, E002:progression_confirmed, E003:imaging_complete",
    "E002:record_note",  # Present in the source but withheld from blind reviewers.
    "E002:nonexistent",
    "other-event_01:imaging_complete",
])
def test_every_embedded_id_must_be_visible_even_without_key_evidence(entry):
    material = review_material(seed_cases()[2], "E002")
    with pytest.raises(APIError) as exc:
        validate_reference(material, {"expected_conflicts": ["疾病进展已确认", entry]})
    assert (exc.value.status_code, exc.value.code) == (422, "ANNOTATION_EVIDENCE_OUT_OF_SCOPE")


@pytest.mark.parametrize("conflicts", [None, [], ["progression_confirmed", "疾病进展已确认", "egfr"]])
def test_fact_labels_and_unscored_or_empty_references_are_preserved(conflicts):
    material = review_material(seed_cases()[2], "E002")
    annotation = {"expected_conflicts": conflicts}
    validate_reference(material, annotation)
    assert annotation["expected_conflicts"] is conflicts


def test_archive_scoring_accepts_the_same_pair_only_after_both_events_are_visible():
    case = seed_cases()[2]
    annotation = {
        "required_agents": ["oncology"],
        "expected_decision": "DEFER_DECISION",
        "evidence_ids": ["E002:imaging_complete"],
        "expected_conflicts": ["E003:progression_confirmed <-> E002:progression_confirmed"],
    }

    def score(trigger):
        material = review_material(case, trigger)
        sid = material["scenario_id"]
        return evaluate_library(
            [case], trigger_scope="archived",
            matrices={sid: evaluate_ablation_matrix(case, trigger)},
            annotations={sid: {**annotation, "input_sha256": material["input_sha256"]}},
        )

    with pytest.raises(APIError) as exc:
        score("E002")
    assert exc.value.code == "ANNOTATION_EVIDENCE_OUT_OF_SCOPE"
    method = next(row for row in score("E003")["methods"] if row["method_id"] == "B3")
    assert method["conflict_pair_scored_scenarios"] == 1
    assert method["conflict_pair_f1"] == 1
