import { useId, useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { DecisionBadge, Icon, Status } from '../ui';
import { researchApi } from './api';
import { inputThroughTrigger } from './run-input';
import { EvidenceButtons, InlineError, OpinionView, SafetyPanel, roleNames } from './components';
import type { Evidence, ResearchCase, Role, Run } from './schemas';
import {
  conflictDimensionLabel,
  errorCodeLabel,
  factKeyLabel,
  formatFactValue,
  providerLabelZh,
  ruleIdLabel,
  sourceNameLabel,
} from './zh-dict';
import './agent-console.css';

type Stage = 'input' | 'discussion' | 'gate' | 'report';
type Selection = Role | Stage;
type EvidenceHandler = (evidence: Evidence) => void;
type GraphProps = { run: Run; onEvidence: EvidenceHandler };
const gateState = { passed: '核验通过', needs_information: '资料待补', blocked: '门控阻断' };

function InputInspector({ run }: { run: Run }) {
  const source = useQuery({
    queryKey: ['research-case', run.case_id, run.case_version],
    queryFn: () => researchApi.case(run.case_id, run.case_version),
  });
  return <>
    <div className="inspector-title"><h3>当时可见病例范围</h3>
      <Link className="text-link" to={`/research/cases/${encodeURIComponent(run.case_id)}?version=${run.case_version}&trigger=${encodeURIComponent(run.trigger_event_id)}&view=sources`}>查看资料来源 <Icon name="arrow" size={13} /></Link>
    </div>
    {source.isPending ? <p role="status">正在读取 v{run.case_version} 病例资料…</p> : source.isError ?
      <InlineError error={source.error} /> : <InputFields source={source.data} run={run} />}
  </>;
}

function InputFields({ source, run }: { source: ResearchCase; run: Run }) {
  const input = inputThroughTrigger(source, run.trigger_event_id);
  const trigger = input?.timeline.at(-1);
  return <dl className="inspector-values">
    <div><dt>病例版本</dt><dd><code>{source.case_id}</code> · v{source.version}</dd></div>
    <div><dt>选定时间点</dt><dd>{trigger ? `${trigger.occurred_at} · ${trigger.title}（${trigger.event_id}）` : run.trigger_event_id}</dd></div>
    <div><dt>纳入分析范围</dt><dd>{input ? `仅包含前 ${input.timeline.length} 条记录 · 共 ${input.timeline.reduce((count, event) => count + Object.keys(event.facts).length, 0)} 项临床指标` : '无法定位选定时间点'}</dd></div>
    <div><dt>资料来源</dt><dd>{source.provenance.map(item => <span key={item.source_name}>{sourceNameLabel(item.source_name)}（版本 {item.dataset_version}）</span>)}</dd></div>
  </dl>;
}

function SpecialistInspector({ run, role, onEvidence }: GraphProps & { role: Role }) {
  const agent = run.agents.find(item => item.agent_id === role);
  if (!agent) return null;
  const config = run.model_configuration.find(item => item.agent_id === role);
  const reasons = run.routing?.reasons.filter(item => item.agent_id === role) ?? [];
  return <>
    <div className="inspector-title"><h3>{roleNames[role]}会诊意见</h3>
      <Link className="text-link" to={`/settings/models?agent=${role}`}>修改该科模型 <Icon name="settings" size={13} /></Link>
    </div>
    {agent.error && <p className="inline-error">该科室执行未通过 · {errorCodeLabel(agent.error)}</p>}
    {agent.opinion ? <>
      <OpinionView opinion={agent.opinion} onEvidence={onEvidence} />
      {agent.previous_opinion && <details><summary>展开复议讨论前的初审意见</summary><OpinionView opinion={agent.previous_opinion} onEvidence={onEvidence} /></details>}
      {agent.opinion.claims.length > 0 && <details open>
        <summary>关键判断依据（{agent.opinion.claims.length} 项）</summary>
        <dl className="inspector-values">{agent.opinion.claims.map((claim, index) => {
          const cited = agent.opinion!.evidence_refs.find(item => item.evidence_id === claim.evidence_id);
          return <div key={index}><dt>{factKeyLabel(claim.fact_key)}</dt><dd>{formatFactValue(claim.value)} {cited ?
            <button className="text-link" type="button" onClick={() => onEvidence(cited)}>查看原记录 {claim.evidence_id}</button> :
            <code>{claim.evidence_id}</code>}</dd></div>;
        })}</dl>
      </details>}
    </> : <p>{agent.status === 'skipped' ? '当前事件不涉及该科室，系统已自动跳过以节省时间。' : '暂未输出有效意见。'}</p>}
    {reasons.length > 0 && <details><summary>为什么选派/跳过该科室</summary>
      {reasons.map(item => <p key={item.rule_id}>{item.description} <code>{ruleIdLabel(item.rule_id)}</code></p>)}
    </details>}
    {config && <details><summary>本次使用的模型 · {config.model}</summary>
      <dl className="inspector-values">
        <div><dt>配置来源</dt><dd>{config.configuration_source === 'agent' ? '科室单独指定' : '使用默认模型'} · {providerLabelZh(config.provider, config.model)}</dd></div>
        {config.profile_name && <div><dt>采用方案</dt><dd>{config.profile_name}</dd></div>}
        <div><dt>接口地址</dt><dd><code>{config.base_url}</code></dd></div>
        <div><dt>生成参数</dt><dd>超时 {config.timeout_seconds} 秒 · 温度 {config.temperature} · 上限 {config.max_output_tokens}</dd></div>
      </dl>
    </details>}
    {!config && run.mode === 'llm' && agent.status !== 'skipped' && <p className="muted">本次未记录该科室的模型参数。</p>}
  </>;
}

function ReviewInspector({ run, onEvidence, selected }: GraphProps & { selected: 'discussion' | 'gate' }) {
  const report = useQuery({
    queryKey: ['research-report', run.run_id], queryFn: () => researchApi.report(run.run_id),
    enabled: run.report_ready, staleTime: Infinity,
  });
  const refs = report.data?.evidence_registry ?? run.agents.flatMap(item => item.opinion?.evidence_refs ?? []);
  if (selected === 'gate') return run.safety ?
    <SafetyPanel safety={run.safety} evidence={refs} onEvidence={onEvidence} /> : <><h3>安全与完整性核查</h3><p>等待各科室发言完成后自动检查…</p></>;
  return <>
    <div className="inspector-title">
      <h3>分歧检查与复议讨论</h3>
      {report.data && <span className="pill soft">复议 {report.data.discussion_rounds} 轮 · 保留 {report.data.unresolved_conflicts.length} 项分歧</span>}
    </div>
    {report.isError && <InlineError error={report.error} />}
    {run.conflicts.length ? run.conflicts.map(conflict => (
      <div className="conflict-row" key={conflict.conflict_id}>
        <strong>{conflict.description}</strong>
        <p>涉及科室：{conflict.agent_ids.map(role => roleNames[role]).join('、')} · 类型：<span className="pill outline">{conflictDimensionLabel(conflict.dimension)}</span></p>
        <EvidenceButtons evidence={conflict.evidence_ids.flatMap(id => refs.find(item => item.evidence_id === id) ?? [])} onSelect={onEvidence} />
      </div>
    )) : <p>{run.completed_nodes.includes('conflict_detection') ? '各科室意见一致且与现有记录吻合，无需额外复议。' : '尚无分歧检查结果。'}</p>}
  </>;
}

function Node({ title, detail, selected, target, active, running, children, choose }: {
  title: string; detail: string; selected: Selection; target: Selection; active?: boolean; running?: boolean; children?: ReactNode;
  choose: (target: Selection) => void;
}) {
  return <button type="button" className={`console-flow-node ${running ? 'node-is-running' : ''}`} aria-pressed={selected === target} data-done={!!active}
    onClick={() => choose(target)}>
    <strong>{title}</strong><small>{detail}</small>{children}
  </button>;
}

export function CollaborationGraph({ run, onEvidence }: GraphProps) {
  const [selection, setSelection] = useState<Selection>();
  const selected = selection ?? run.routing?.selected_agents[0] ?? 'input';
  const inspector = useId();
  const conflictDone = run.completed_nodes.includes('conflict_detection');
  const discussionDetail = run.completed_nodes.includes('targeted_discussion') ? '复议已完成'
    : run.running_nodes.includes('targeted_discussion') ? '正在复议讨论'
    : conflictDone ? (run.conflicts.length ? `发现 ${run.conflicts.length} 项分歧` : '意见一致，无需复议') : '等待检查';
  const shared = { selected, choose: setSelection };
  return <section className="panel console-graph" aria-label="会诊流程">
    <div className="model-section-heading">
      <div>
        <h2>会诊流程图</h2>
        <p className="muted">点击下方任意环节，查看该步骤的意见与依据</p>
      </div>
      <span className="pill outline">{run.mode === 'mock' ? '本地模拟' : '大模型分析'}</span>
    </div>
    <div className="console-flow" role="group" aria-label="选择流程节点" aria-controls={inspector}>
      <div className="console-flow-stage">
        <Node {...shared} target="input" title="当时可见病例" detail={`v${run.case_version} · 截至 ${run.trigger_event_id}`}
          active={run.completed_nodes.includes('case_validation')} running={run.running_nodes.includes('case_validation')} />
      </div>
      <div className="console-flow-specialists" role="group" aria-label="各科室意见">
        {run.agents.map(agent => <div className="specialist-branch" data-skipped={agent.status === 'skipped'} key={agent.agent_id}>
          <Node {...shared} target={agent.agent_id} title={roleNames[agent.agent_id]}
            active={agent.status === 'completed'} running={agent.status === 'running'}
            detail={agent.opinion ? `引用 ${agent.opinion.evidence_refs.length} 条记录` : agent.status === 'skipped' ? '本次未参与' : ''}>
            <Status status={agent.status} />
          </Node>
        </div>)}
      </div>
      <div className="console-flow-stage">
        <Node {...shared} target="discussion" title="分歧检查与复议" detail={discussionDetail}
          active={conflictDone} running={run.running_nodes.includes('targeted_discussion') || run.running_nodes.includes('conflict_detection')} />
      </div>
      <div className="console-flow-stage" data-gate={run.safety?.status}>
        <Node {...shared} target="gate" title="安全检查"
          detail={run.safety ? gateState[run.safety.status] : '等待检查'} active={!!run.safety}
          running={run.running_nodes.includes('safety_gate')} />
      </div>
      <div className="console-flow-stage">
        <Node {...shared} target="report" title="生成会诊报告" detail={run.report_ready ? '报告已生成' : '暂未生成'}
          active={run.report_ready} running={run.running_nodes.includes('report')} />
      </div>
    </div>
    <div className="console-inspector inspector-enter" id={inspector} key={selected}>
      {selected === 'input' ? <InputInspector run={run} /> :
        selected === 'discussion' || selected === 'gate' ? <ReviewInspector run={run} onEvidence={onEvidence} selected={selected} /> :
        selected === 'report' ? <>
          <div className="inspector-title"><h3>会诊总结报告</h3>
            {run.report_ready && <Link to={`/research/runs/${run.run_id}/report`} className="button primary"><Icon name="file" size={14} />打开完整会诊报告</Link>}
          </div>
          {run.safety && <DecisionBadge decision={run.safety.decision} />}
          <p>{run.report_ready ? '报告与过程日志已完整保存。' : '本次会诊尚未生成最终报告。'} · 共记录 {run.last_seq} 条过程日志</p>
        </> : <SpecialistInspector run={run} role={selected} onEvidence={onEvidence} />}
    </div>
  </section>;
}
