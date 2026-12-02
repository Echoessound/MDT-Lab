import { useEffect, useMemo, useRef, useState, type CSSProperties, type PointerEvent as ReactPointerEvent } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { Link, useSearchParams } from 'react-router-dom';
import { ErrorState, Icon, Loading, Modal, dateTime, shortId } from '../ui';
import { researchApi } from './api';
import { InlineError } from './components';
import { TabPanelTransition, WorkspaceViews } from './workspace-controls';
import type {
  AgentTrialResult,
  CustomAgent,
  OrchestrationArtifact,
  OrchestrationEdge,
  OrchestrationNode,
  OrchestrationRun,
  OrchestrationRunNode,
} from './schemas';
import './orchestration-studio.css';

const studioTabs = [
  { key: 'workflows', label: 'DAG 编排设计' },
  { key: 'runs', label: '运行与审批中心' },
  { key: 'agents', label: '自定义 Agent' },
  { key: 'artifacts', label: '产物预览库' },
] as const;

type StudioTab = (typeof studioTabs)[number]['key'];

const nodeStatusLabel: Record<string, string> = {
  pending: '等待上游',
  running: '执行中',
  awaiting_approval: '待人工审批',
  approved: '已放行',
  success: '已完成',
  failed: '失败',
  cancelled: '已取消',
  interrupted: '中断待恢复',
};

const NODE_WIDTH = 210;
const NODE_HEIGHT = 82;

function edgePath(sx: number, sy: number, tx: number, ty: number): string {
  const dx = Math.max(48, Math.abs(tx - sx) * 0.45);
  return `M ${sx} ${sy} C ${sx + dx} ${sy}, ${tx - dx} ${ty}, ${tx} ${ty}`;
}

