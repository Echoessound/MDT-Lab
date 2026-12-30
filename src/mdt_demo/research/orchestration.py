"""Echo-WorkStation-style customizable Agent & Visual DAG Orchestration Studio.

Combines customizable Agent personas, read-only clinical toolsets, Kahn-validated
DAG templates with upstream {{node:key}} dataflow, parallel execution with
human approval gates, crash recovery, CoT reasoning capture, and ArtifactRegistry,
while strictly honoring MDT-Lab's freeze_context temporal boundary.
"""
from __future__ import annotations

from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
import json
import re
import sqlite3
from pathlib import Path
from threading import RLock
from typing import Any
from uuid import uuid4

from ..api_schemas import APIError
from .canonical_rules import CANONICAL_RULE_VERSION, cutoff_requirements
from .engine import REQUIRED, current_fact_evidence_ids, evidence_registry, freeze_context, source_conflicts
from .provider import RunLLM
from .schemas import ROLES, ResearchCase

NODE_KEY_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
PERSONA_VAR_RE = re.compile(r"\{\{([a-zA-Z0-9_:-]+)\}\}")
NODE_REF_RE = re.compile(r"\{\{node:([a-zA-Z0-9_-]+)\}\}")
TEMPLATE_VAR_RE = re.compile(r"\{\{(input|case_summary|frozen_timeline|evidence_registry|missing_fields|node:([a-zA-Z0-9_-]+))\}\}")
ALLOWED_PERSONA_VARS = {"provider", "model", "cwd"}
ARTIFACT_KINDS = ("markdown", "json", "code", "table")

TOOLSETS: list[dict[str, str]] = [
    {
        "id": "none",
        "label": "无工具（纯 Persona 推理）",
        "description": "仅注入系统提示词与节点渲染上下文，不执行只读临床工具探针。",
    },
    {
        "id": "timeline_readonly",
        "label": "病程与缺失只读工具",
        "description": "在截点冻结范围内只读执行 case_timeline 与 missing_fields 扫描。",
    },
    {
        "id": "evidence_readonly",
        "label": "完整临床证据只读工具集",
        "description": "只读执行时间线、证据注册表检索、规则归一化推导与同日冲突检测。",
    },
]
TOOLSET_IDS = {item["id"] for item in TOOLSETS}
OUTPUT_CONTRACTS = {"mdt_opinion", "artifact_freeform"}

NODE_PENDING = "pending"
NODE_RUNNING = "running"
NODE_SUCCESS = "success"
NODE_FAILED = "failed"
NODE_AWAITING = "awaiting_approval"
NODE_APPROVED = "approved"
NODE_CANCELLED = "cancelled"
NODE_INTERRUPTED = "interrupted"

RUN_RUNNING = "running"
RUN_AWAITING = "awaiting_approval"
RUN_SUCCESS = "success"
RUN_FAILED = "failed"
RUN_CANCELLED = "cancelled"

CONTEXT_VERSION = "cutoff-only-v1"
LEGACY_CASE_MESSAGE = "旧编排的资料范围或缺件规则已更新。原记录保留，请绑定原病例版本和截点重新运行。"


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex[:12]}"


