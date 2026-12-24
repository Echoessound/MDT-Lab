"""Independent source checks using a short excerpt of the existing 12-case example."""

from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from mdt_demo.research import acrin_source_audit as audit
from mdt_demo.research.schemas import ResearchCase


# Selected columns of TCIA ACRIN 6668 v2, clinical file set 1, subject 005.
# Blank physical lines preserve the release locators. Retain just the first F1.
_FORMS = {
    "A0": "cn,A0e17d,entryage,a0e11,a0e34,a0e36\n\n\n5,12,78,1,2,2\n",
    "IM": "cn,rec,ime1,ime5,IMe10d,IMe11d,ime12,ime18,ime43\n\n\n\n"
          "5,18,2,1,0,16,1,10.4,\n5,224,2,2,162,179,3,,2.7\n",
    "T1": "cn,rec,t1e1,T1e2d,T1e3d\n\n\n5,251,2,14,68\n",
    "F1": "cn,rec,F1e1d,f1e8\n\n\n5,364,287,1\n",
}
_SAMPLE = Path(__file__).resolve().parents[1] / "data/acrin_6668/local_sample.json"


def _cache(directory, monkeypatch, forms):
    pins = {}
    for n, prefix in ((1, "6668"), (2, "6668HB")):
        path = directory / f"acrin_6668_set{n}.zip"
        with ZipFile(path, "w") as target:
            for form, contents in forms.items():
                target.writestr(f"ACRIN {prefix} NSCLC FDG PET - ACRIN Data TCIA Anonymized/{form}.csv", contents)
        pins[n] = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(audit, "_ZIP_SHA256", pins)


@pytest.fixture
def sample(tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, _FORMS)
    record = next(c for c in json.loads(_SAMPLE.read_text())["cases"] if c["case_id"] == "ACRIN-6668-005")
    record["timeline"] = [e for e in record["timeline"] if not e["event_id"].startswith("F1_")
                          or e["source_record_id"] == "F1_00004"]
    return ResearchCase.model_validate(record)


def test_raw_forms_and_only_aggregate_results(sample, tmp_path):
    result = audit.audit_source_events([sample], tmp_path)
    assert result == {
        "events": 8, "families": 1, "demographics_verified": 1,
        "families_by_file_set": {"1": 1, "2": 0},
        "zip_sha256": {f"acrin_6668_set{n}.zip": digest for n, digest in audit._ZIP_SHA256.items()},
        "events_by_kind": {"A0.register": 1, "IM.1_scan": 2, "IM.2_read": 2, "T1.first": 1,
                           "T1.last": 1, "F1.receipt": 1},
        "radiotherapy_pairs": {"total": 1, "reversed": 0, "same_day": 0, "ordered": 1},
    }
    assert sample.case_id not in json.dumps(result)
    assert audit.audit_source_events([sample], tmp_path) == result


@pytest.mark.parametrize("number", [1, 2])
def test_even_unused_file_sets_are_pinned(sample, tmp_path, number):
    path = tmp_path / f"acrin_6668_set{number}.zip"
    path.write_bytes(path.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="SHA-256"):
        audit.audit_source_events([sample], tmp_path)
    path.unlink()
    with pytest.raises(ValueError, match="缺失"):
        audit.audit_source_events([sample], tmp_path)