export function ArtifactPreview({ artifact }: { artifact: Pick<OrchestrationArtifact, 'name' | 'kind' | 'content'> }) {
  if (artifact.kind === 'json') {
    let pretty = artifact.content;
    try {
      pretty = JSON.stringify(JSON.parse(artifact.content), null, 2);
    } catch {
      /* keep raw */
    }
    return <pre className="json-view">{pretty}</pre>;
  }
  if (artifact.kind === 'code') {
    return <pre className="json-view">{artifact.content}</pre>;
  }
  if (artifact.kind === 'table') {
    try {
      const parsed = JSON.parse(artifact.content);
      if (Array.isArray(parsed) && parsed.length > 0 && typeof parsed[0] === 'object' && parsed[0] !== null) {
        const cols = Object.keys(parsed[0] as Record<string, unknown>);
        return (
          <div className="orch-table-wrap">
            <table className="orch-preview-table">
              <thead><tr>{cols.map(c => <th key={c}>{c}</th>)}</tr></thead>
              <tbody>
                {parsed.map((row, idx) => (
                  <tr key={idx}>
                    {cols.map(c => <td key={c}>{String((row as Record<string, unknown>)[c] ?? '')}</td>)}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      }
    } catch {
      /* fallback to text */
    }
  }
  return <div className="orch-output-box">{artifact.content}</div>;
}

function AgentsTab({ agents }: { agents: CustomAgent[] }) {
  const client = useQueryClient();
  const toolsets = useQuery({ queryKey: ['orch-toolsets'], queryFn: researchApi.orchestration.toolsets });
  const profiles = useQuery({ queryKey: ['llm-profiles'], queryFn: researchApi.modelProfiles });
  const cases = useQuery({ queryKey: ['research-cases'], queryFn: researchApi.cases });

  const [selectedId, setSelectedId] = useState<string | null>(agents[0]?.id ?? null);
  const [name, setName] = useState('');
  const [roleTag, setRoleTag] = useState('specialist');
  const [description, setDescription] = useState('');
  const [systemPrompt, setSystemPrompt] = useState('');
  const [toolset, setToolset] = useState<'none' | 'timeline_readonly' | 'evidence_readonly'>('evidence_readonly');
  const [outputContract, setOutputContract] = useState<'mdt_opinion' | 'artifact_freeform'>('artifact_freeform');
  const [profileId, setProfileId] = useState<string>('');

  const [trialPrompt, setTrialPrompt] = useState('请核查该病例当前截点资料是否充分且无冲突。');
  const [trialCaseId, setTrialCaseId] = useState('');
  const [trialMode, setTrialMode] = useState<'mock' | 'llm'>('mock');
  const [trialOutput, setTrialOutput] = useState<AgentTrialResult>();

  const selected = agents.find(a => a.id === selectedId) ?? null;

  useEffect(() => {
    if (!selected) return;
    setName(selected.name);
    setRoleTag(selected.role_tag);
    setDescription(selected.description);
    setSystemPrompt(selected.system_prompt);
    setToolset(selected.toolset);
    setOutputContract(selected.output_contract);
    setProfileId(selected.model_profile_id ?? '');
  }, [selected?.id]);

  const startNew = () => {
    setSelectedId(null);
    setName('');
    setRoleTag('specialist');
    setDescription('');
    setSystemPrompt('你是 MDT 科研审阅专家（模型 {{model}}）。请严格依据冻结截点时间线输出结构化结论。');
    setToolset('evidence_readonly');
    setOutputContract('artifact_freeform');
    setProfileId('');
    setTrialOutput(undefined);
  };

  const saveAgent = useMutation({
    mutationFn: () => {
      const payload = {
        name,
        role_tag: roleTag,
        description,
        system_prompt: systemPrompt,
        toolset,
        model_profile_id: profileId || null,
        output_contract: outputContract,
      };
      return selectedId
        ? researchApi.orchestration.updateAgent(selectedId, payload)
        : researchApi.orchestration.createAgent(payload);
    },
    onSuccess: saved => {
      void client.invalidateQueries({ queryKey: ['orch-agents'] });
      setSelectedId(saved.id);
    },
  });

  const deleteAgent = useMutation({
    mutationFn: (id: string) => researchApi.orchestration.deleteAgent(id),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['orch-agents'] });
      startNew();
    },
  });

  const runTrial = useMutation({
    mutationFn: () => {
      if (!selectedId) throw new Error('请先保存 Agent 再试跑。');
      return researchApi.orchestration.trialAgent(selectedId, {
        prompt: trialPrompt,
        case_id: trialCaseId || null,
        mode: trialMode,
      });
    },
    onSuccess: res => setTrialOutput(res),
  });

  return (
    <div className="orch-split">
      <section className="panel">
        <div className="orch-toolbar">
          <strong>Agent 角色库（{agents.length}）</strong>
          <button type="button" className="button primary" onClick={startNew}>＋ 新建 Agent</button>
        </div>
        <div className="orch-list">
          {agents.map(a => (
            <button
              key={a.id}
              type="button"
              className={`orch-list-item ${a.id === selectedId ? 'is-selected' : ''}`}
              aria-selected={a.id === selectedId}
              onClick={() => { setSelectedId(a.id); setTrialOutput(undefined); }}
            >
              <strong>{a.name}</strong>
              <small>{a.role_tag} · 工具集 {a.toolset}</small>
            </button>
          ))}
        </div>
      </section>

      <div className="orch-form-grid">
        <section className="panel orch-form-grid">
          <div className="orch-toolbar">
            <h2 className="orch-toolbar-grow">{selectedId ? '编辑 Agent Persona' : '新建自定义 Agent'}</h2>
            {selectedId && (
              <button
                type="button"
                className="button secondary"
                disabled={deleteAgent.isPending}
                onClick={() => deleteAgent.mutate(selectedId)}
              >
                删除 Agent
              </button>
            )}
            <button
              type="button"
              className="button primary"
              disabled={saveAgent.isPending}
              onClick={() => saveAgent.mutate()}
            >
              {saveAgent.isPending ? '保存中…' : selectedId ? '保存修改' : '创建 Agent'}
            </button>
          </div>
          <InlineError error={saveAgent.error || deleteAgent.error} />
          <div className="orch-form-row">
            <div className="orch-field">
              <label htmlFor="ag-name">角色名称</label>
              <input id="ag-name" value={name} onChange={e => setName(e.target.value)} placeholder="如：放疗科会诊专家" />
            </div>
            <div className="orch-field">
              <label htmlFor="ag-tag">专科标识</label>
              <input id="ag-tag" value={roleTag} onChange={e => setRoleTag(e.target.value)} placeholder="oncology / radiation / chair" />
            </div>
          </div>
          <div className="orch-field">
            <label htmlFor="ag-desc">职责摘要</label>
            <input id="ag-desc" value={description} onChange={e => setDescription(e.target.value)} placeholder="一句话说明关注维度" />
          </div>
          <div className="orch-form-row">
            <div className="orch-field">
              <label htmlFor="ag-tool">只读临床工具集</label>
              <select id="ag-tool" value={toolset} onChange={e => setToolset(e.target.value as typeof toolset)}>
                {(toolsets.data ?? [
                  { id: 'none', label: '无工具' },
                  { id: 'timeline_readonly', label: '病程与缺失只读工具' },
                  { id: 'evidence_readonly', label: '完整临床证据只读工具集' },
                ]).map(t => <option key={t.id} value={t.id}>{t.label}</option>)}
              </select>
            </div>
            <div className="orch-field">
              <label htmlFor="ag-contract">输出契约</label>
              <select id="ag-contract" value={outputContract} onChange={e => setOutputContract(e.target.value as typeof outputContract)}>
                <option value="artifact_freeform">结构化产物 / 自由文本（artifact_freeform）</option>
                <option value="mdt_opinion">MDT 证据核验意见（mdt_opinion）</option>
              </select>
            </div>
            <div className="orch-field">
              <label htmlFor="ag-prof">绑定模型连接方案</label>
              <select id="ag-prof" value={profileId} onChange={e => setProfileId(e.target.value)}>
                <option value="">继承共享默认配置</option>
                {(profiles.data ?? []).map(p => (
                  <option key={p.profile_id} value={p.profile_id}>{p.name} ({p.model})</option>
                ))}
              </select>
            </div>
          </div>
          <div className="orch-field">
            <label htmlFor="ag-sys">系统提示词（Persona，仅允许 {'{{model}}'} / {'{{provider}}'} / {'{{cwd}}'}）</label>
            <textarea id="ag-sys" value={systemPrompt} onChange={e => setSystemPrompt(e.target.value)} />
          </div>
        </section>

        {selectedId && (
          <section className="panel orch-form-grid">
            <div className="orch-toolbar">
              <h3 className="orch-toolbar-grow">单 Agent 即时试跑（对标 Echo Chat 试跑区）</h3>
              <select aria-label="试跑绑定病例" value={trialCaseId} onChange={e => setTrialCaseId(e.target.value)}>
                <option value="">无病例（纯文本试跑）</option>
                {(cases.data ?? []).slice(0, 30).map(c => (
                  <option key={c.case_id} value={c.case_id}>{c.case_id} · {c.title}</option>
                ))}
              </select>
              <select aria-label="试跑模式" value={trialMode} onChange={e => setTrialMode(e.target.value as 'mock' | 'llm')}>
                <option value="mock">本地规则仿真 (Mock)</option>
                <option value="llm">真实大模型 (LLM)</option>
              </select>
              <button type="button" className="button primary" disabled={runTrial.isPending} onClick={() => runTrial.mutate()}>
                <Icon name="play" size={14} />{runTrial.isPending ? '试跑中…' : '立即试跑'}
              </button>
            </div>
            <InlineError error={runTrial.error} />
            <div className="orch-field">
              <label htmlFor="ag-trial">测试输入</label>
              <textarea id="ag-trial" value={trialPrompt} onChange={e => setTrialPrompt(e.target.value)} />
            </div>
            {trialOutput && (
              <div className="orch-form-grid">
                <details open>
                  <summary>思维链 (CoT) 与工具探针（{trialOutput.tool_logs.length} 项）</summary>
                  <div className="orch-cot-box">{trialOutput.reasoning_text}</div>
                  {trialOutput.tool_logs.map((tl, idx) => (
                    <p key={idx}><span className="pill soft">{tl.tool}</span> {tl.summary}</p>
                  ))}
                </details>
                <div className="orch-output-box">{trialOutput.output_text}</div>
              </div>
            )}
          </section>
        )}
      </div>
    </div>
  );
}

function WorkflowsTab({
  agents,
  onRunCreated,
}: {
  agents: CustomAgent[];
  onRunCreated: (run: OrchestrationRun) => void;
}) {
  const client = useQueryClient();
  const templates = useQuery({ queryKey: ['orch-workflows'], queryFn: researchApi.orchestration.workflows });
  const cases = useQuery({ queryKey: ['research-cases'], queryFn: researchApi.cases });

  const [currentId, setCurrentId] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [nodes, setNodes] = useState<OrchestrationNode[]>([]);
  const [edges, setEdges] = useState<OrchestrationEdge[]>([]);
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [selectedEdgeIdx, setSelectedEdgeIdx] = useState<number | null>(null);

  const [runCaseId, setRunCaseId] = useState('LUNG-SYN-001');
  const [runInputText, setRunInputText] = useState('请基于当前历史截点证据完成协同评审。');
  const [runMode, setRunMode] = useState<'mock' | 'llm'>('mock');

  const canvasRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ key: string; ox: number; oy: number } | null>(null);
  const [connectingFrom, setConnectingFrom] = useState<string | null>(null);
  const [pointerPos, setPointerPos] = useState<{ x: number; y: number } | null>(null);

  const selectedCaseDetail = useQuery({
    queryKey: ['research-case', runCaseId],
    queryFn: () => researchApi.case(runCaseId),
    enabled: !!runCaseId,
  });
  const [triggerEventId, setTriggerEventId] = useState('');

  useEffect(() => {
    const first = selectedCaseDetail.data?.timeline.at(-1)?.event_id ?? '';
    setTriggerEventId(first);
  }, [runCaseId, selectedCaseDetail.data?.case_id]);

  const loadDetail = async (id: string) => {
    const detail = await researchApi.orchestration.workflow(id);
    setCurrentId(detail.id);
    setName(detail.name);
    setDescription(detail.description);
    setNodes(detail.nodes);
    setEdges(detail.edges);
    setSelectedKey(detail.nodes[0]?.key ?? null);
    setSelectedEdgeIdx(null);
  };

  useEffect(() => {
    if (!currentId && templates.data?.length) {
      void loadDetail(templates.data[0].id);
    }
  }, [templates.data?.length]);

  const seedMutation = useMutation({
    mutationFn: researchApi.orchestration.seedWorkflows,
    onSuccess: list => {
      void client.invalidateQueries({ queryKey: ['orch-workflows'] });
      if (list[0]) void loadDetail(list[0].id);
    },
  });

  const saveMutation = useMutation({
    mutationFn: () => {
      const payload = {
        name,
        description,
        nodes: nodes.map(n => ({
          key: n.key,
          label: n.label,
          agent_id: n.agent_id,
          prompt_template: n.prompt_template,
          requires_approval: n.requires_approval,
          position: n.position,
        })),
        edges: edges.map(e => ({ source: e.source, target: e.target, condition: e.condition || 'always' })),
      };
      return currentId
        ? researchApi.orchestration.updateWorkflow(currentId, payload)
        : researchApi.orchestration.createWorkflow(payload);
    },
    onSuccess: saved => {
      void client.invalidateQueries({ queryKey: ['orch-workflows'] });
      setCurrentId(saved.id);
    },
  });

  const launchMutation = useMutation({
    mutationFn: () => {
      if (!currentId) throw new Error('请先保存工作流模板后再发起运行。');
      return researchApi.orchestration.startRun({
        template_id: currentId,
        input_text: runInputText,
        case_id: runCaseId || null,
        case_version: selectedCaseDetail.data?.version ?? null,
        trigger_event_id: triggerEventId || null,
        mode: runMode,
      });
    },
    onSuccess: run => {
      void client.invalidateQueries({ queryKey: ['orch-runs'] });
      onRunCreated(run);
    },
  });

  const newTemplate = () => {
    setCurrentId(null);
    setName('自定义 MDT 协同模板');
    setDescription('');
    setNodes([]);
    setEdges([]);
    setSelectedKey(null);
    setSelectedEdgeIdx(null);
  };

  const addNode = () => {
    let idx = nodes.length + 1;
    let key = `node_${idx}`;
    while (nodes.some(n => n.key === key)) {
      idx += 1;
      key = `node_${idx}`;
    }
    const defaultAgent = agents[0]?.id ?? '';
    const pos = { x: 60 + (nodes.length % 3) * 260, y: 50 + Math.floor(nodes.length / 3) * 140 };
    setNodes(prev => [...prev, {
      key,
      label: `节点 ${idx}`,
      agent_id: defaultAgent,
      prompt_template: '请基于病例背景分析：\n{{case_summary}}\n\n任务输入：{{input}}',
      requires_approval: false,
      position: pos,
    }]);
    setSelectedKey(key);
  };

  const updateSelectedNode = (patch: Partial<OrchestrationNode>) => {
    if (!selectedKey) return;
    setNodes(prev => prev.map(n => (n.key === selectedKey ? { ...n, ...patch } : n)));
  };

  const deleteSelectedNode = () => {
    if (!selectedKey) return;
    setNodes(prev => prev.filter(n => n.key !== selectedKey));
    setEdges(prev => prev.filter(e => e.source !== selectedKey && e.target !== selectedKey));
    setSelectedKey(null);
  };

  const handleCanvasPointerMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    const box = canvasRef.current?.getBoundingClientRect();
    if (!box) return;
    const x = e.clientX - box.left + (canvasRef.current?.scrollLeft ?? 0);
    const y = e.clientY - box.top + (canvasRef.current?.scrollTop ?? 0);
    if (dragRef.current) {
      const { key, ox, oy } = dragRef.current;
      setNodes(prev => prev.map(n => (n.key === key ? {
        ...n,
        position: { x: Math.max(12, Math.round(x - ox)), y: Math.max(12, Math.round(y - oy)) },
      } : n)));
    } else if (connectingFrom) {
      setPointerPos({ x, y });
    }
  };

  const handleCanvasPointerUp = () => {
    dragRef.current = null;
    setConnectingFrom(null);
    setPointerPos(null);
  };

  const connectTo = (targetKey: string) => {
    if (!connectingFrom || connectingFrom === targetKey) return;
    if (!edges.some(e => e.source === connectingFrom && e.target === targetKey)) {
      setEdges(prev => [...prev, { source: connectingFrom, target: targetKey, condition: 'always' }]);
    }
    setConnectingFrom(null);
    setPointerPos(null);
  };

  const selectedNode = nodes.find(n => n.key === selectedKey) ?? null;
  const agentName = (id: string) => agents.find(a => a.id === id)?.name ?? id;

  return (
    <div className="orch-split">
      <section className="panel orch-form-grid">
        <div className="orch-toolbar">
          <button type="button" className="button primary" onClick={newTemplate}>＋ 新建模板</button>
          <button type="button" className="button secondary" disabled={seedMutation.isPending} onClick={() => seedMutation.mutate()}>
            恢复内置模板
          </button>
        </div>
        <div className="orch-list">
          {(templates.data ?? []).map(t => (
            <button
              key={t.id}
              type="button"
              className={`orch-list-item ${t.id === currentId ? 'is-selected' : ''}`}
              aria-selected={t.id === currentId}
              onClick={() => void loadDetail(t.id)}
            >
              <strong>{t.name}</strong>
              <small>{t.node_count} 个节点</small>
            </button>
          ))}
        </div>
      </section>

      <div className="orch-form-grid">
        <section className="panel orch-form-grid">
          <div className="orch-toolbar">
            <input
              aria-label="模板名称"
              className="orch-toolbar-grow"
              value={name}
              onChange={e => setName(e.target.value)}
              placeholder="工作流模板名称"
            />
            <button type="button" className="button secondary" onClick={addNode}>＋ 添加节点</button>
            {selectedEdgeIdx !== null && (
              <button
                type="button"
                className="button secondary"
                onClick={() => {
                  setEdges(prev => prev.filter((_, idx) => idx !== selectedEdgeIdx));
                  setSelectedEdgeIdx(null);
                }}
              >
                删除连线
              </button>
            )}
            <button type="button" className="button primary" disabled={saveMutation.isPending} onClick={() => saveMutation.mutate()}>
              {saveMutation.isPending ? '保存中…' : '保存 DAG 模板'}
            </button>
          </div>
          <InlineError error={saveMutation.error || launchMutation.error} />

          <div className="orch-dag-workspace">
            <div
              ref={canvasRef}
              className="orch-dag-canvas"
              onPointerMove={handleCanvasPointerMove}
              onPointerUp={handleCanvasPointerUp}
              onClick={() => { setSelectedEdgeIdx(null); }}
            >
              <svg className="orch-dag-svg" aria-hidden="true">
                <defs>
                  <marker id="orch-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="currentColor" />
                  </marker>
                </defs>
                {edges.map((e, idx) => {
                  const src = nodes.find(n => n.key === e.source);
                  const tgt = nodes.find(n => n.key === e.target);
                  if (!src || !tgt) return null;
                  const sx = src.position.x + NODE_WIDTH;
                  const sy = src.position.y + NODE_HEIGHT / 2;
                  const tx = tgt.position.x;
                  const ty = tgt.position.y + NODE_HEIGHT / 2;
                  const d = edgePath(sx, sy, tx, ty);
                  return (
                    <g key={`${e.source}->${e.target}`}>
                      <path
                        d={d}
                        className="orch-dag-edge-hit"
                        onClick={ev => { ev.stopPropagation(); setSelectedEdgeIdx(idx); setSelectedKey(null); }}
                      />
                      <path
                        d={d}
                        className={`orch-dag-edge ${selectedEdgeIdx === idx ? 'is-selected' : ''}`}
                        markerEnd="url(#orch-arrow)"
                      />
                    </g>
                  );
                })}
                {connectingFrom && pointerPos && (() => {
                  const src = nodes.find(n => n.key === connectingFrom);
                  if (!src) return null;
                  return (
                    <path
                      d={edgePath(src.position.x + NODE_WIDTH, src.position.y + NODE_HEIGHT / 2, pointerPos.x, pointerPos.y)}
                      className="orch-dag-edge-preview"
                    />
                  );
                })()}
              </svg>

              {nodes.map(node => (
                <div
                  key={node.key}
                  className={`orch-dag-node ${selectedKey === node.key ? 'is-selected' : ''}`}
                  style={{ '--node-x': `${node.position.x}px`, '--node-y': `${node.position.y}px` } as CSSProperties}
                  onPointerDown={e => {
                    const box = canvasRef.current?.getBoundingClientRect();
                    if (!box) return;
                    const x = e.clientX - box.left + (canvasRef.current?.scrollLeft ?? 0);
                    const y = e.clientY - box.top + (canvasRef.current?.scrollTop ?? 0);
                    dragRef.current = { key: node.key, ox: x - node.position.x, oy: y - node.position.y };
                    setSelectedKey(node.key);
                    setSelectedEdgeIdx(null);
                  }}
                >
                  <button
                    type="button"
                    aria-label={`连入 ${node.label}`}
                    className="orch-port orch-port-in"
                    onPointerDown={e => e.stopPropagation()}
                    onPointerUp={e => { e.stopPropagation(); connectTo(node.key); }}
                  />
                  <div className="orch-dag-node-title">{node.label}</div>
                  <div className="orch-dag-node-sub">{agentName(node.agent_id)}</div>
                  <small className="muted">
                    <code>{node.key}</code>
                    {node.requires_approval ? ' · 需人工审批' : ''}
                  </small>
                  <button
                    type="button"
                    aria-label={`从 ${node.label} 连出`}
                    className="orch-port orch-port-out"
                    onPointerDown={e => {
                      e.stopPropagation();
                      setConnectingFrom(node.key);
                      setPointerPos({ x: node.position.x + NODE_WIDTH, y: node.position.y + NODE_HEIGHT / 2 });
                    }}
                  />
                </div>
              ))}
            </div>

            <aside className="orch-inspector">
              {selectedNode ? (
                <>
                  <div className="orch-toolbar">
                    <strong className="orch-toolbar-grow">节点检查器 · {selectedNode.key}</strong>
                    <button type="button" className="button secondary" onClick={deleteSelectedNode}>删节点</button>
                  </div>
                  <div className="orch-field">
                    <label htmlFor="nd-label">节点标题</label>
                    <input
                      id="nd-label"
                      value={selectedNode.label}
                      onChange={e => updateSelectedNode({ label: e.target.value })}
                    />
                  </div>
                  <div className="orch-field">
                    <label htmlFor="nd-agent">绑定 Agent</label>
                    <select
                      id="nd-agent"
                      value={selectedNode.agent_id}
                      onChange={e => updateSelectedNode({ agent_id: e.target.value })}
                    >
                      {agents.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                    </select>
                  </div>
                  <div className="orch-field">
                    <label htmlFor="nd-prompt">节点提示词模板</label>
                    <div className="orch-var-chips">
                      {['{{input}}', '{{case_summary}}', '{{frozen_timeline}}', '{{evidence_registry}}', '{{missing_fields}}'].map(tok => (
                        <button
                          key={tok}
                          type="button"
                          className="orch-var-chip"
                          onClick={() => updateSelectedNode({ prompt_template: `${selectedNode.prompt_template}\n${tok}` })}
                        >
                          {tok}
                        </button>
                      ))}
                    </div>
                    <textarea
                      id="nd-prompt"
                      value={selectedNode.prompt_template}
                      onChange={e => updateSelectedNode({ prompt_template: e.target.value })}
                    />
                  </div>
                  <label>
                    <input
                      type="checkbox"
                      checked={selectedNode.requires_approval}
                      onChange={e => updateSelectedNode({ requires_approval: e.target.checked })}
                    />{' '}
                    执行前需人工审批放行（Approval Gate）
                  </label>
                </>
              ) : (
                <p className="muted">点击画布节点编辑其 Agent、提示词与人工审批门；从节点右圆点拖至另一节点左圆点建立有向边。</p>
              )}
            </aside>
          </div>
        </section>

        <section className="panel orch-form-grid">
          <h3>绑定病例截点并发起 DAG 协同运行</h3>
          <div className="orch-form-row">
            <div className="orch-field">
              <label htmlFor="wf-case">病例（自动应用历史截点防泄漏冻结）</label>
              <select id="wf-case" value={runCaseId} onChange={e => setRunCaseId(e.target.value)}>
                <option value="">不绑定病例</option>
                {(cases.data ?? []).slice(0, 40).map(c => (
                  <option key={c.case_id} value={c.case_id}>{c.case_id} · {c.title}</option>
                ))}
              </select>
            </div>
            <div className="orch-field">
              <label htmlFor="wf-trig">历史事件截点</label>
              <select id="wf-trig" value={triggerEventId} onChange={e => setTriggerEventId(e.target.value)} disabled={!runCaseId}>
                {(selectedCaseDetail.data?.timeline ?? []).map(ev => (
                  <option key={ev.event_id} value={ev.event_id}>{ev.occurred_at} · {ev.event_id} ({ev.title})</option>
                ))}
              </select>
            </div>
            <div className="orch-field">
              <label htmlFor="wf-mode">执行模式</label>
              <select id="wf-mode" value={runMode} onChange={e => setRunMode(e.target.value as 'mock' | 'llm')}>
                <option value="mock">本地规则仿真 (Mock)</option>
                <option value="llm">真实大模型 (LLM)</option>
              </select>
            </div>
          </div>
          <div className="orch-toolbar">
            <input
              aria-label="运行输入"
              className="orch-toolbar-grow"
              value={runInputText}
              onChange={e => setRunInputText(e.target.value)}
              placeholder="附加审阅任务输入 {{input}}"
            />
            <button type="button" className="button primary" disabled={launchMutation.isPending || !currentId} onClick={() => launchMutation.mutate()}>
              <Icon name="play" size={14} />{launchMutation.isPending ? '正在启动…' : '运行此 DAG 工作流'}
            </button>
          </div>
        </section>
      </div>
    </div>
  );
}

