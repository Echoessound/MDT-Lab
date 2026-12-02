"""REST endpoints for Echo-WorkStation-style custom Agent & DAG orchestration."""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .orchestration import TOOLSETS

router = APIRouter(prefix="/api/v2/orchestration", tags=["自定义编排工作站"])


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)
    role_tag: str = Field(default="specialist", min_length=1, max_length=40)
    description: str = Field(default="", max_length=300)
    system_prompt: str = Field(min_length=1, max_length=8000)
    toolset: Literal["none", "timeline_readonly", "evidence_readonly"] = "evidence_readonly"
    model_profile_id: str | None = Field(default=None, max_length=80)
    output_contract: Literal["mdt_opinion", "artifact_freeform"] = "artifact_freeform"


class AgentTrialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=1, max_length=4000)
    case_id: str | None = Field(default=None, max_length=80)
    case_version: int | None = Field(default=None, ge=1)
    trigger_event_id: str | None = Field(default=None, max_length=80)
    mode: Literal["mock", "llm"] = "mock"


class WorkflowNodeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    key: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=80)
    agent_id: str = Field(min_length=1, max_length=80)
    prompt_template: str = Field(min_length=1, max_length=8000)
    requires_approval: bool = False
    position: dict[str, float] = Field(default_factory=lambda: {"x": 80, "y": 80})


class WorkflowEdgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    condition: str = Field(default="always", max_length=40)


class WorkflowTemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=400)
    nodes: list[WorkflowNodeInput] = Field(min_length=1, max_length=30)
    edges: list[WorkflowEdgeInput] = Field(default_factory=list, max_length=80)


class WorkflowRunStartInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    template_id: str = Field(min_length=1, max_length=80)
    input_text: str = Field(default="", max_length=4000)
    case_id: str | None = Field(default=None, max_length=80)
    case_version: int | None = Field(default=None, ge=1)
    trigger_event_id: str | None = Field(default=None, max_length=80)
    mode: Literal["mock", "llm"] = "mock"


class ArtifactCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    run_id: str | None = Field(default=None, max_length=80)
    node_key: str | None = Field(default=None, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["markdown", "json", "code", "table"] = "markdown"
    content: str = Field(min_length=1, max_length=200_000)


def _studio(request: Request):
    return request.app.state.research.orchestration


@router.get("/toolsets")
def list_toolsets():
    return {"data": TOOLSETS}


@router.get("/agents")
def list_agents(request: Request):
    return {"data": _studio(request).list_agents()}


@router.post("/agents", status_code=201)
def create_agent(body: AgentInput, request: Request):
    return {"data": _studio(request).create_agent(body.model_dump())}


@router.put("/agents/{agent_id}")
def update_agent(agent_id: str, body: AgentInput, request: Request):
    return {"data": _studio(request).update_agent(agent_id, body.model_dump())}


@router.delete("/agents/{agent_id}")
def delete_agent(agent_id: str, request: Request):
    return {"data": _studio(request).delete_agent(agent_id)}


@router.post("/agents/{agent_id}/trial")
def trial_agent(agent_id: str, body: AgentTrialInput, request: Request):
    return {"data": _studio(request).trial_agent(agent_id, body.model_dump())}


@router.get("/workflows")
def list_workflows(request: Request):
    return {"data": _studio(request).list_workflows()}


@router.post("/workflows/seed")
def seed_workflows(request: Request):
    return {"data": _studio(request).seed_defaults()}


@router.get("/workflows/{template_id}")
def get_workflow(template_id: str, request: Request):
    return {"data": _studio(request).get_workflow(template_id)}


@router.post("/workflows", status_code=201)
def create_workflow(body: WorkflowTemplateInput, request: Request):
    return {"data": _studio(request).create_workflow(body.model_dump())}


@router.put("/workflows/{template_id}")
def update_workflow(template_id: str, body: WorkflowTemplateInput, request: Request):
    return {"data": _studio(request).update_workflow(template_id, body.model_dump())}


@router.delete("/workflows/{template_id}")
def delete_workflow(template_id: str, request: Request):
    return {"data": _studio(request).delete_workflow(template_id)}


@router.get("/runs")
def list_runs(request: Request):
    return {"data": _studio(request).list_runs()}


@router.post("/runs", status_code=202)
def start_run(body: WorkflowRunStartInput, request: Request):
    return {"data": _studio(request).start_workflow_run(body.model_dump())}


@router.get("/runs/{run_id}")
def get_run(run_id: str, request: Request):
    return {"data": _studio(request).get_run(run_id)}


@router.post("/runs/{run_id}/cancel")
def cancel_run(run_id: str, request: Request):
    return {"data": _studio(request).cancel_run(run_id)}


@router.post("/runs/{run_id}/resume")
def resume_run(run_id: str, request: Request):
    return {"data": _studio(request).resume_run(run_id)}


@router.post("/runs/{run_id}/nodes/{node_key}/approve")
def approve_node(run_id: str, node_key: str, request: Request):
    return {"data": _studio(request).approve_node(run_id, node_key)}


@router.get("/artifacts")
def list_artifacts(request: Request, run_id: str | None = Query(None, min_length=1)):
    return {"data": _studio(request).list_artifacts(run_id)}


@router.post("/artifacts", status_code=201)
def create_artifact(body: ArtifactCreateInput, request: Request):
    return {"data": _studio(request).create_artifact(body.model_dump())}


@router.delete("/artifacts/{artifact_id}")
def delete_artifact(artifact_id: str, request: Request):
    return {"data": _studio(request).delete_artifact(artifact_id)}