@pytest.mark.parametrize("change", [
    "age", "sex", "bool-as-int", "day-as-bool", "suv", "source-field", "locator", "timestamp",
    "date", "renamed-event", "missing-event", "duplicate-event", "extra-event", "early-fact",
    "wrong-file-set", "wrong-version", "unknown-subject", "wrong-source", "extra-field",
])
def test_tampered_cases_fail_without_record_details(sample, tmp_path, change):
    data = sample.model_dump()
    scan = next(e for e in data["timeline"] if e["event_id"] == "IM_00005_1_scan")
    read = next(e for e in data["timeline"] if e["event_id"] == "IM_00005_2_read")
    if change == "age":
        data["patient"]["age"] += 1
    elif change == "sex":
        data["patient"]["sex"] = "female"
    elif change == "bool-as-int":
        scan["facts"]["pet_completed"] = 1
    elif change == "day-as-bool":
        scan["facts"]["offset_days"] = False
    elif change == "suv":
        read["facts"].pop("lung_suv_peak_assessment_1")
        read["source_fields"].pop("lung_suv_peak_assessment_1")
    elif change == "source-field":
        read["source_fields"]["lung_suv_peak_assessment_1"] = "ime43"
    elif change == "locator":
        read["source_record_locator"] = "file-set-2!IM.csv:line=5"
    elif change == "timestamp":
        scan["original_timestamp"] = "private"
    elif change == "date":
        scan["occurred_at"] += timedelta(days=1)
    elif change == "renamed-event":
        scan["event_id"] = "PRIVATE"
    elif change == "missing-event":
        data["timeline"].remove(read)
    elif change == "duplicate-event":
        sample = sample.model_copy(update={"timeline": sample.timeline + [sample.timeline[0]]})
    elif change == "extra-event":
        data["timeline"].append({**read, "event_id": "PRIVATE"})
    elif change == "early-fact":
        scan["facts"].update(read["facts"])
        scan["facts"]["offset_days"] = 0
        scan["source_fields"].update(read["source_fields"])
        scan["source_fields"]["offset_days"] = "IMe10d"
    elif change == "wrong-file-set":
        data["provenance"][0]["dataset_version"] = "ACRIN 6668 v2 / clinical file set 2"
    elif change == "wrong-version":
        data["version"] = 2
    elif change == "unknown-subject":
        data["case_id"] = "PRIVATE"
    elif change == "wrong-source":
        data["provenance"][0]["source_name"] = "PRIVATE"
        for event in data["timeline"]:
            event["source"] = "PRIVATE"
    elif change == "extra-field":
        read["facts"]["unverified"] = "PRIVATE"
    if change != "duplicate-event":
        sample = ResearchCase.model_validate(data)
    with pytest.raises(ValueError) as error:
        audit.audit_source_events([sample], tmp_path)
    assert all(token not in str(error.value) for token in ("PRIVATE", "private", sample.case_id, "IM_00005", "10.4"))


@pytest.mark.parametrize("form, old, new", [
    ("IM", "IMe11d", "other"), ("IM", "ime43", "ime18"), ("IM", ",0,16,", ",0,-1,"),
    ("A0", "5,12", "6,12"), ("A0", "5,12,78,1,2,2", "5,12,78,1,2,2\n5,12,78,1,2,2"),
    ("F1", "364,287", "286,287"), ("F1", "364,287", "364,"),
    ("F1", "5,364,287,1", "5,364,287,1\n5,364,287,1"),
    ("T1", ",14,68", ",14,"), ("T1", "5,251", "5,extra,251"),
])
def test_missing_malformed_or_unaccounted_source_rows(sample, tmp_path, monkeypatch, form, old, new):
    _cache(tmp_path, monkeypatch, {**_FORMS, form: _FORMS[form].replace(old, new)})
    with pytest.raises(ValueError, match="原表"):
        audit.audit_source_events([sample], tmp_path)


def test_reversed_source_dates_are_counted_and_never_silently_swapped(sample, tmp_path, monkeypatch):
    _cache(tmp_path, monkeypatch, {**_FORMS, "T1": _FORMS["T1"].replace("14,68", "68,14")})
    with pytest.raises(ValueError, match="原表"):
        audit.audit_source_events([sample], tmp_path)
    data = sample.model_dump()
    for event in data["timeline"]:
        if event["event_type"] == "treatment":
            day = 68 if event["event_id"].endswith("first") else 14
            event["facts"]["offset_days"] = day
            event["original_timestamp"] = f"day {day:+d}"
            event["occurred_at"] = date(1960, 1, 1) + timedelta(days=day)
    mirrored = ResearchCase.model_validate(data)
    result = audit.audit_source_events([mirrored], tmp_path)
    assert result["radiotherapy_pairs"] == {"total": 1, "ordered": 0, "same_day": 0, "reversed": 1}


def test_empty_or_duplicate_cases_do_not_count_as_verified(sample, tmp_path):
    for cases in ([], [sample, sample]):
        with pytest.raises(ValueError, match="不重复"):
            audit.audit_source_events(cases, tmp_path)