function RunsTab({
  initialRunId,
  onPreviewArtifact,
}: {
  initialRunId?: string;
  onPreviewArtifact: (art: OrchestrationArtifact) => void;
}) {
  const client = useQueryClient();
  const runs = useQuery({
    queryKey: ['orch-runs'],
    queryFn: researchApi.orchestration.runs,
    refetchInterval: query => {
      const list = query.state.data ?? [];
      return list.some(r => r.status === 'running' || r.status === 'awaiting_approval') ? 1200 : false;
    },
  });
  const [selectedRunId, setSelectedRunId] = useState<string | undefined>(initialRunId);
  const [selectedNodeKey, setSelectedNodeKey] = useState<string | undefined>();

  useEffect(() => {
    if (initialRunId) setSelectedRunId(initialRunId);
  }, [initialRunId]);

  const activeRun = useMemo(() => {
    const list = runs.data ?? [];
    return list.find(r => r.id === selectedRunId) ?? list[0];
  }, [runs.data, selectedRunId]);

  useEffect(() => {
    if (activeRun && !activeRun.nodes.some(n => n.node_key === selectedNodeKey)) {
      setSelectedNodeKey(activeRun.nodes[0]?.node_key);
    }
  }, [activeRun?.id]);

  const approve = useMutation({
    mutationFn: ({ runId, key }: { runId: string; key: string }) => researchApi.orchestration.approveNode(runId, key),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['orch-runs'] }),
  });
  const cancel = useMutation({
    mutationFn: (runId: string) => researchApi.orchestration.cancelRun(runId),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['orch-runs'] }),
  });
  const resume = useMutation({
    mutationFn: (runId: string) => researchApi.orchestration.resumeRun(runId),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['orch-runs'] }),
  });
  const saveArtifact = useMutation({
    mutationFn: (node: OrchestrationRunNode) => researchApi.orchestration.createArtifact({
      run_id: node.run_id,
      node_key: node.node_key,
      name: `${node.label}（${shortId(node.run_id)}）`,
      kind: 'markdown',
      content: node.output_text || '',
    }),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['orch-runs'] });
      void client.invalidateQueries({ queryKey: ['orch-artifacts'] });
    },
  });

  if (runs.isPending) return <Loading />;
  if (runs.isError) return <ErrorState error={runs.error} retry={() => void runs.refetch()} />;

  const selectedNode = activeRun?.nodes.find(n => n.node_key === selectedNodeKey) ?? activeRun?.nodes[0];

  return (
    <div className="orch-three-pane">
      <section className="panel orch-form-grid">
        <strong>编排运行历史（{runs.data.length}）</strong>
        <div className="orch-list">
          {runs.data.length === 0 && <p className="muted">暂无编排运行，请在「DAG 编排设计」中发起。</p>}
          {runs.data.map(r => (
            <button
              key={r.id}
              type="button"
              className={`orch-list-item ${r.id === activeRun?.id ? 'is-selected' : ''}`}
              aria-selected={r.id === activeRun?.id}
              onClick={() => setSelectedRunId(r.id)}
            >
              <strong>{r.template_name || shortId(r.id)}</strong>
              <small>{nodeStatusLabel[r.status] ?? r.status} · {r.case_id ?? '纯文本'} · {dateTime(r.created_at)}</small>
            </button>
          ))}
        </div>
      </section>

      {activeRun ? (
        <>
          <section className="panel orch-form-grid">
            <div className="orch-toolbar">
              <div className="orch-toolbar-grow">
                <strong>{activeRun.template_name}</strong>
                <div className="muted">
                  状态：{nodeStatusLabel[activeRun.status] ?? activeRun.status}
                  {activeRun.case_id ? ` · ${activeRun.case_id} @ ${activeRun.trigger_event_id}` : ''}
                </div>
              </div>
              {activeRun.status === 'failed' && (
                <button type="button" className="button primary" onClick={() => resume.mutate(activeRun.id)}>
                  <Icon name="refresh" size={14} />断点恢复
                </button>
              )}
              {(activeRun.status === 'running' || activeRun.status === 'awaiting_approval') && (
                <button type="button" className="button secondary" onClick={() => cancel.mutate(activeRun.id)}>
                  <Icon name="stop" size={14} />取消运行
                </button>
              )}
            </div>
            <InlineError error={approve.error || cancel.error || resume.error} />

            <div className="orch-dag-canvas">
              <svg className="orch-dag-svg" aria-hidden="true">
                {activeRun.template_snapshot.edges.map(e => {
                  const src = activeRun.template_snapshot.nodes.find(n => n.key === e.source);
                  const tgt = activeRun.template_snapshot.nodes.find(n => n.key === e.target);
                  if (!src || !tgt) return null;
                  return (
                    <path
                      key={`${e.source}->${e.target}`}
                      d={edgePath(src.position.x + NODE_WIDTH, src.position.y + NODE_HEIGHT / 2, tgt.position.x, tgt.position.y + NODE_HEIGHT / 2)}
                      className="orch-dag-edge"
                    />
                  );
                })}
              </svg>
              {activeRun.template_snapshot.nodes.map(nd => {
                const nr = activeRun.nodes.find(x => x.node_key === nd.key);
                const status = nr?.status ?? 'pending';
                return (
                  <div
                    key={nd.key}
                    className={`orch-dag-node status-${status} ${selectedNode?.node_key === nd.key ? 'is-selected' : ''}`}
                    style={{ '--node-x': `${nd.position.x}px`, '--node-y': `${nd.position.y}px` } as CSSProperties}
                    onClick={() => setSelectedNodeKey(nd.key)}
                  >
                    <div className="orch-dag-node-title">{nd.label}</div>
                    <div className="orch-dag-node-sub">{nr?.agent_name} · {nodeStatusLabel[status] ?? status}</div>
                    {status === 'awaiting_approval' && (
                      <button
                        type="button"
                        className="button primary"
                        disabled={approve.isPending}
                        onClick={e => { e.stopPropagation(); approve.mutate({ runId: activeRun.id, key: nd.key }); }}
                      >
                        <Icon name="check" size={13} />批准放行执行
                      </button>
                    )}
                  </div>
                );
              })}
            </div>

            {activeRun.artifacts.length > 0 && (
              <div className="orch-form-grid">
                <strong>自动注册产物（{activeRun.artifacts.length}）</strong>
                <div className="orch-var-chips">
                  {activeRun.artifacts.map(art => (
                    <button key={art.id} type="button" className="button secondary" onClick={() => onPreviewArtifact(art)}>
                      <Icon name="file" size={14} />{art.name} ({art.kind})
                    </button>
                  ))}
                </div>
              </div>
            )}
          </section>

          <section className="panel orch-form-grid">
            {selectedNode ? (
              <>
                <div className="orch-toolbar">
                  <div className="orch-toolbar-grow">
                    <h3>{selectedNode.label}</h3>
                    <small className="muted">{selectedNode.agent_name} · {nodeStatusLabel[selectedNode.status] ?? selectedNode.status}</small>
                  </div>
                  {selectedNode.output_text && (
                    <button
                      type="button"
                      className="button secondary"
                      disabled={saveArtifact.isPending}
                      onClick={() => saveArtifact.mutate(selectedNode)}
                    >
                      ＋ 保存为产物
                    </button>
                  )}
                </div>
                {selectedNode.error && <p className="inline-error">{selectedNode.error}</p>}
                {selectedNode.reasoning_text && (
                  <details open>
                    <summary>节点思维链 (CoT)</summary>
                    <div className="orch-cot-box">{selectedNode.reasoning_text}</div>
                  </details>
                )}
                {selectedNode.tool_logs.length > 0 && (
                  <details>
                    <summary>只读临床工具轨迹（{selectedNode.tool_logs.length} 项）</summary>
                    {selectedNode.tool_logs.map((tl, idx) => (
                      <p key={idx}><span className="pill soft">{tl.tool}</span> {tl.summary}</p>
                    ))}
                  </details>
                )}
                {selectedNode.output_text ? (
                  <div className="orch-output-box">{selectedNode.output_text}</div>
                ) : (
                  <p className="muted">等待该节点执行完成后显示输出。</p>
                )}
              </>
            ) : (
              <p className="muted">选择左侧 DAG 节点查看 CoT 与输出。</p>
            )}
          </section>
        </>
      ) : (
        <section className="panel"><p className="muted">暂无可展示的运行。</p></section>
      )}
    </div>
  );
}