def _safe_json(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        val = json.loads(raw)
        return fallback if val is None else val
    except ValueError:
        return fallback


def _legacy_case_context(row: sqlite3.Row) -> bool:
    # Upstream outputs may echo a legacy summary. Never feed them into downstream
    # nodes or silently rewrite archived runs to make their input appear clean.
    if not row["case_id"]:
        return False
    snapshot = _safe_json(row["input_snapshot_json"], {})
    if not isinstance(snapshot, dict) or snapshot.get("context_version") != CONTEXT_VERSION:
        return True
    context = snapshot.get("context")
    return not isinstance(context, dict) or context.get("canonical_rule_version") != CANONICAL_RULE_VERSION


def check_persona_vars(system_prompt: str) -> None:
    """Reject business workflow variables inside static agent system_prompt."""
    for match in PERSONA_VAR_RE.finditer(system_prompt or ""):
        token = match.group(1)
        if token not in ALLOWED_PERSONA_VARS:
            raise APIError(
                422,
                "INVALID_PERSONA_VARS",
                f"系统提示词含未注册变量 {{{{{token}}}}}（仅支持 {{provider}}/{{model}}/{{cwd}}）；"
                "业务上下文变量（{{input}}、{{frozen_timeline}}、{{node:key}}）请填写在工作流节点提示词中。",
            )


def _ancestors_map(node_keys: set[str], edges: list[dict]) -> dict[str, set[str]]:
    parents: dict[str, set[str]] = {k: set() for k in node_keys}
    for edge in edges:
        parents[edge["target"]].add(edge["source"])
    ancestors: dict[str, set[str]] = {}
    for key in node_keys:
        seen: set[str] = set()
        stack = list(parents[key])
        while stack:
            cur = stack.pop()
            if cur not in seen:
                seen.add(cur)
                stack.extend(parents[cur])
        ancestors[key] = seen
    return ancestors


def validate_workflow_definition(
    nodes: list[dict],
    edges: list[dict],
    existing_agent_ids: set[str],
) -> None:
    """Validate DAG uniqueness, edges, Kahn acyclicity, and upstream {{node:key}} refs."""
    if not isinstance(nodes, list) or not nodes:
        raise APIError(422, "INVALID_WORKFLOW_DAG", "工作流模板至少需要包含一个节点。")
    if not isinstance(edges, list):
        raise APIError(422, "INVALID_WORKFLOW_DAG", "工作流连线列表格式无效。")

    keys: set[str] = set()
    for idx, node in enumerate(nodes, 1):
        key = node.get("key")
        if not isinstance(key, str) or not NODE_KEY_RE.fullmatch(key):
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"第 {idx} 个节点标识非法（需 1-64 位字母数字或 _-）。")
        if key in keys:
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"存在重复节点标识：{key}。")
        keys.add(key)
        agent_id = node.get("agent_id")
        if not isinstance(agent_id, str) or agent_id not in existing_agent_ids:
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"节点 {key} 关联了不存在的 Agent：{agent_id}。")
        prompt = node.get("prompt_template")
        if not isinstance(prompt, str) or not prompt.strip():
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"节点 {key} 缺少执行提示词模板。")

    seen_edges: set[tuple[str, str]] = set()
    indegree = {k: 0 for k in keys}
    outgoing: dict[str, list[str]] = {k: [] for k in keys}
    for idx, edge in enumerate(edges, 1):
        src = edge.get("source")
        tgt = edge.get("target")
        if src not in keys or tgt not in keys:
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"第 {idx} 条连线引用了不存在的节点。")
        if src == tgt:
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"连线不允许自环：{src} -> {tgt}。")
        if (src, tgt) in seen_edges:
            raise APIError(422, "INVALID_WORKFLOW_DAG", f"存在重复连线：{src} -> {tgt}。")
        seen_edges.add((src, tgt))
        indegree[tgt] += 1
        outgoing[src].append(tgt)

    queue = deque([k for k, deg in indegree.items() if deg == 0])
    visited = 0
    while queue:
        cur = queue.popleft()
        visited += 1
        for nxt in outgoing[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
    if visited != len(keys):
        cyclic = sorted(k for k, deg in indegree.items() if deg > 0)
        raise APIError(422, "WORKFLOW_CYCLE_DETECTED", f"检测到工作流存在环路，涉及节点：{', '.join(cyclic)}。")

    ancestors = _ancestors_map(keys, edges)
    for node in nodes:
        key = node["key"]
        for ref in NODE_REF_RE.findall(node["prompt_template"]):
            if ref not in ancestors[key]:
                raise APIError(
                    422,
                    "WORKFLOW_INVALID_UPSTREAM_REF",
                    f"节点 {key} 的提示词引用了非上游节点 {{{{node:{ref}}}}}，请先建立有向连线。",
                )


def render_workflow_prompt(
    template_str: str,
    *,
    input_text: str,
    case_summary: str,
    frozen_timeline: str,
    evidence_registry_text: str,
    missing_fields_text: str,
    node_outputs: dict[str, str],
) -> str:
    """Render node prompt variables safely from frozen context and completed upstream nodes."""
    def replace(match: re.Match[str]) -> str:
        full = match.group(1)
        if full == "input":
            return input_text
        if full == "case_summary":
            return case_summary
        if full == "frozen_timeline":
            return frozen_timeline
        if full == "evidence_registry":
            return evidence_registry_text
        if full == "missing_fields":
            return missing_fields_text
        node_key = match.group(2)
        if node_key not in node_outputs or node_outputs[node_key] is None:
            raise APIError(409, "UPSTREAM_OUTPUT_MISSING", f"引用的上游节点输出尚未就绪：{{{{node:{node_key}}}}}")
        return str(node_outputs[node_key])

    return TEMPLATE_VAR_RE.sub(replace, template_str)


def parse_artifact_output(text: str) -> dict | None:
    """Parse structured JSON artifact output (raw JSON or fenced ```json block)."""
    if not isinstance(text, str) or not text.strip():
        return None
    trimmed = text.strip()
    candidate = None
    if trimmed.startswith("{"):
        candidate = trimmed
    else:
        match = re.search(r"```(?:json)?\s*([\s\S]*?)\s*```", trimmed)
        if match:
            candidate = match.group(1).strip()
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    kind = parsed.get("type")
    if kind not in ARTIFACT_KINDS:
        return None
    raw_content = parsed.get("content")
    if isinstance(raw_content, (dict, list)):
        content = json.dumps(raw_content, ensure_ascii=False, indent=2)
    elif isinstance(raw_content, str):
        content = raw_content.strip()
    else:
        return None
    if not content:
        return None
    title = parsed.get("title")
    name = title.strip() if isinstance(title, str) and title.strip() else "未命名编排产物"
    return {"kind": kind, "name": name[:120], "content": content}


class OrchestrationStore:
    """Thread-safe SQLite storage for custom agents, DAG workflows, runs, and artifacts."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS agents (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                role_tag TEXT NOT NULL,
                description TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                toolset TEXT NOT NULL,
                model_profile_id TEXT,
                output_contract TEXT NOT NULL,
                seed_key TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_templates (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                seed_key TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_nodes (
                id TEXT PRIMARY KEY,
                template_id TEXT NOT NULL REFERENCES workflow_templates(id) ON DELETE CASCADE,
                node_key TEXT NOT NULL,
                label TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                prompt_template TEXT NOT NULL,
                requires_approval INTEGER NOT NULL DEFAULT 0,
                position_json TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_edges (
                id TEXT PRIMARY KEY,
                template_id TEXT NOT NULL REFERENCES workflow_templates(id) ON DELETE CASCADE,
                source_node TEXT NOT NULL,
                target_node TEXT NOT NULL,
                condition TEXT NOT NULL DEFAULT 'always',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_runs (
                id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                template_id TEXT,
                agent_id TEXT,
                case_id TEXT,
                case_version INTEGER,
                trigger_event_id TEXT,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                input_snapshot_json TEXT NOT NULL,
                output_json TEXT,
                error TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_run_nodes (
                id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES workflow_runs(id) ON DELETE CASCADE,
                node_key TEXT NOT NULL,
                label TEXT NOT NULL,
                agent_id TEXT NOT NULL,
                agent_name TEXT NOT NULL,
                status TEXT NOT NULL,
                prompt_rendered TEXT,
                reasoning_text TEXT,
                tool_logs_json TEXT NOT NULL DEFAULT '[]',
                output_text TEXT,
                error TEXT,
                started_at TEXT,
                finished_at TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS artifacts (
                id TEXT PRIMARY KEY,
                run_id TEXT,
                node_key TEXT,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            """
        )
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()


