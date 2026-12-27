import { useState } from 'react';
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { DecisionBadge, ErrorState, Icon, Loading, Status, dateTime, shortId } from '../ui';
import { researchApi } from './api';
import { inputThroughTrigger } from './run-input';
import { AuditPanel, EvidenceDialog, InlineError, MetricsPanel, OpinionView, RoutingPanel, SafetyPanel, WorkflowPanel, roleNames, stageNames } from './components';
import { CaseSources } from './data-components';
import { CollaborationGraph } from './collaboration-graph';
import { terminal, useResearchRun, useResearchStream } from './realtime';
import { RunProgressStrip, TabPanelTransition, WorkspaceViews, currentView, useWorkspaceParams } from './workspace-controls';
import { WorkspaceEvents } from './workspace-events';
import { AblationExperimentMatrix, MedicalImagingWorkbench } from './workflow-visualizer';
import type { Evidence, Report } from './schemas';
import { conflictDimensionLabel, errorCodeLabel, modeNameZh, routingModeNameZh } from './zh-dict';

const runViews = [
  { key: 'collaboration', label: '会诊流程图' },
  { key: 'input', label: '当时可见资料' },
  { key: 'audit', label: '运行日志与耗时' },
] as const;

const reportViews = [
  { key: 'summary', label: '会诊结论与依据' },
  { key: 'opinions', label: '各科室意见' },
  { key: 'ablation', label: '方案对比' },
  { key: 'input', label: '引用资料明细' },
] as const;

export function ResearchRunPage() {
  const { runId = '' } = useParams();
  return <RunWorkspace id={runId} key={runId} />;
}