function ArtifactsTab({ onPreview }: { onPreview: (art: OrchestrationArtifact) => void }) {
  const client = useQueryClient();
  const artifacts = useQuery({ queryKey: ['orch-artifacts'], queryFn: () => researchApi.orchestration.artifacts() });
  const remove = useMutation({
    mutationFn: (id: string) => researchApi.orchestration.deleteArtifact(id),
    onSuccess: () => void client.invalidateQueries({ queryKey: ['orch-artifacts'] }),
  });

  if (artifacts.isPending) return <Loading />;
  if (artifacts.isError) return <ErrorState error={artifacts.error} retry={() => void artifacts.refetch()} />;

  return (
    <section className="panel orch-form-grid">
      <div className="orch-toolbar">
        <h2 className="orch-toolbar-grow">编排产物库（{artifacts.data.length}）</h2>
      </div>
      {artifacts.data.length === 0 ? (
        <p className="muted">工作流节点以 JSON 输出 {"{\"type\",\"title\",\"content\"}"} 时将自动注册产物，也可在运行中心手动保存。</p>
      ) : (
        <div className="orch-artifact-grid">
          {artifacts.data.map(art => (
            <article key={art.id} className="orch-inspector">
              <div className="orch-toolbar">
                <strong className="orch-toolbar-grow">{art.name}</strong>
                <span className="pill soft">{art.kind}</span>
              </div>
              <small className="muted">{dateTime(art.created_at)}</small>
              <div className="orch-var-chips">
                <button type="button" className="button primary" onClick={() => onPreview(art)}>
                  <Icon name="eye" size={14} />预览
                </button>
                <button type="button" className="button secondary" onClick={() => remove.mutate(art.id)}>删除</button>
              </div>
            </article>
          ))}
        </div>
      )}
    </section>
  );
}