class OrchestrationStudio:
    """Product-layer service implementing Echo-WorkStation-style orchestration over MDT-Lab."""

    def __init__(self, db_path: Path, *, research: Any) -> None:
        self.store = OrchestrationStore(db_path)
        self.research = research
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mdt-orch")
        self._closed = False
        self.seed_defaults()
        self.recover()

    def close(self) -> None:
        self._closed = True
        self._pool.shutdown(wait=True, cancel_futures=False)
        self.store.close()

    # ── Agents ───────────────────────────────────────────────────────────────

    @staticmethod
    def _agent_dict(row: sqlite3.Row) -> dict:
        return {
            "id": row["id"],
            "name": row["name"],
            "role_tag": row["role_tag"],
            "description": row["description"],
            "system_prompt": row["system_prompt"],
            "toolset": row["toolset"],
            "model_profile_id": row["model_profile_id"],
            "output_contract": row["output_contract"],
            "seed_key": row["seed_key"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_agents(self) -> list[dict]:
        with self.store._lock:
            rows = self.store._db.execute("SELECT * FROM agents ORDER BY created_at ASC, name ASC").fetchall()
            return [self._agent_dict(r) for r in rows]

    def get_agent(self, agent_id: str) -> dict:
        with self.store._lock:
            row = self.store._db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone()
            if not row:
                raise APIError(404, "AGENT_NOT_FOUND", f"未找到自定义 Agent：{agent_id}")
            return self._agent_dict(row)

    def create_agent(self, payload: dict) -> dict:
        name = str(payload.get("name", "")).strip()
        system_prompt = str(payload.get("system_prompt", "")).strip()
        toolset = payload.get("toolset", "evidence_readonly")
        output_contract = payload.get("output_contract", "artifact_freeform")
        if not name:
            raise APIError(422, "INVALID_AGENT", "Agent 名称不能为空。")
        if not system_prompt:
            raise APIError(422, "INVALID_AGENT", "系统提示词（Persona）不能为空。")
        if toolset not in TOOLSET_IDS:
            raise APIError(422, "INVALID_AGENT", f"不支持的工具集：{toolset}")
        if output_contract not in OUTPUT_CONTRACTS:
            raise APIError(422, "INVALID_AGENT", f"不支持的输出契约：{output_contract}")
        check_persona_vars(system_prompt)
        now = _utcnow()
        agent_id = _new_id("agt")
        with self.store._lock, self.store._db:
            self.store._db.execute(
                """INSERT INTO agents
                   (id, name, role_tag, description, system_prompt, toolset, model_profile_id, output_contract, seed_key, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    agent_id,
                    name[:80],
                    str(payload.get("role_tag", "specialist")).strip()[:40] or "specialist",
                    str(payload.get("description", "")).strip()[:300],
                    system_prompt,
                    toolset,
                    payload.get("model_profile_id") or None,
                    output_contract,
                    payload.get("seed_key"),
                    now,
                    now,
                ),
            )
        return self.get_agent(agent_id)

    def update_agent(self, agent_id: str, payload: dict) -> dict:
        cur = self.get_agent(agent_id)
        name = str(payload.get("name", cur["name"])).strip()
        system_prompt = str(payload.get("system_prompt", cur["system_prompt"])).strip()
        toolset = payload.get("toolset", cur["toolset"])
        output_contract = payload.get("output_contract", cur["output_contract"])
        if not name or not system_prompt:
            raise APIError(422, "INVALID_AGENT", "Agent 名称与系统提示词不能为空。")
        if toolset not in TOOLSET_IDS:
            raise APIError(422, "INVALID_AGENT", f"不支持的工具集：{toolset}")
        if output_contract not in OUTPUT_CONTRACTS:
            raise APIError(422, "INVALID_AGENT", f"不支持的输出契约：{output_contract}")
        check_persona_vars(system_prompt)
        now = _utcnow()
        with self.store._lock, self.store._db:
            self.store._db.execute(
                """UPDATE agents SET name=?, role_tag=?, description=?, system_prompt=?, toolset=?,
                   model_profile_id=?, output_contract=?, updated_at=? WHERE id=?""",
                (
                    name[:80],
                    str(payload.get("role_tag", cur["role_tag"])).strip()[:40] or "specialist",
                    str(payload.get("description", cur["description"])).strip()[:300],
                    system_prompt,
                    toolset,
                    payload["model_profile_id"] if "model_profile_id" in payload else cur["model_profile_id"],
                    output_contract,
                    now,
                    agent_id,
                ),
            )
        return self.get_agent(agent_id)

    def delete_agent(self, agent_id: str) -> dict:
        self.get_agent(agent_id)
        with self.store._lock, self.store._db:
            in_use = self.store._db.execute(
                "SELECT DISTINCT template_id FROM workflow_nodes WHERE agent_id=?", (agent_id,)
            ).fetchall()
            if in_use:
                raise APIError(409, "AGENT_IN_USE", "该 Agent 已被工作流模板引用，请先从画布中移除后再删除。")
            self.store._db.execute("DELETE FROM agents WHERE id=?", (agent_id,))
        return {"deleted": True, "agent_id": agent_id}

    # ── Workflows ────────────────────────────────────────────────────────────

    def list_workflows(self) -> list[dict]:
        with self.store._lock:
            rows = self.store._db.execute("SELECT * FROM workflow_templates ORDER BY updated_at DESC").fetchall()
            result = []
            for row in rows:
                cnt = self.store._db.execute(
                    "SELECT count(*) FROM workflow_nodes WHERE template_id=?", (row["id"],)
                ).fetchone()[0]
                result.append({
                    "id": row["id"],
                    "name": row["name"],
                    "description": row["description"],
                    "seed_key": row["seed_key"],
                    "node_count": cnt,
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                })
            return result

    def get_workflow(self, template_id: str) -> dict:
        with self.store._lock:
            t = self.store._db.execute("SELECT * FROM workflow_templates WHERE id=?", (template_id,)).fetchone()
            if not t:
                raise APIError(404, "WORKFLOW_NOT_FOUND", f"未找到工作流模板：{template_id}")
            nodes = [
                {
                    "id": r["id"],
                    "key": r["node_key"],
                    "label": r["label"],
                    "agent_id": r["agent_id"],
                    "prompt_template": r["prompt_template"],
                    "requires_approval": bool(r["requires_approval"]),
                    "position": _safe_json(r["position_json"], {"x": 80, "y": 80}),
                }
                for r in self.store._db.execute(
                    "SELECT * FROM workflow_nodes WHERE template_id=? ORDER BY created_at, node_key", (template_id,)
                ).fetchall()
            ]
            edges = [
                {
                    "id": r["id"],
                    "source": r["source_node"],
                    "target": r["target_node"],
                    "condition": r["condition"],
                }
                for r in self.store._db.execute(
                    "SELECT * FROM workflow_edges WHERE template_id=? ORDER BY created_at, source_node", (template_id,)
                ).fetchall()
            ]
            return {
                "id": t["id"],
                "name": t["name"],
                "description": t["description"],
                "seed_key": t["seed_key"],
                "nodes": nodes,
                "edges": edges,
                "created_at": t["created_at"],
                "updated_at": t["updated_at"],
            }

    def _write_workflow_graph(self, template_id: str, nodes: list[dict], edges: list[dict]) -> None:
        now = _utcnow()
        self.store._db.execute("DELETE FROM workflow_nodes WHERE template_id=?", (template_id,))
        self.store._db.execute("DELETE FROM workflow_edges WHERE template_id=?", (template_id,))
        for n in nodes:
            self.store._db.execute(
                """INSERT INTO workflow_nodes
                   (id, template_id, node_key, label, agent_id, prompt_template, requires_approval, position_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    _new_id("nod"),
                    template_id,
                    n["key"],
                    str(n.get("label") or n["key"]).strip()[:80],
                    n["agent_id"],
                    n["prompt_template"],
                    int(bool(n.get("requires_approval", False))),
                    json.dumps(n.get("position") or {"x": 80, "y": 80}),
                    now,
                ),
            )
        for e in edges:
            self.store._db.execute(
                """INSERT INTO workflow_edges (id, template_id, source_node, target_node, condition, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (_new_id("edg"), template_id, e["source"], e["target"], str(e.get("condition") or "always"), now),
            )

    def create_workflow(self, payload: dict) -> dict:
        name = str(payload.get("name", "")).strip()
        if not name:
            raise APIError(422, "INVALID_WORKFLOW_DAG", "工作流模板名称不能为空。")
        nodes = payload.get("nodes", [])
        edges = payload.get("edges", [])
        agent_ids = {a["id"] for a in self.list_agents()}
        validate_workflow_definition(nodes, edges, agent_ids)
        now = _utcnow()
        template_id = _new_id("wf")
        with self.store._lock, self.store._db:
            self.store._db.execute(
                """INSERT INTO workflow_templates (id, name, description, seed_key, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (template_id, name[:100], str(payload.get("description", "")).strip()[:400], payload.get("seed_key"), now, now),
            )
            self._write_workflow_graph(template_id, nodes, edges)
        return self.get_workflow(template_id)

    def update_workflow(self, template_id: str, payload: dict) -> dict:
        cur = self.get_workflow(template_id)
        name = str(payload.get("name", cur["name"])).strip()
        if not name:
            raise APIError(422, "INVALID_WORKFLOW_DAG", "工作流模板名称不能为空。")
        nodes = payload.get("nodes", cur["nodes"])
        edges = payload.get("edges", cur["edges"])
        agent_ids = {a["id"] for a in self.list_agents()}
        validate_workflow_definition(nodes, edges, agent_ids)
        now = _utcnow()
        with self.store._lock, self.store._db:
            self.store._db.execute(
                "UPDATE workflow_templates SET name=?, description=?, updated_at=? WHERE id=?",
                (name[:100], str(payload.get("description", cur["description"])).strip()[:400], now, template_id),
            )
            self._write_workflow_graph(template_id, nodes, edges)
        return self.get_workflow(template_id)

    def delete_workflow(self, template_id: str) -> dict:
        self.get_workflow(template_id)
        with self.store._lock, self.store._db:
            self.store._db.execute("DELETE FROM workflow_templates WHERE id=?", (template_id,))
        return {"deleted": True, "template_id": template_id}

    def seed_defaults(self) -> list[dict]:
        """Idempotently create default MDT + Echo-style agents and two built-in DAG templates."""
        agent_specs = [
            ("mdt-oncology", "肿瘤内科审阅员", "oncology", "统筹全病程系统治疗指征、分期与临床资料完备性",
             "你是肿瘤内科 MDT 专科审阅员。严格基于冻结截点内病例时间线与注册证据评估全身治疗与随访记录是否充分一致，不得使用任何截点之后或未定位记录。",
             "evidence_readonly", "mdt_opinion"),
            ("mdt-radiology", "影像科审阅员", "radiology", "核查胸部 CT / PET-CT 影像质控、定量指标与同日矛盾",
             "你是胸部影像科 MDT 审阅员。重点核验截点前影像检查是否具备判读质量或定量代谢指标，并识别同日多源影像结论冲突。",
             "evidence_readonly", "mdt_opinion"),
            ("mdt-surgery", "胸外科审阅员", "surgery", "审阅外科可切除性边界与围手术期操作记录",
             "你是胸外科 MDT 审阅员。核查手术或有创取材记录、切缘与病理分期关联信息是否完整。",
             "timeline_readonly", "mdt_opinion"),
            ("mdt-pathology", "病理科审阅员", "pathology", "核验组织学确诊、分子驱动基因检测与标本溯源",
             "你是病理与分子诊断科 MDT 审阅员。核查组织学分型与 EGFR/ALK/KRAS 等分子检测是否具有可靠时间戳与可追溯证据。",
             "evidence_readonly", "mdt_opinion"),
            ("mdt-chair", "MDT 主任汇总官", "chair", "汇总各专科并行意见并输出结构化 Markdown 评议书产物",
             "你是 MDT 多学科会诊主席。将上游各专科独立审阅结论去重合并、标注未解分歧与补件清单，并输出 JSON 产物 {\"type\":\"markdown\",\"title\":\"...\",\"content\":\"...\"}。",
             "evidence_readonly", "artifact_freeform"),
            ("echo-review-code", "代码与契约评审", "reviewer", "对标 Echo-WorkStation：评审接口契约、类型安全与无重复逻辑",
             "你是资深代码与 API 契约评审员。只评审、不臆测，按严重度输出 3-5 条具体核查结论与改进建议。",
             "none", "artifact_freeform"),
            ("echo-review-safety", "临床时序安全审计", "auditor", "核查历史截点防泄漏、未定位记录隔离与隐私去标识",
             "你是临床研究时序与隐私安全审计员。重点核验 freeze_context、unplaced_records 隔离与证据链引用合法性。",
             "evidence_readonly", "artifact_freeform"),
            ("echo-review-thesis", "论文统计复核", "statistician", "核查实验配对分母、病例族独立性与可复现指标口径",
             "你是医学人工智能统计复核专家。检查配对消融分母、置信区间聚类单元（case_family_id）与声明边界是否严谨。",
             "none", "artifact_freeform"),
        ]
        by_seed: dict[str, dict] = {a["seed_key"]: a for a in self.list_agents() if a["seed_key"]}
        for seed_key, name, role_tag, desc, prompt, toolset, contract in agent_specs:
            if seed_key not in by_seed:
                by_seed[seed_key] = self.create_agent({
                    "name": name, "role_tag": role_tag, "description": desc,
                    "system_prompt": prompt, "toolset": toolset,
                    "output_contract": contract, "seed_key": seed_key,
                })

        existing_wfs = {w["seed_key"]: w for w in self.list_workflows() if w["seed_key"]}
        created: list[dict] = []
        if "mdt-parallel-approval" not in existing_wfs:
            wf1 = self.create_workflow({
                "name": "MDT 四专科并行初审与主任审批汇总",
                "description": "对标 Echo-WorkStation：4 专科按历史截点并行审阅，经人工审批门（requiresApproval）后由主任汇总输出 Markdown 评议产物。",
                "seed_key": "mdt-parallel-approval",
                "nodes": [
                    {
                        "key": "oncology_node", "label": "肿瘤内科初审", "agent_id": by_seed["mdt-oncology"]["id"],
                        "prompt_template": "请以肿瘤内科视角审阅以下冻结病例与时间线：\n{{case_summary}}\n\n时间线：\n{{frozen_timeline}}\n\n缺件扫描：{{missing_fields}}\n\n补充说明：{{input}}",
                        "requires_approval": False, "position": {"x": 60, "y": 40},
                    },
                    {
                        "key": "radiology_node", "label": "影像科初审", "agent_id": by_seed["mdt-radiology"]["id"],
                        "prompt_template": "请以影像科视角核对病例影像与证据注册表：\n{{case_summary}}\n\n证据表：\n{{evidence_registry}}\n\n补充说明：{{input}}",
                        "requires_approval": False, "position": {"x": 60, "y": 170},
                    },
                    {
                        "key": "surgery_node", "label": "胸外科初审", "agent_id": by_seed["mdt-surgery"]["id"],
                        "prompt_template": "请以胸外科视角核对手术及操作资料：\n{{case_summary}}\n\n时间线：\n{{frozen_timeline}}\n\n补充说明：{{input}}",
                        "requires_approval": False, "position": {"x": 60, "y": 300},
                    },
                    {
                        "key": "pathology_node", "label": "病理科初审", "agent_id": by_seed["mdt-pathology"]["id"],
                        "prompt_template": "请以病理与分子科视角核查确诊与靶点检测：\n{{case_summary}}\n\n证据表：\n{{evidence_registry}}\n\n补充说明：{{input}}",
                        "requires_approval": False, "position": {"x": 60, "y": 430},
                    },
                    {
                        "key": "chair_summary", "label": "主任审批与协同汇总", "agent_id": by_seed["mdt-chair"]["id"],
                        "prompt_template": (
                            "请汇总四位专科意见并输出结构化 JSON 产物（type=markdown）：\n"
                            "【肿瘤内科】\n{{node:oncology_node}}\n\n"
                            "【影像科】\n{{node:radiology_node}}\n\n"
                            "【胸外科】\n{{node:surgery_node}}\n\n"
                            "【病理科】\n{{node:pathology_node}}"
                        ),
                        "requires_approval": True, "position": {"x": 460, "y": 230},
                    },
                ],
                "edges": [
                    {"source": "oncology_node", "target": "chair_summary"},
                    {"source": "radiology_node", "target": "chair_summary"},
                    {"source": "surgery_node", "target": "chair_summary"},
                    {"source": "pathology_node", "target": "chair_summary"},
                ],
            })
            created.append(wf1)
        else:
            created.append(self.get_workflow(existing_wfs["mdt-parallel-approval"]["id"]))

        if "echo-parallel-review" not in existing_wfs:
            wf2 = self.create_workflow({
                "name": "并行三路评审汇总模板",
                "description": "复刻 Echo-WorkStation 并行评审模板：代码契约、时序安全、统计严谨三路并行评审 → 汇总报告。",
                "seed_key": "echo-parallel-review",
                "nodes": [
                    {
                        "key": "review_code", "label": "代码与契约评审", "agent_id": by_seed["echo-review-code"]["id"],
                        "prompt_template": "请从代码质量与 API 契约视角评审：\n{{input}}\n{{case_summary}}",
                        "requires_approval": False, "position": {"x": 80, "y": 70},
                    },
                    {
                        "key": "review_safety", "label": "时序防泄漏审计", "agent_id": by_seed["echo-review-safety"]["id"],
                        "prompt_template": "请核查历史截点边界与未定位资料隔离：\n{{input}}\n{{frozen_timeline}}",
                        "requires_approval": False, "position": {"x": 80, "y": 220},
                    },
                    {
                        "key": "review_thesis", "label": "统计严谨性复核", "agent_id": by_seed["echo-review-thesis"]["id"],
                        "prompt_template": "请从论文统计方法学视角复核：\n{{input}}\n{{missing_fields}}",
                        "requires_approval": False, "position": {"x": 80, "y": 370},
                    },
                    {
                        "key": "summary", "label": "评审汇总报告", "agent_id": by_seed["mdt-chair"]["id"],
                        "prompt_template": (
                            "请将以下三路评审合并为最终 Markdown 产物（JSON 格式）：\n"
                            "代码：\n{{node:review_code}}\n\n安全：\n{{node:review_safety}}\n\n统计：\n{{node:review_thesis}}"
                        ),
                        "requires_approval": False, "position": {"x": 450, "y": 220},
                    },
                ],
                "edges": [
                    {"source": "review_code", "target": "summary"},
                    {"source": "review_safety", "target": "summary"},
                    {"source": "review_thesis", "target": "summary"},
                ],
            })
            created.append(wf2)
        else:
            created.append(self.get_workflow(existing_wfs["echo-parallel-review"]["id"]))
        return created

    # ── Context Freeze & Tool Probes ─────────────────────────────────────────

    def _prepare_case_context(
        self,
        case_id: str | None,
        case_version: int | None,
        trigger_event_id: str | None,
    ) -> dict[str, Any]:
        if not case_id:
            return {
                "case_id": None,
                "case_version": None,
                "trigger_event_id": None,
                "case_summary": "未绑定病例，当前为纯文本自定义编排任务。",
                "frozen_timeline": "无病例时间线。",
                "evidence_registry_text": "无注册临床证据。",
                "missing_fields_text": "无病例缺失扫描。",
                "visible_event_count": 0,
                "registry": [],
                "strict_missing": [],
                "derived_readiness": [],
                "conflicts": [],
            }
        raw_case = self.research.store.case(case_id, case_version)
        case = ResearchCase.model_validate(raw_case)
        target_id = trigger_event_id or case.timeline[-1].event_id
        frozen = freeze_context(case, target_id)
        trigger = frozen.timeline[-1]
        reg = evidence_registry(frozen)
        conflicts = source_conflicts(frozen, list(ROLES))
        strict_missing, derived = cutoff_requirements(frozen)
        derived_keys = {item["fact_key"] for item in derived}
        effective_missing = [k for k in strict_missing if k not in derived_keys]

        # Static demographics and the total record count need not be known at this cutoff.
        summary = (
            f"病例 {frozen.case_id} (v{frozen.version}) · "
            f"截点 {trigger.event_id} ({trigger.occurred_at}, {trigger.event_type}) · "
            f"可见事件 {len(frozen.timeline)} 条"
        )
        timeline_lines = [
            f"- [{ev.event_id}] {ev.occurred_at.isoformat()} ({ev.event_type}) {ev.title}: "
            f"{json.dumps(ev.facts, ensure_ascii=False)}"
            for ev in frozen.timeline
        ]
        references = [
            f"{item['fact_key']} ← {item['rule_id']} ({', '.join(item['supporting_evidence_ids'])}，距截点 {item['source_age_days']} 天)"
            for item in derived
        ]
        current_ids = current_fact_evidence_ids(frozen)
        cited = [eid for item in derived for eid in item["supporting_evidence_ids"]]
        cited.extend(ref["evidence_id"] for ref in reg
                     if ref["evidence_id"] in current_ids and ref["fact_key"] in REQUIRED[trigger.event_type])
        cited.extend(eid for conflict in conflicts for eid in conflict["evidence_ids"])
        if not cited:
            cited = [ref["evidence_id"] for ref in reg if ref["evidence_id"] in current_ids][-3:]
        # A long chart must not crowd the actual sources out of an evidence-only node.
        # Include all cited evidence, then fill the remaining space from the recent history.
        selected = set(cited)
        for item in reversed(reg):
            if len(selected) >= 60:
                break
            selected.add(item["evidence_id"])
        reg_lines = [
            f"- {item['evidence_id']} => {item['quote_or_fact']} (来源: {item['source_name']})"
            for item in reg if item["evidence_id"] in selected
        ]
        if len(reg_lines) < len(reg):
            reg_lines.insert(0, f"截点内共 {len(reg)} 条证据，列出 {len(reg_lines)} 条，含审阅依据和近期记录。")
        missing_summary = (
            f"严格规则缺件={strict_missing}。可溯源派生补齐={references}。"
            f"派生后仍缺={effective_missing}。同日来源冲突={len(conflicts)} 项"
        )
        return {
            "canonical_rule_version": CANONICAL_RULE_VERSION,
            "review_evidence_ids": list(dict.fromkeys(cited)),
            "case_id": frozen.case_id,
            "case_version": frozen.version,
            "trigger_event_id": trigger.event_id,
            "case_summary": summary,
            "frozen_timeline": "\n".join(timeline_lines),
            "evidence_registry_text": "\n".join(reg_lines),
            "missing_fields_text": missing_summary,
            "visible_event_count": len(frozen.timeline),
            "registry": reg,
            "strict_missing": strict_missing,
            "derived_readiness": derived,
            "conflicts": conflicts,
        }

    def _run_readonly_tools(self, toolset: str, ctx: dict[str, Any]) -> list[dict]:
        if toolset == "none":
            return []
        # Older text-only snapshots predate visible_event_count and contain no timeline.
        count = ctx["visible_event_count"] if ctx["case_id"] else 0
        logs = [
            {
                "tool": "case_timeline",
                "status": "ok",
                "summary": f"截取至截点共 {count} 条事件，隔离未来与无日期记录。",
            },
            {
                "tool": "missing_fields",
                "status": "ok",
                "summary": ctx["missing_fields_text"],
            },
        ]
        if toolset == "evidence_readonly":
            logs.append({
                "tool": "evidence_lookup",
                "status": "ok",
                "summary": f"检索到 {len(ctx['registry'])} 条已注册证据与 {len(ctx['conflicts'])} 项同日冲突。",
            })
        return logs

    def _execute_agent_turn(
        self,
        agent: dict,
        prompt_text: str,
        ctx: dict[str, Any],
        mode: str,
        node_key: str,
        node_outputs: dict[str, str],
    ) -> tuple[str, str, list[dict]]:
        tool_logs = self._run_readonly_tools(agent["toolset"], ctx)
        if mode == "mock":
            derived_keys = [d["fact_key"] for d in ctx["derived_readiness"]]
            conflict_cnt = len(ctx["conflicts"])
            still_missing = set(ctx["strict_missing"]).difference(derived_keys)
            reasoning = (
                f"1. 读取角色设定「{agent['name']}」（工具集：{agent['toolset']}，输出契约：{agent['output_contract']}）。\n"
                f"2. 核对截点上下文：{ctx['case_summary']}\n"
                f"3. 只读工具检查：{ctx['missing_fields_text']}。\n"
                f"4. 确定性结论：{'存在同日来源矛盾，建议暂缓核对' if conflict_cnt else '可溯源规则派生补齐 ' + str(derived_keys) if derived_keys else '按当前可见证据给出结构化意见'}。"
            )
            if node_key in {"chair_summary", "summary"} or agent["role_tag"] == "chair":
                upstream_md = "\n\n".join(
                    f"### 节点 `{k}` 输出\n{v}" for k, v in node_outputs.items()
                )
                md_body = (
                    f"# {agent['name']}协同汇总报告\n\n"
                    f"- **病例与截点**：{ctx['case_summary']}\n"
                    f"- **规则与缺失状态**：{ctx['missing_fields_text']}\n\n"
                    f"## 各分支节点独立审阅意见\n\n{upstream_md or prompt_text[:400]}"
                )
                output_text = json.dumps(
                    {
                        "type": "markdown",
                        "title": f"MDT 协同编排汇总（{ctx['case_id'] or '自定义任务'}）",
                        "content": md_body,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            else:
                decision = (
                    "DEFER_DECISION"
                    if conflict_cnt
                    else "NEED_MORE_INFORMATION"
                    if still_missing
                    else "READY_FOR_REVIEW"
                )
                evidence_sample = ctx.get("review_evidence_ids", [])
                output_text = (
                    f"[{agent['name']}] 结论：{decision}\n"
                    f"- 关注维度：{agent['description']}\n"
                    f"- 引用证据：{', '.join(evidence_sample) if evidence_sample else '无病例证据'}\n"
                    f"- 资料检查：{ctx['missing_fields_text']}"
                )
            return output_text, reasoning, tool_logs

        if mode == "llm":
            settings = self.research.settings
            with settings._lock:
                if agent["model_profile_id"]:
                    cfg = settings._profile_config(agent["model_profile_id"])
                else:
                    cfg, _ = settings._resolve("default")
                    if cfg is None:
                        raise APIError(409, "LLM_NOT_CONFIGURED", "尚未配置共享或方案模型连接，无法以大模型模式运行。")
                llm = RunLLM(cfg, transport=settings._transport, resolver=settings._resolver)

            schema = {
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "title": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["type", "title", "content"],
                "additionalProperties": False,
            } if (node_key in {"chair_summary", "summary"} or agent["role_tag"] == "chair") else {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "decision": {"type": "string"},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}},
                    "recommendations": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["summary", "decision", "evidence_ids", "recommendations"],
                "additionalProperties": False,
            }
            messages = [
                {"role": "system", "content": agent["system_prompt"]},
                {"role": "user", "content": prompt_text},
            ]
            result, _ = llm._request(messages, schema, "orchestration_node_output", lambda raw: raw)
            reasoning = llm.last_reasoning or "（模型未单独返回 reasoning_content，已完整保留结构化输出）"
            return json.dumps(result, ensure_ascii=False, indent=2), reasoning, tool_logs

        raise APIError(422, "INVALID_MODE", "运行模式仅支持 mock 或 llm。")

    # ── Single-Agent Trial ───────────────────────────────────────────────────

    def trial_agent(self, agent_id: str, payload: dict) -> dict:
        agent = self.get_agent(agent_id)
        prompt = str(payload.get("prompt", "")).strip()
        if not prompt:
            raise APIError(422, "INVALID_TRIAL_PROMPT", "试跑提示词不能为空。")
        mode = payload.get("mode", "mock")
        ctx = self._prepare_case_context(
            payload.get("case_id") or None,
            payload.get("case_version"),
            payload.get("trigger_event_id") or None,
        )
        rendered = (
            f"{prompt}\n\n病例背景：{ctx['case_summary']}\n"
            f"时间线：\n{ctx['frozen_timeline']}\n\n缺失扫描：{ctx['missing_fields_text']}"
            if ctx["case_id"]
            else prompt
        )
        output_text, reasoning, tool_logs = self._execute_agent_turn(agent, rendered, ctx, mode, "trial", {})
        return {
            "agent_id": agent["id"],
            "agent_name": agent["name"],
            "mode": mode,
            "case_id": ctx["case_id"],
            "trigger_event_id": ctx["trigger_event_id"],
            "prompt_rendered": rendered,
            "reasoning_text": reasoning,
            "tool_logs": tool_logs,
            "output_text": output_text,
            "parsed_artifact": parse_artifact_output(output_text),
        }

    # ── Workflow Runs, Approval, Cancel, Recovery & Resume ───────────────────

    def _read_run(self, run_id: str) -> dict:
        row = self.store._db.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise APIError(404, "WORKFLOW_RUN_NOT_FOUND", f"未找到编排运行：{run_id}")
        nodes = [
            {
                "id": nr["id"],
                "run_id": nr["run_id"],
                "node_key": nr["node_key"],
                "label": nr["label"],
                "agent_id": nr["agent_id"],
                "agent_name": nr["agent_name"],
                "status": nr["status"],
                "prompt_rendered": nr["prompt_rendered"],
                "reasoning_text": nr["reasoning_text"],
                "tool_logs": _safe_json(nr["tool_logs_json"], []),
                "output_text": nr["output_text"],
                "error": nr["error"],
                "started_at": nr["started_at"],
                "finished_at": nr["finished_at"],
            }
            for nr in self.store._db.execute(
                "SELECT * FROM workflow_run_nodes WHERE run_id=? ORDER BY created_at, node_key", (run_id,)
            ).fetchall()
        ]
        artifacts = [
            {
                "id": ar["id"],
                "run_id": ar["run_id"],
                "node_key": ar["node_key"],
                "name": ar["name"],
                "kind": ar["kind"],
                "content": ar["content"],
                "created_at": ar["created_at"],
            }
            for ar in self.store._db.execute(
                "SELECT * FROM artifacts WHERE run_id=? ORDER BY created_at DESC", (run_id,)
            ).fetchall()
        ]
        snapshot = _safe_json(row["input_snapshot_json"], {})
        return {
            "id": row["id"],
            "kind": row["kind"],
            "template_id": row["template_id"],
            "template_name": snapshot.get("template", {}).get("name", ""),
            "case_id": row["case_id"],
            "case_version": row["case_version"],
            "trigger_event_id": row["trigger_event_id"],
            "mode": row["mode"],
            "status": row["status"],
            "template_snapshot": snapshot.get("template", {"nodes": [], "edges": []}),
            "input_text": snapshot.get("input_text", ""),
            "output": _safe_json(row["output_json"], None),
            "error": row["error"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "created_at": row["created_at"],
            "nodes": nodes,
            "artifacts": artifacts,
        }

    def list_runs(self) -> list[dict]:
        with self.store._lock:
            rows = self.store._db.execute(
                "SELECT id FROM workflow_runs ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
            return [self._read_run(r["id"]) for r in rows]

    def get_run(self, run_id: str) -> dict:
        with self.store._lock:
            return self._read_run(run_id)

    def start_workflow_run(self, payload: dict) -> dict:
        template_id = payload.get("template_id")
        if not template_id:
            raise APIError(422, "INVALID_RUN_REQUEST", "请选择要运行的工作流模板。")
        wf = self.get_workflow(template_id)
        mode = payload.get("mode", "mock")
        if mode not in {"mock", "llm"}:
            raise APIError(422, "INVALID_MODE", "运行模式仅支持 mock 或 llm。")
        input_text = str(payload.get("input_text", "")).strip()
        ctx = self._prepare_case_context(
            payload.get("case_id") or None,
            payload.get("case_version"),
            payload.get("trigger_event_id") or None,
        )
        agents_snapshot = {a["id"]: a for a in self.list_agents()}
        template_snapshot = {
            "id": wf["id"],
            "name": wf["name"],
            "nodes": wf["nodes"],
            "edges": wf["edges"],
        }
        snapshot = {
            "input_text": input_text,
            "template": template_snapshot,
            "agents": agents_snapshot,
            "context": ctx,
            "context_version": CONTEXT_VERSION,
        }
        run_id = _new_id("wfrun")
        now = _utcnow()
        with self.store._lock, self.store._db:
            self.store._db.execute(
                """INSERT INTO workflow_runs
                   (id, kind, template_id, agent_id, case_id, case_version, trigger_event_id, mode, status,
                    input_snapshot_json, started_at, created_at)
                   VALUES (?, 'workflow', ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    template_id,
                    ctx["case_id"],
                    ctx["case_version"],
                    ctx["trigger_event_id"],
                    mode,
                    RUN_RUNNING,
                    json.dumps(snapshot, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            for node in wf["nodes"]:
                agent = agents_snapshot.get(node["agent_id"]) or {"name": "未知 Agent"}
                self.store._db.execute(
                    """INSERT INTO workflow_run_nodes
                       (id, run_id, node_key, label, agent_id, agent_name, status, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (_new_id("nr"), run_id, node["key"], node["label"], node["agent_id"], agent["name"], NODE_PENDING, now),
                )
        self._schedule(run_id)
        return self.get_run(run_id)

    def _schedule(self, run_id: str) -> None:
        if self._closed:
            return
        to_launch: list[tuple[dict, dict, dict, dict, str, dict[str, str], str]] = []
        with self.store._lock, self.store._db:
            row = self.store._db.execute("SELECT * FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row or row["status"] not in {RUN_RUNNING, RUN_AWAITING}:
                return
            snapshot = _safe_json(row["input_snapshot_json"], {})
            tpl = snapshot.get("template", {"nodes": [], "edges": []})
            agents_map = snapshot.get("agents", {})
            ctx = snapshot.get("context", {})
            input_text = snapshot.get("input_text", "")
            mode = row["mode"]

            node_rows = self.store._db.execute(
                "SELECT * FROM workflow_run_nodes WHERE run_id=?", (run_id,)
            ).fetchall()
            outputs = {nr["node_key"]: nr["output_text"] for nr in node_rows if nr["status"] == NODE_SUCCESS}

            for nr in node_rows:
                if nr["status"] not in {NODE_PENDING, NODE_APPROVED}:
                    continue
                upstream = [e["source"] for e in tpl["edges"] if e["target"] == nr["node_key"]]
                if not all(src in outputs for src in upstream):
                    continue
                node_def = next((n for n in tpl["nodes"] if n["key"] == nr["node_key"]), None)
                if not node_def:
                    continue
                if node_def.get("requires_approval") and nr["status"] == NODE_PENDING:
                    self.store._db.execute(
                        "UPDATE workflow_run_nodes SET status=? WHERE id=?", (NODE_AWAITING, nr["id"])
                    )
                else:
                    self.store._db.execute(
                        "UPDATE workflow_run_nodes SET status=?, started_at=?, error=NULL WHERE id=?",
                        (NODE_RUNNING, _utcnow(), nr["id"]),
                    )
                    agent = agents_map.get(node_def["agent_id"])
                    to_launch.append((dict(nr), node_def, agent, ctx, input_text, dict(outputs), mode))

            self._converge_locked(run_id)

        for nr_dict, node_def, agent, ctx, input_text, outputs, mode in to_launch:
            if not self._closed:
                self._pool.submit(
                    self._execute_node,
                    run_id,
                    nr_dict,
                    node_def,
                    agent,
                    ctx,
                    input_text,
                    outputs,
                    mode,
                )

    def _execute_node(
        self,
        run_id: str,
        nr_dict: dict,
        node_def: dict,
        agent: dict | None,
        ctx: dict,
        input_text: str,
        outputs: dict[str, str],
        mode: str,
    ) -> None:
        nr_id = nr_dict["id"]
        node_key = nr_dict["node_key"]
        try:
            if agent is None:
                raise APIError(404, "AGENT_NOT_FOUND", f"快照缺少 Agent：{node_def['agent_id']}")
            rendered = render_workflow_prompt(
                node_def["prompt_template"],
                input_text=input_text,
                case_summary=ctx.get("case_summary", ""),
                frozen_timeline=ctx.get("frozen_timeline", ""),
                evidence_registry_text=ctx.get("evidence_registry_text", ""),
                missing_fields_text=ctx.get("missing_fields_text", ""),
                node_outputs=outputs,
            )
            output_text, reasoning, tool_logs = self._execute_agent_turn(
                agent, rendered, ctx, mode, node_key, outputs
            )
            artifact = parse_artifact_output(output_text)
            with self.store._lock, self.store._db:
                cur = self.store._db.execute("SELECT status FROM workflow_run_nodes WHERE id=?", (nr_id,)).fetchone()
                if not cur or cur["status"] != NODE_RUNNING:
                    return
                now = _utcnow()
                self.store._db.execute(
                    """UPDATE workflow_run_nodes
                       SET status=?, prompt_rendered=?, reasoning_text=?, tool_logs_json=?, output_text=?, finished_at=?
                       WHERE id=?""",
                    (NODE_SUCCESS, rendered, reasoning, json.dumps(tool_logs, ensure_ascii=False), output_text, now, nr_id),
                )
                if artifact:
                    self.store._db.execute(
                        "INSERT INTO artifacts (id, run_id, node_key, name, kind, content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (_new_id("art"), run_id, node_key, artifact["name"], artifact["kind"], artifact["content"], now),
                    )
        except Exception as exc:
            msg = exc.message if isinstance(exc, APIError) else str(exc)[:200] or type(exc).__name__
            with self.store._lock, self.store._db:
                cur = self.store._db.execute("SELECT status FROM workflow_run_nodes WHERE id=?", (nr_id,)).fetchone()
                if cur and cur["status"] == NODE_RUNNING:
                    self.store._db.execute(
                        "UPDATE workflow_run_nodes SET status=?, error=?, finished_at=? WHERE id=?",
                        (NODE_FAILED, msg, _utcnow(), nr_id),
                    )
        finally:
            self._schedule(run_id)

    def _converge_locked(self, run_id: str) -> None:
        row = self.store._db.execute("SELECT status FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
        if not row or row["status"] not in {RUN_RUNNING, RUN_AWAITING}:
            return
        nodes = self.store._db.execute("SELECT node_key, status, output_text, error FROM workflow_run_nodes WHERE run_id=?", (run_id,)).fetchall()
        statuses = {n["status"] for n in nodes}
        if NODE_RUNNING in statuses or NODE_APPROVED in statuses or NODE_PENDING in statuses:
            if NODE_RUNNING not in statuses and NODE_APPROVED not in statuses and NODE_AWAITING in statuses:
                self.store._db.execute("UPDATE workflow_runs SET status=? WHERE id=?", (RUN_AWAITING, run_id))
            elif row["status"] == RUN_AWAITING and (NODE_RUNNING in statuses or NODE_APPROVED in statuses):
                self.store._db.execute("UPDATE workflow_runs SET status=? WHERE id=?", (RUN_RUNNING, run_id))
            return
        if NODE_AWAITING in statuses:
            self.store._db.execute("UPDATE workflow_runs SET status=? WHERE id=?", (RUN_AWAITING, run_id))
            return
        failed = [n for n in nodes if n["status"] == NODE_FAILED]
        if failed:
            err = "节点执行失败：" + "; ".join(f"{n['node_key']}({n['error'] or '错误'})" for n in failed)
            self.store._db.execute(
                "UPDATE workflow_runs SET status=?, finished_at=?, error=? WHERE id=?",
                (RUN_FAILED, _utcnow(), err, run_id),
            )
            return
        output = {n["node_key"]: n["output_text"] for n in nodes}
        self.store._db.execute(
            "UPDATE workflow_runs SET status=?, finished_at=?, output_json=? WHERE id=?",
            (RUN_SUCCESS, _utcnow(), json.dumps(output, ensure_ascii=False), run_id),
        )

    def approve_node(self, run_id: str, node_key: str) -> dict:
        with self.store._lock, self.store._db:
            nr = self.store._db.execute(
                """SELECT n.id, n.status, r.case_id, r.input_snapshot_json
                   FROM workflow_run_nodes n JOIN workflow_runs r ON n.run_id=r.id
                   WHERE n.run_id=? AND n.node_key=?""", (run_id, node_key)
            ).fetchone()
            if not nr:
                raise APIError(404, "NODE_NOT_FOUND", f"运行中不存在节点：{node_key}")
            if nr["status"] != NODE_AWAITING:
                raise APIError(409, "NODE_NOT_AWAITING", f"节点当前状态为 {nr['status']}，无需审批。")
            if _legacy_case_context(nr):
                raise APIError(409, "LEGACY_CASE_CONTEXT", LEGACY_CASE_MESSAGE)
            self.store._db.execute("UPDATE workflow_run_nodes SET status=? WHERE id=?", (NODE_APPROVED, nr["id"]))
            self.store._db.execute("UPDATE workflow_runs SET status=? WHERE id=?", (RUN_RUNNING, run_id))
        self._schedule(run_id)
        return self.get_run(run_id)

    def cancel_run(self, run_id: str) -> dict:
        with self.store._lock, self.store._db:
            row = self.store._db.execute("SELECT status FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise APIError(404, "WORKFLOW_RUN_NOT_FOUND", f"未找到编排运行：{run_id}")
            if row["status"] in {RUN_SUCCESS, RUN_FAILED, RUN_CANCELLED}:
                return self._read_run(run_id)
            now = _utcnow()
            self.store._db.execute(
                "UPDATE workflow_run_nodes SET status=?, finished_at=? WHERE run_id=? AND status IN (?, ?, ?, ?)",
                (NODE_CANCELLED, now, run_id, NODE_PENDING, NODE_RUNNING, NODE_AWAITING, NODE_APPROVED),
            )
            self.store._db.execute(
                "UPDATE workflow_runs SET status=?, finished_at=?, error='用户已取消' WHERE id=?",
                (RUN_CANCELLED, now, run_id),
            )
        return self.get_run(run_id)

    def recover(self) -> int:
        """Mark interrupted in-flight runs as failed/interrupted on process startup so they can resume."""
        with self.store._lock, self.store._db:
            rows = self.store._db.execute(
                "SELECT id, case_id, input_snapshot_json FROM workflow_runs WHERE status IN (?, ?)", (RUN_RUNNING, RUN_AWAITING)
            ).fetchall()
            now = _utcnow()
            for r in rows:
                self.store._db.execute(
                    "UPDATE workflow_run_nodes SET status=?, finished_at=?, error='应用重启中断' WHERE run_id=? AND status IN (?, ?, ?)",
                    (NODE_INTERRUPTED, now, r["id"], NODE_RUNNING, NODE_AWAITING, NODE_APPROVED),
                )
                error = LEGACY_CASE_MESSAGE if _legacy_case_context(r) else "应用重启中断，可点击断点恢复（resume）"
                self.store._db.execute(
                    "UPDATE workflow_runs SET status=?, error=? WHERE id=?", (RUN_FAILED, error, r["id"])
                )
            return len(rows)

    def resume_run(self, run_id: str) -> dict:
        with self.store._lock, self.store._db:
            row = self.store._db.execute("SELECT status, case_id, input_snapshot_json FROM workflow_runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise APIError(404, "WORKFLOW_RUN_NOT_FOUND", f"未找到编排运行：{run_id}")
            if row["status"] != RUN_FAILED:
                raise APIError(409, "RUN_NOT_RESUMABLE", f"当前状态 {row['status']} 不可恢复，仅失败/中断运行可断点恢复。")
            if _legacy_case_context(row):
                raise APIError(409, "LEGACY_CASE_CONTEXT", LEGACY_CASE_MESSAGE)
            self.store._db.execute(
                "UPDATE workflow_run_nodes SET status=?, error=NULL WHERE run_id=? AND status IN (?, ?)",
                (NODE_PENDING, run_id, NODE_INTERRUPTED, NODE_FAILED),
            )
            self.store._db.execute(
                "UPDATE workflow_runs SET status=?, error=NULL, finished_at=NULL WHERE id=?",
                (RUN_RUNNING, run_id),
            )
        self._schedule(run_id)
        return self.get_run(run_id)

    # ── Artifacts ────────────────────────────────────────────────────────────

    def list_artifacts(self, run_id: str | None = None) -> list[dict]:
        with self.store._lock:
            rows = (
                self.store._db.execute("SELECT * FROM artifacts WHERE run_id=? ORDER BY created_at DESC", (run_id,)).fetchall()
                if run_id
                else self.store._db.execute("SELECT * FROM artifacts ORDER BY created_at DESC LIMIT 200").fetchall()
            )
            return [
                {
                    "id": r["id"],
                    "run_id": r["run_id"],
                    "node_key": r["node_key"],
                    "name": r["name"],
                    "kind": r["kind"],
                    "content": r["content"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def create_artifact(self, payload: dict) -> dict:
        name = str(payload.get("name", "")).strip()
        kind = payload.get("kind", "markdown")
        content = str(payload.get("content", "")).strip()
        if not name or not content:
            raise APIError(422, "INVALID_ARTIFACT", "产物名称与内容不能为空。")
        if kind not in ARTIFACT_KINDS:
            raise APIError(422, "INVALID_ARTIFACT", f"产物类型仅支持：{', '.join(ARTIFACT_KINDS)}")
        art_id = _new_id("art")
        now = _utcnow()
        with self.store._lock, self.store._db:
            self.store._db.execute(
                "INSERT INTO artifacts (id, run_id, node_key, name, kind, content, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (art_id, payload.get("run_id") or None, payload.get("node_key") or None, name[:120], kind, content, now),
            )
            row = self.store._db.execute("SELECT * FROM artifacts WHERE id=?", (art_id,)).fetchone()
            return {
                "id": row["id"], "run_id": row["run_id"], "node_key": row["node_key"],
                "name": row["name"], "kind": row["kind"], "content": row["content"], "created_at": row["created_at"],
            }

    def delete_artifact(self, artifact_id: str) -> dict:
        with self.store._lock, self.store._db:
            cur = self.store._db.execute("DELETE FROM artifacts WHERE id=?", (artifact_id,))
            if cur.rowcount == 0:
                raise APIError(404, "ARTIFACT_NOT_FOUND", f"未找到产物：{artifact_id}")
        return {"deleted": True, "artifact_id": artifact_id}
