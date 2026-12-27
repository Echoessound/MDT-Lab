"""Verify detached development handoffs using only synthetic frozen materials."""

from copy import deepcopy
import csv
import io
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from mdt_demo.research.blind_csv import BLANK_COLUMNS
from mdt_demo.research.blind_review import review_material
from mdt_demo.research.experiments import digest
from mdt_demo.research.schemas import ResearchCase
from mdt_demo.research.seeds import seed_cases
from scripts import pilot_review_packets as packets


@pytest.fixture
def tasks():
    base = seed_cases()[0].model_dump(mode="json")
    first, scan, later = base["timeline"][:3]
    first.update(event_type="observation", facts={"offset_days": 0, "pathologically_proven_nsclc": True})
    scan.update(facts={"offset_days": 7, "pet_phase": "治疗前", "pet_completed": True})
    later.update(facts={"private_future": "not visible"})
    base["timeline"] = [first, scan, later]
    return [
        review_material(ResearchCase.model_validate({**base, "case_id": cid}), trigger)
        for cid, trigger in (("SYN-B", "E002"), ("SYN-A", "E001"))
    ]


def test_independent_zips_hold_only_the_pinned_guide_identical_tasks_and_one_blank(tasks, monkeypatch):
    original = deepcopy(tasks)
    original_open = Path.open

    def handbook_only(path, mode="r", *args, **kwargs):
        assert path == packets._HANDBOOK and mode == "r"
        return original_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", handbook_only)
    files = packets.review_packets(tasks)
    assert tasks == original
    assert set(files) == {"dev_tasks.jsonl", "ACRIN_pilot_A.zip", "ACRIN_pilot_B.zip"}
    raw = files["dev_tasks.jsonl"]
    assert list(map(json.loads, raw.splitlines())) == tasks
    assert b"private_future" not in raw
    # Vary dictionary insertion order without reordering the assigned cutoffs.
    for task in tasks:
        for event in task["events"]:
            event["facts"] = dict(reversed(list(event["facts"].items())))
    assert packets.review_packets(tasks) == files
    for label in "AB":
        blank = f"annotator_{label}_blank.csv"
        with ZipFile(io.BytesIO(files[f"ACRIN_pilot_{label}.zip"])) as z:
            assert z.testzip() is None
            assert all(info.create_system == 3 for info in z.infolist())
            assert z.namelist() == ["独立评阅说明.md", "dev_tasks.jsonl", blank]
            assert z.read("dev_tasks.jsonl") == raw
            guide = z.read("独立评阅说明.md").decode()
            assert all(text in guide for text in ("TCIA", "CC BY 3.0", "10.7937/tcia.2019.30ilqfcl", "E002:pet_phase"))
            assert all(text not in guide for text in ("outputs/", "## 组织者", "private_future", "网页录入**"))
            assert guide.index(tasks[0]["scenario_id"]) < guide.index(tasks[1]["scenario_id"])
            rows = list(csv.reader(io.StringIO(z.read(blank).decode()), strict=True))
            assert rows == [list(BLANK_COLUMNS)] + [
                [t["scenario_id"], t["input_sha256"], *([""] * (len(BLANK_COLUMNS) - 2))] for t in tasks
            ]


@pytest.mark.parametrize("fault", [
    "empty", "duplicate", "fingerprint", "trigger", "task_field", "event_field", "fact_field",
    "organizer_note", "nested", "reordered", "wrong_type", "markdown", "invalid_date",
])
def test_malformed_or_tainted_material_rejected_even_if_resigned(tasks, fault):
    item = tasks[0]
    event = item["events"][0]
    if fault == "empty":
        tasks.clear()
    elif fault == "duplicate":
        tasks.append(deepcopy(item))
    elif fault == "fingerprint":
        event["facts"]["offset_days"] += 1
    elif fault == "trigger":
        item["events"].pop()
    elif fault == "task_field":
        item["prediction"] = "private"
    elif fault == "event_field":
        event["unplaced_records"] = []
    elif fault == "fact_field":
        event["facts"]["final_decision"] = "private"
    elif fault == "organizer_note":
        event["facts"]["rationale"] = "private"
    elif fault == "nested":
        event["facts"]["image_quality"] = {"private": True}
    elif fault == "reordered":
        event["occurred_at"] = "2028-01-01"
    elif fault == "wrong_type":
        event["facts"]["offset_days"] = False
    elif fault == "markdown":
        event["title"] = "[private](https://example.org)"
    elif fault == "invalid_date":
        event["occurred_at"] = "2026-02-30"
    if fault != "fingerprint":
        item["input_sha256"] = digest({k: item[k] for k in ("scenario_id", "events")})
    with pytest.raises(ValueError) as error:
        packets.review_packets(tasks)
    assert not any(key in str(error.value) for key in ("private", "SYN-B", "E002"))


def test_new_guide_wording_requires_separate_review(tasks, monkeypatch):
    monkeypatch.setattr(packets.calibration, "EXCERPT_SHA256", "0" * 64)
    with pytest.raises(ValueError, match="评阅说明已变更"):
        packets.review_packets(tasks)
