"""Inspect actual trial and DAG messages at the model adapter, without a provider."""

from contextlib import closing
from threading import RLock
import time
from unittest.mock import Mock

import pytest

from mdt_demo.research import orchestration
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.seeds import seed_cases
from mdt_demo.research.service import ResearchService


def test_hidden_metadata_and_record_counts_do_not_affect_llm_messages(tmp_path, monkeypatch):
    settings = Mock(_lock=RLock())
    settings._resolve.return_value = (object(), None)
    model = Mock(last_reasoning=None)
    model._request.return_value = ({"type": "markdown", "title": "校验", "content": "完成"}, {})
    monkeypatch.setattr(orchestration, "RunLLM", Mock(return_value=model))
    with closing(ResearchService(tmp_path, event_delay=0, settings=settings)) as service:
        studio = service.orchestration
        agent = next(a for a in studio.list_agents() if a["seed_key"] == "mdt-chair")
        workflow = studio.create_workflow({
            "name": "截点核验",
            "nodes": [{
                "key": "summary", "agent_id": agent["id"],
                "prompt_template": ("{{input}} {{case_summary}} {{frozen_timeline}} "
                                    "{{evidence_registry}} {{missing_fields}}"),
            }],
            "edges": [],
        })
        case = seed_cases()[0]
        request = {"case_id": case.case_id, "case_version": 1, "trigger_event_id": "E002", "mode": "llm"}
        alternate = freeze_context(case, "E002").model_dump(mode="json")
        alternate.update(title="HIDDEN_TITLE", current_question="HIDDEN_QUESTION",
                         patient={"age": 99, "sex": "other"}, data_notes=["HIDDEN_NOTE"])
        for payload in (case.model_dump(mode="json"), alternate):
            monkeypatch.setattr(service.store, "case", Mock(return_value=payload))
            studio.trial_agent(agent["id"], {**request, "prompt": "核对资料"})
            run = studio.start_workflow_run({**request, "template_id": workflow["id"], "input_text": "核对资料"})
            deadline = time.monotonic() + 5
            while run["status"] != "success":
                assert run["status"] != "failed", run["error"]
                if time.monotonic() > deadline:
                    pytest.fail("Timed out waiting for the offline workflow")
                time.sleep(0.01)
                run = studio.get_run(run["id"])

    messages = [call.args[0] for call in model._request.call_args_list]
    assert len(messages) == 4
    assert messages[:2] == messages[2:]
    for trial_or_node in messages[:2]:
        assert [item["role"] for item in trial_or_node] == ["system", "user"]
        rendered = trial_or_node[1]["content"]
        assert "[E002]" in rendered and "可见事件 2 条" in rendered
        for marker in ("E003", "HIDDEN_", "58岁", "female", case.title):
            assert marker not in rendered
    assert "E002:imaging_complete" in messages[1][1]["content"]