export function OrchestrationStudioPage() {
  const [params, setParams] = useSearchParams();
  const activeTab: StudioTab = (studioTabs.find(t => t.key === params.get('tab'))?.key) ?? 'workflows';
  const [latestRunId, setLatestRunId] = useState<string>();
  const [previewArtifact, setPreviewArtifact] = useState<OrchestrationArtifact>();

  const agents = useQuery({ queryKey: ['orch-agents'], queryFn: researchApi.orchestration.agents });

  const setTab = (tab: StudioTab) => {
    setParams(next => {
      next.set('tab', tab);
      return next;
    }, { replace: true });
  };

  return (
    <div className="page-enter research-page orch-page">
      <header className="page-heading">
        <div>
          <h1>自定义 Agent 与 DAG 编排工作站</h1>
          <p>对标 Echo-WorkStation：自定义角色 Persona 与只读工具集、可视化 DAG 连线与人工审批门、CoT 实时追踪及结构化产物预览</p>
        </div>
        <div className="button-group">
          <Link className="button secondary" to="/research/agents"><Icon name="network" size={15} />返回固定四科协同</Link>
          <Link className="button secondary" to="/settings/models"><Icon name="settings" size={15} />模型方案设置</Link>
        </div>
      </header>

      <WorkspaceViews
        label="编排工作站视图切换"
        tabs={studioTabs.map(t => ({ key: t.key, label: t.label }))}
        value={activeTab}
        onChange={setTab}
      />

      {agents.isPending ? <Loading /> : agents.isError ? <ErrorState error={agents.error} retry={() => void agents.refetch()} /> : (
        <TabPanelTransition tabs={studioTabs} activeKey={activeTab}>
          {activeTab === 'agents' && <AgentsTab agents={agents.data} />}
          {activeTab === 'workflows' && (
            <WorkflowsTab
              agents={agents.data}
              onRunCreated={run => {
                setLatestRunId(run.id);
                setTab('runs');
              }}
            />
          )}
          {activeTab === 'runs' && <RunsTab initialRunId={latestRunId} onPreviewArtifact={setPreviewArtifact} />}
          {activeTab === 'artifacts' && <ArtifactsTab onPreview={setPreviewArtifact} />}
        </TabPanelTransition>
      )}

      {previewArtifact && (
        <Modal title={`${previewArtifact.name} (${previewArtifact.kind})`} onClose={() => setPreviewArtifact(undefined)}>
          <ArtifactPreview artifact={previewArtifact} />
        </Modal>
      )}
    </div>
  );
}