function RunWorkspace({ id }: { id: string }) {
  const navigate = useNavigate();
  const location = useLocation();
  const historySearch = typeof location.state?.historySearch === 'string' && location.state.historySearch.startsWith('?') ? location.state.historySearch : '';
  const client = useQueryClient();
  const { params, update } = useWorkspaceParams();
  const view = currentView(runViews, params.get('view'));
  const query = useResearchRun(id);
  const run = query.data;
  const stream = useResearchStream(id);
  const [evidence, setEvidence] = useState<Evidence>();
  const caseQuery = useQuery({
    queryKey: ['research-case', run?.case_id, run?.case_version],
    queryFn: () => researchApi.case(run!.case_id, run!.case_version),
    enabled: !!run,
  });
  const imagingQuery = useQuery({
    queryKey: ['research-imaging', run?.case_id, run?.case_version, run?.trigger_event_id],
    queryFn: () => researchApi.imagingPipeline(run!.case_id, run!.case_version, run!.trigger_event_id),
    enabled: !!run && view === 'input',
  });
  const stop = useMutation({
    mutationFn: () => researchApi.cancel(id),
    onSuccess: value => client.setQueryData(['research-run', id], value),
  });
  const rerun = useMutation({
    mutationFn: () => researchApi.rerun(id),
    onSuccess: value => navigate(`/research/runs/${encodeURIComponent(value.run_id)}`),
  });
  const contrastRun = useMutation({
    mutationFn: () => researchApi.start({
      case_id: run!.case_id,
      case_version: run!.case_version,
      trigger_event_id: run!.trigger_event_id,
      mode: run!.mode,
      mock_scenario: run!.mock_scenario,
      routing_mode: run!.routing_mode === 'event' ? 'fixed' : 'event',
    }),
    onSuccess: value => navigate(`/research/runs/${encodeURIComponent(value.run_id)}`),
  });

  if (query.isPending) return <Loading />;
  if (query.isError) return <ErrorState error={query.error} retry={() => void query.refetch()} />;
  if (!run) return null;
  const frozen = caseQuery.data && inputThroughTrigger(caseQuery.data, run.trigger_event_id);
  const trigger = frozen?.timeline.at(-1);
  const caseParams = new URLSearchParams({ version: String(run.case_version), trigger: run.trigger_event_id });
  const isDone = terminal(run.status);

  return <div className="page-enter research-page workspace-page">
    <Link className="back-link" to={`/research/runs${historySearch}`}><Icon name="back" size={14} />返回审阅记录</Link>
    <header className="workspace-heading">
      <div>
        <div className="workspace-title-line"><h1>会诊记录 #{shortId(id)}</h1><Status status={run.status} /></div>
        <p>
          关联病例 <Link className="text-link" to={`/research/cases/${encodeURIComponent(run.case_id)}?${caseParams}`}>{run.case_id} · v{run.case_version}</Link> · {modeNameZh(run.mode)}（{routingModeNameZh(run.routing_mode)}） · {dateTime(run.created_at)}
        </p>
      </div>
      <div className="button-group">
        <Link className="button secondary" to={`/research/agents?run=${encodeURIComponent(id)}`}>
          <Icon name="network" size={15} />查看会诊看板
        </Link>
        {isDone ? (
          <>
            <button
              type="button"
              className="button secondary"
              disabled={contrastRun.isPending}
              onClick={() => contrastRun.mutate()}
              title="切换科室分配方式再跑一次做对照"
            >
              <Icon name="route" size={15} />
              {contrastRun.isPending ? '创建中…' : `改用${run.routing_mode === 'event' ? '全部四科室' : '按事件自动选科'}再跑一次`}
            </button>
            <button
              type="button"
              className="button secondary"
              disabled={rerun.isPending}
              onClick={() => rerun.mutate()}
              title="按相同设置重跑一次"
            >
              <Icon name="refresh" size={15} />
              {rerun.isPending ? '创建中…' : '重新分析'}
            </button>
          </>
        ) : (
          <button
            type="button"
            className="button secondary"
            disabled={stop.isPending || run.cancel_requested || run.report_ready}
            onClick={() => stop.mutate()}
          >
            <Icon name="stop" size={15} />
            {run.cancel_requested ? '正在安全停止…' : '停止分析'}
          </button>
        )}
        {run.report_ready && (
          <Link className="button primary" state={{ historySearch, runSearch: location.search }} to={`/research/runs/${encodeURIComponent(id)}/report`}>
            <Icon name="file" size={15} />查看会诊报告
          </Link>
        )}
      </div>
    </header>
    <InlineError error={stop.error || rerun.error || contrastRun.error} />
    {run.error && <p className="notice danger"><Icon name="alert" size={16} /><span>分析异常终止 · {errorCodeLabel(run.error)}</span></p>}
    {run.status === 'cancelled' && <p className="notice neutral" role="status"><Icon name="stop" size={16} /><span>分析已停止，已保存过程记录。</span></p>}
    <dl className="workspace-factbar">
      <div><dt>当前阶段</dt><dd>{stageNames[run.stage] ?? run.stage}</dd></div>
      <div><dt>选定时间点</dt><dd>{trigger ? `${trigger.title}（${run.trigger_event_id}）` : run.trigger_event_id}</dd></div>
      <div><dt>参与科室</dt><dd>{run.routing ? run.routing.selected_agents.map(role => roleNames[role]).join('、') : '待分配'}</dd></div>
      <div><dt>过程日志</dt><dd>{run.last_seq} 条</dd></div>
    </dl>
    <RunProgressStrip run={run} />
    <WorkspaceViews
      label="运行视图"
      tabs={[
        { key: 'collaboration', label: '会诊流程图' },
        { key: 'input', label: '当时可见资料', badge: frozen?.timeline.length },
        { key: 'audit', label: '运行日志与耗时', badge: run.last_seq },
      ]}
      value={view}
      onChange={v => update({ view: v === 'collaboration' ? '' : v })}
    />
    <TabPanelTransition tabs={runViews} activeKey={view} className="workspace-column">
      {view === 'collaboration' && <CollaborationGraph run={run} onEvidence={setEvidence} />}
      {view === 'input' && (caseQuery.isPending ? <Loading /> : frozen ? <>
        {imagingQuery.data && imagingQuery.data.study_count > 0 && <MedicalImagingWorkbench imaging={imagingQuery.data} />}
        <WorkspaceEvents events={frozen.timeline} trigger={run.trigger_event_id} />
        <CaseSources item={frozen} />
        {run.routing && <RoutingPanel routing={run.routing} />}
      </> : <ErrorState error={caseQuery.error ?? new Error('此病例版本中找不到运行记录的触发事件。')} retry={() => void caseQuery.refetch()} />)}
      {view === 'audit' && <><AuditPanel events={stream.events} runId={id} connection={stream.connection} reconnect={stream.reconnect} /><WorkflowPanel run={run} /><MetricsPanel metrics={run.metrics} mode={run.mode} /></>}
    </TabPanelTransition>
    {evidence && <EvidenceDialog evidence={evidence} researchCase={frozen} onClose={() => setEvidence(undefined)} />}
  </div>;
}

