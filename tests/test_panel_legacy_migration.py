"""Exercise the first durable write after opening an old synthetic review file."""

import json

import pytest

from mdt_demo.research import adjudication as panel
from test_panel_binding import SID, resolved, reviews
from test_panel_current_consensus import PAIR


def test_first_verdict_retry_migrates_once_and_preserves_retired_original(resolved, reviews, monkeypatch):
    store, _ = resolved
    data = json.loads(store.path.read_bytes())
    data.pop("history")
    data["format_version"] = 1
    old = data["adjudications"][SID]
    old.pop("submissions_sha256")
    old["expected_conflicts"] = []
    rows = data["submissions"][SID]
    rows["A"]["expected_conflicts"] = []
    rows["B"]["expected_conflicts"] = ["|".join(PAIR)]
    original = json.dumps(data, ensure_ascii=False).encode()
    store.path.write_bytes(original)

    current = panel.MultiRaterStore(store.path)
    dispute, = current.agreement_report()["disputed_scenarios"]
    assert "expected_conflicts" in dispute["disagreement_types"]
    decision = panel.AdjudicationInput(
        **reviews[2], expected_conflicts=[], submissions_sha256=dispute["submissions_sha256"],
    )

    def fail_replace(*args):
        raise OSError("migration interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(panel.os, "replace", fail_replace)
        with pytest.raises(OSError, match="migration interrupted"):
            current.upsert_adjudication(SID, decision)
    assert store.path.read_bytes() == original
    assert not current.list_adjudications()
    assert not current.resolve_gold_references()

    verdict = current.upsert_adjudication(SID, decision)
    saved = json.loads(store.path.read_bytes())
    assert saved["format_version"] == 2
    assert [item["adjudication"] for item in saved["history"] if "adjudication" in item] == [old]
    reopened = panel.MultiRaterStore(store.path)
    assert "expected_conflicts" not in reopened.own_submission(SID, "A")
    assert reopened.own_submission(SID, "B")["expected_conflicts"] == ["|".join(PAIR)]
    assert reopened.resolve_gold_references()[SID]["expected_conflicts"] == []
    assert reopened.upsert_adjudication(SID, decision) == verdict
    assert json.loads(store.path.read_bytes()) == saved
