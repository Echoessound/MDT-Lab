"""API checks for adjudication eligibility, concurrent drafts and idempotent resubmission."""

import pytest

from test_panel_current_consensus import CASE, PAIR, PANEL, SID, _data, _export, _score
from test_panel_reference_semantics import _dispute, _load_export, _submit, _verdict, panel


def _other_material(client):
    earlier = _data(client.get("/api/v2/annotations/material", params={
        "case_id": CASE, "version": 1, "trigger_event_id": "E003",
    }))
    return earlier["input_sha256"]


def test_chair_cannot_resolve_an_empty_single_or_unanimous_panel(panel):
    for reviewer in (None, "A", "A", "B"):
        if reviewer:
            _submit(panel, reviewer)
        before = _data(panel.get(f"{PANEL}/agreement"))
        assert not before["disputed_scenarios"]
        assert _verdict(panel).status_code == 409
        assert _data(panel.get(f"{PANEL}/agreement")) == before
        assert _export(panel, "adjudication") == []
    assert before["multi_rated_scenarios"] == 1
    _score(panel, 1)


@pytest.mark.parametrize("change", ["self", "blank_reason", "protocol", "material"])
def test_invalid_chair_update_keeps_the_previous_bound_verdict(panel, change):
    _submit(panel, "A")
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION")
    binding = _dispute(panel)["submissions_sha256"]
    verdict = _data(_verdict(panel, submissions_sha256=binding))
    patch, status = {
        "self": ({"adjudicator_id": " B "}, 422),
        "blank_reason": ({"adjudication_rationale": "  \t "}, 422),
        "protocol": ({"protocol_version": "unrelated-protocol"}, 409),
        "material": ({"input_sha256": _other_material(panel)}, 409),
    }[change]
    rejected = _verdict(panel, submissions_sha256=binding, expected_decision="READY_FOR_REVIEW", **patch)
    assert rejected.status_code == status
    assert _data(panel.get(f"{PANEL}/adjudications")) == [verdict] == _export(panel, "adjudication")
    assert _data(panel.get(f"{PANEL}/agreement"))["adjudicated_count"] == 1


@pytest.mark.parametrize("mismatch", ["protocol", "material"])
def test_wrong_protocol_or_earlier_material_cannot_join_or_replace_initial_reviews(panel, mismatch):
    _submit(panel, "A")
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION")
    before = _dispute(panel)
    patch = ({"protocol_version": "another-protocol"} if mismatch == "protocol"
             else {"input_sha256": _other_material(panel)})
    for rater in ("C", "A"):
        rejected = panel.put(f"{PANEL}/submissions/{SID}", json={
            "case_id": CASE, "case_version": 1, "trigger_event_id": "E004", "annotator_id": rater,
            "required_agents": ["oncology"], "expected_decision": "READY_FOR_REVIEW", **patch,
        })
        assert rejected.status_code == 409
        assert _dispute(panel) == before


def test_third_initial_review_invalidates_draft_even_if_dispute_dimensions_are_unchanged(panel, tmp_path):
    pair = ["|".join(PAIR)]
    _submit(panel, "A", expected_conflicts=pair)
    _submit(panel, "B", expected_conflicts=[])
    old = _dispute(panel)
    _submit(panel, "C", expected_conflicts=pair)
    current = _dispute(panel)
    assert current["disagreement_types"] == old["disagreement_types"] == ["expected_conflicts"]
    assert current["submissions_sha256"] != old["submissions_sha256"]
    stale = dict(submissions_sha256=old["submissions_sha256"], expected_conflicts=[])
    assert _verdict(panel, **stale).status_code == 409
    assert _dispute(panel) == current and _export(panel, "adjudication") == []
    _score(panel, 0)
    verdict = _data(_verdict(panel, submissions_sha256=current["submissions_sha256"], expected_conflicts=pair))
    assert verdict["resolved_from_annotators"] == ["A", "B", "C"]
    assert verdict["submissions_sha256"] == current["submissions_sha256"]
    assert _verdict(panel, **stale).status_code == 409
    assert _export(panel, "adjudication") == [verdict]
    loaded = _load_export(panel, tmp_path)
    assert loaded["input_sha256"] == verdict["input_sha256"] and loaded["expected_conflicts"] == pair
    assert _score(panel, 1)["conflict_pair_f1"] == 1


def test_reordering_set_fields_keeps_initials_binding_and_verdict_unchanged(panel, tmp_path):
    fields = {
        "required_agents": ["radiology", "oncology"], "evidence_ids": PAIR,
        "missing_fields": ["pathology_report", "imaging_report"],
        "expected_conflicts": ["progression_confirmed", "|".join(PAIR)],
    }
    _submit(panel, "A", **fields)
    _submit(panel, "B", expected_decision="NEED_MORE_INFORMATION", **fields)
    binding = _dispute(panel)["submissions_sha256"]
    verdict = _data(_verdict(panel, submissions_sha256=binding, **fields))
    original = _export(panel, "annotations")
    reordered = {key: values[::-1] for key, values in fields.items()}
    _submit(panel, "A", **reordered)
    assert _export(panel, "annotations") == original
    assert _export(panel, "adjudication") == [verdict]
    dispute, = _data(panel.get(f"{PANEL}/agreement"))["disputed_scenarios"]
    assert dispute["adjudicated"] and dispute["submissions_sha256"] == binding
    assert _data(_verdict(panel, submissions_sha256=binding, **reordered)) == verdict
    assert _load_export(panel, tmp_path)["expected_conflicts"] == fields["expected_conflicts"]