function ReportOpinions({ report, onEvidence }: { report: Report; onEvidence: (value: Evidence) => void }) {
  return <section className="panel"><div className="workspace-section-heading"><h2>各专科审阅意见与协商演进</h2><span className="workspace-meta">共 {report.final_opinions.length} / {report.routing.selected_agents.length} 份有效最终意见</span></div>
    {report.routing.selected_agents.map(role => {
      const initial = report.initial_opinions.find(opinion => opinion.agent_id === role);
      const final = report.final_opinions.find(opinion => opinion.agent_id === role);
      const discussion = report.discussion_records.find(record => record.agent_id === role);
      return <article className="workspace-report-opinion" key={role}>
        <div className="opinion-header-row">
          <h3>{roleNames[role]}</h3>
          {discussion && (
            <span className="pill soft">
              {!discussion.after ? '协商阶段未获有效更新' : discussion.changed ? '经定向协商已修订意见' : '经定向协商维持原判'}
            </span>
          )}
        </div>
        {final ? <OpinionView opinion={final} onEvidence={onEvidence} /> : <p className="subtle-note">该专科本次未产出有效最终意见</p>}
        {initial && (discussion || !final) && <details><summary>展开定向协商前的初审意见快照</summary><OpinionView opinion={initial} onEvidence={onEvidence} /></details>}
      </article>;
    })}
  </section>;
}

export function ResearchReportPage() {
  const { runId = '' } = useParams();
  const { state } = useLocation();
  const runSearch = typeof state?.runSearch === 'string' && state.runSearch.startsWith('?') ? state.runSearch : '';
  const { params, update } = useWorkspaceParams();
  const view = currentView(reportViews, params.get('view'));
  const [evidence, setEvidence] = useState<Evidence>();
  const [jsonOpen, setJsonOpen] = useState(false);
  const query = useQuery({ queryKey: ['research-report', runId], queryFn: () => researchApi.report(runId) });
  const report = query.data;
  const temporalAuditQuery = useQuery({
    queryKey: ['research-temporal-audit', runId],
    queryFn: () => researchApi.temporalAudit(runId),
    enabled: !!report && view === 'summary',
  });
  const consensusQuery = useQuery({
    queryKey: ['research-consensus-metrics', runId],
    queryFn: () => researchApi.consensusMetrics(runId),
    enabled: !!report && view === 'summary',
  });
  const ablationQuery = useQuery({
    queryKey: ['research-ablation', report?.case_id, report?.case_version, report?.trigger_event_id],
    queryFn: () => researchApi.ablationMatrix(report!.case_id, report!.case_version, report!.trigger_event_id),
    enabled: !!report && view === 'ablation',
  });

  if (query.isPending) return <Loading />;
  if (query.isError) return <ErrorState error={query.error} retry={() => void query.refetch()} />;
  if (!report) return null;
  const runPath = `/research/runs/${encodeURIComponent(runId)}`;
  return <div className="page-enter research-page workspace-page">
    <Link to={runPath + runSearch} state={state} className="back-link"><Icon name="back" size={14} />返回会诊记录 #{shortId(runId)}</Link>
    <header className="workspace-heading">
      <div>
        <div className="workspace-title-line"><h1>多科审阅报告</h1><DecisionBadge decision={report.final_decision} /></div>
        <p>病例 <code>{report.case_id}</code> · v{report.case_version} · 截至时间点 <code>{report.trigger_event_id}</code> · {modeNameZh(report.mode)}</p>
      </div>
      <div className="button-group">
        <a className="button secondary" href={`/api/v2/runs/${encodeURIComponent(runId)}/audit/download`}>
          <Icon name="download" size={15} />导出过程日志 (JSONL)
        </a>
        <a className="button primary" href={`/api/v2/runs/${encodeURIComponent(runId)}/report/download`}>
          <Icon name="download" size={15} />下载完整报告 (JSON)
        </a>
      </div>
    </header>
    <dl className="workspace-factbar">
      <div><dt>运行状态</dt><dd><Status status={report.status} /></dd></div>
      <div><dt>有效意见 / 参与科室</dt><dd>{report.final_opinions.length} / {report.routing.selected_agents.length} 科</dd></div>
      <div><dt>复议讨论</dt><dd>{report.discussion_rounds} 轮（最多 1 轮）</dd></div>
      <div><dt>未解决分歧</dt><dd>{report.unresolved_conflicts.length} 项</dd></div>
    </dl>
    <WorkspaceViews
      label="报告视图"
      value={view}
      tabs={[
        { key: 'summary', label: '会诊结论与依据' },
        { key: 'opinions', label: '各科室意见', badge: report.final_opinions.length },
        { key: 'ablation', label: '方案对比', badge: '8 种' },
        { key: 'input', label: '引用资料明细', badge: report.evidence_registry.length },
      ]}
      onChange={v => update({ view: v === 'summary' ? '' : v })}
    />
    <TabPanelTransition tabs={reportViews} activeKey={view} className="workspace-column">
      {view === 'summary' && <>
        {report.unresolved_conflicts.length > 0 && (
          <section className="panel">
            <div className="workspace-section-heading">
              <h2>未解决的科室分歧或资料矛盾</h2>
              <span className="pill status-failed">已触发安全提醒</span>
            </div>
            {report.unresolved_conflicts.map(conflict => (
              <div className="research-conflict" key={conflict.conflict_id}>
                <strong>{conflict.description}</strong>
                <p>涉及科室：{conflict.agent_ids.map(role => roleNames[role]).join('、')} · 类型：{conflictDimensionLabel(conflict.dimension)}</p>
              </div>
            ))}
          </section>
        )}
        <SafetyPanel safety={report.safety} evidence={report.evidence_registry} onEvidence={setEvidence} />
        {consensusQuery.data && (
          <section className="panel">
            <div className="workspace-section-heading">
              <h2>各科室意见一致性</h2>
              <span
                className={`pill ${
                  consensusQuery.data.safety_veto_applied
                    ? 'status-failed'
                    : consensusQuery.data.converged === null
                      ? 'soft'
                      : consensusQuery.data.converged
                        ? 'status-completed'
                        : 'status-warning'
                }`}
              >
                {consensusQuery.data.safety_veto_applied
                  ? '存在安全风险，不计一致'
                  : consensusQuery.data.converged === null
                    ? '不适用（不足两份意见）'
                    : consensusQuery.data.converged
                      ? '意见已达成一致'
                      : '科室意见仍有分歧'}
              </span>
            </div>
            <dl className="workspace-factbar">
              <div>
                <dt>讨论前后分歧度变化</dt>
                <dd>{consensusQuery.data.initial_entropy.toFixed(3)} → {consensusQuery.data.final_entropy.toFixed(3)}</dd>
              </div>
              <div>
                <dt>引用证据重合率</dt>
                <dd>
                  {consensusQuery.data.evidence_jaccard_mean === null
                    ? '暂无可比对'
                    : `${(consensusQuery.data.evidence_jaccard_mean * 100).toFixed(1)}%${consensusQuery.data.evidence_pair_count !== undefined ? `（${consensusQuery.data.evidence_pair_count} 对）` : ''}`}
                </dd>
              </div>
              <div>
                <dt>判断一致率</dt>
                <dd>
                  {consensusQuery.data.claim_agreement_rate === null
                    ? '暂无可比项'
                    : `${(consensusQuery.data.claim_agreement_rate * 100).toFixed(1)}%${consensusQuery.data.matched_claim_pairs !== undefined && consensusQuery.data.comparable_claim_pairs !== undefined ? `（${consensusQuery.data.matched_claim_pairs}/${consensusQuery.data.comparable_claim_pairs}）` : ''}`}
                </dd>
              </div>
              <div>
                <dt>综合一致度得分</dt>
                <dd>{consensusQuery.data.consensus_score.toFixed(3)}（修改意见 {consensusQuery.data.opinions_revised_count} 次）</dd>
              </div>
            </dl>
            <p className="muted">
              系统会优先对比同一时期有效的最新事实，避免把不同日期的正常病情变化误当成分歧。
              {consensusQuery.data.historical_trajectory_claim_agreement_rate !== undefined && (
                <>
                  {' '}历史全轨迹一致率：
                  {consensusQuery.data.historical_trajectory_claim_agreement_rate === null
                    ? '不适用'
                    : `${(consensusQuery.data.historical_trajectory_claim_agreement_rate * 100).toFixed(1)}%${consensusQuery.data.historical_trajectory_matched_claim_pairs !== undefined && consensusQuery.data.historical_trajectory_comparable_claim_pairs !== undefined ? `（${consensusQuery.data.historical_trajectory_matched_claim_pairs}/${consensusQuery.data.historical_trajectory_comparable_claim_pairs}）` : ''}`}
                  。
                </>
              )}
            </p>
          </section>
        )}
        {temporalAuditQuery.data && (
          <section className="panel">
            <div className="workspace-section-heading">
              <div>
                <h2>信息范围核查（未使用未来资料）</h2>
                <p className="muted">本次仅使用前 {temporalAuditQuery.data.allowed_event_count} 条记录（共 {temporalAuditQuery.data.original_event_count} 条），已屏蔽后续 {temporalAuditQuery.data.excluded_future_event_count} 条</p>
              </div>
              <span className={`pill ${temporalAuditQuery.data.passed ? 'status-completed' : 'status-failed'}`}>
                {temporalAuditQuery.data.passed ? '核查通过 · 无未来信息泄漏' : `发现 ${temporalAuditQuery.data.leaked_count} 项越界`}
              </span>
            </div>
            <details className="workspace-advanced" open={!temporalAuditQuery.data.passed || undefined}>
              <summary>查看详细核查条目（{temporalAuditQuery.data.checks.length} 项）</summary>
              <div className="workspace-table-scroll">
                <table className="workspace-table">
                  <thead>
                    <tr><th>核查项</th><th>结果</th><th>说明</th></tr>
                  </thead>
                  <tbody>
                    {temporalAuditQuery.data.checks.map(chk => (
                      <tr key={chk.code}>
                        <td><code>{chk.code}</code></td>
                        <td>
                          <span className={`pill ${chk.status === 'passed' ? 'status-completed' : chk.status === 'warning' ? 'status-warning' : 'status-failed'}`}>
                            {chk.status === 'passed' ? '通过' : chk.status === 'warning' ? '提示' : '越界'}
                          </span>
                        </td>
                        <td>{chk.message}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </details>
          </section>
        )}
        <MetricsPanel metrics={report.metrics} mode={report.mode} />
      </>}
      {view === 'opinions' && <><ReportOpinions report={report} onEvidence={setEvidence} /><RoutingPanel routing={report.routing} /></>}
      {view === 'ablation' && (
        ablationQuery.isPending ? <Loading /> : ablationQuery.isError ? <InlineError error={ablationQuery.error} /> : <AblationExperimentMatrix matrix={ablationQuery.data} />
      )}
      {view === 'input' && <>
        <WorkspaceEvents events={report.case_snapshot.timeline} trigger={report.trigger_event_id} />
        <CaseSources item={report.case_snapshot} />
        <section className="panel">
          <div className="workspace-section-heading">
            <h2>底层报告原始载荷</h2>
            <a className="text-link" href={`/api/v2/runs/${encodeURIComponent(runId)}/audit/download`}>下载完整审计 <Icon name="download" size={14} /></a>
          </div>
          <details onToggle={event => setJsonOpen(event.currentTarget.open)}>
            <summary>展开完整报告结构化 JSON</summary>
            {jsonOpen && <pre className="json-view">{JSON.stringify(report, null, 2)}</pre>}
          </details>
        </section>
      </>}
    </TabPanelTransition>
    <p className="workspace-disclaimer">{report.disclaimer}</p>
    {evidence && <EvidenceDialog evidence={evidence} researchCase={report.case_snapshot} onClose={() => setEvidence(undefined)} />}
  </div>;
}
