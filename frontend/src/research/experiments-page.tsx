import { useEffect, useMemo, useState } from 'react';
import { Link } from 'react-router-dom';
import { useMutation, useQuery } from '@tanstack/react-query';
import { DecisionBadge, ErrorState, Icon, Loading } from '../ui';
import { researchApi } from './api';
import { eventNames, InlineError, roleNames } from './components';
import { BlindReviewWorkbench } from './blind-review-workbench';
import { MultiRaterPanel } from './multi-rater-panel';
import { researchKeys } from './query-keys';
import type { LibraryEvaluation, CaseIndexItem, Role } from './schemas';
import { TabPanelTransition, WorkspaceViews, currentView, useWorkspaceParams } from './workspace-controls';
import { sourceNameLabel } from './zh-dict';

const maxBatchCases = 50;

const expTabs = [
  { key: 'batch', label: '8 种方案对比' },
  { key: 'annotate', label: '人工参考答案' },
  { key: 'pipeline', label: '数据支持范围' },
] as const;

function downloadText(filename: string, content: string, mime: string) {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}

type MethodRow = LibraryEvaluation['methods'][number];
type StratAxis = 'overall' | 'by_trigger_event_type' | 'by_expected_decision' | 'by_source';

const stratLabels: Record<StratAxis, string> = {
  overall: '全量汇总',
  by_trigger_event_type: '按触发事件',
  by_expected_decision: '按参考结论',
  by_source: '按病例来源',
};

const decisionLabelsZh: Record<string, string> = {
  READY_FOR_REVIEW: '可进入复核',
  NEED_MORE_INFORMATION: '需补充资料',
  DEFER_DECISION: '暂缓判断',
};

function formatStratumName(axis: StratAxis, stratum: string) {
  if (axis === 'by_trigger_event_type') return eventNames[stratum as keyof typeof eventNames] ?? stratum;
  if (axis === 'by_expected_decision') return decisionLabelsZh[stratum] ?? stratum;
  if (axis === 'by_source') return sourceNameLabel(stratum);
  return stratum;
}

const pct = (v: number | null | undefined) => (v !== null && v !== undefined ? `${(v * 100).toFixed(1)}%` : '—');

function EvaluationMethodTable({
  methods,
  annotatedCount,
  maxAvgCalls,
  showDetailedMetrics = false,
}: {
  methods: MethodRow[];
  annotatedCount: number;
  maxAvgCalls: number;
  showDetailedMetrics?: boolean;
}) {
  return (
    <div className="workspace-table-scroll">
      <table className="workspace-table ablation-table">
        <thead>
          <tr>
            <th>分析方案</th>
            <th>平均调用</th>
            <th>节省调用</th>
            <th>结论分布（推进 / 补查 / 暂缓 / 无输出）</th>
            <th>拦截</th>
            {annotatedCount > 0 && <>
              <th>准确率</th>
              <th>错误放行</th>
              {showDetailedMetrics && <>
                <th>科室召回</th>
                <th>过度暂缓</th>
                <th>宏 F1</th>
                <th>缺项 F1</th>
                <th>矛盾 F1</th>
                <th>证据召回</th>
              </>}
            </>}
          </tr>
        </thead>
        <tbody>
          {methods.map(row => {
            const barScale = Math.max(0.03, row.avg_calls / maxAvgCalls);
            const noOutput = row.decisions.NO_OUTPUT ?? row.no_output_count ?? 0;
            const stackedVars = {
              '--ready-fr': `${row.decisions.READY_FOR_REVIEW ?? 0}fr`,
              '--need-fr': `${row.decisions.NEED_MORE_INFORMATION ?? 0}fr`,
              '--defer-fr': `${(row.decisions.DEFER_DECISION ?? 0) + noOutput}fr`,
            } as React.CSSProperties;
            return (
              <tr key={row.method_id} className={row.method_id === 'B3' ? 'ablation-highlight-row' : ''}>
                <td>
                  <strong>{row.name}</strong>
                  <small>{row.category} · {row.routing_strategy}</small>
                </td>
                <td className="exp-bar-cell">
                  <div className="exp-metric-bar-row">
                    <div className="exp-metric-track">
                      <div
                        className={`exp-metric-fill ${row.method_id === 'B3' ? 'is-primary' : ''}`}
                        style={{ '--bar-scale': barScale } as React.CSSProperties}
                      />
                    </div>
                    <strong className="workspace-number">{row.avg_calls.toFixed(2)}</strong>
                  </div>
                </td>
                <td className="workspace-number">
                  <span className={`pill ${row.call_saving_vs_fixed_pct > 0 ? 'soft' : 'outline'}`}>
                    {row.call_saving_vs_fixed_pct > 0 ? `↓ ${row.call_saving_vs_fixed_pct}%` : `${row.call_saving_vs_fixed_pct}%`}
                  </span>
                </td>
                <td>
                  <div
                    className="exp-stacked-bar"
                    style={stackedVars}
                    title={`推进 ${row.decisions.READY_FOR_REVIEW ?? 0} / 补查 ${row.decisions.NEED_MORE_INFORMATION ?? 0} / 暂缓 ${row.decisions.DEFER_DECISION ?? 0} / 无输出 ${noOutput}`}
                  >
                    <span className="seg-ready" />
                    <span className="seg-need" />
                    <span className="seg-defer" />
                  </div>
                  <small className="workspace-number">
                    {row.decisions.READY_FOR_REVIEW ?? 0} / {row.decisions.NEED_MORE_INFORMATION ?? 0} / {row.decisions.DEFER_DECISION ?? 0} / {noOutput}
                  </small>
                </td>
                <td className="workspace-number">{row.gate_interceptions}</td>
                {annotatedCount > 0 && <>
                  <td className="workspace-number">{pct(row.accuracy)}</td>
                  <td className="workspace-number">{pct(row.false_pass_rate)}
                    <small>{row.false_pass_count}/{row.false_pass_denominator}</small></td>
                  {showDetailedMetrics && <>
                    <td className="workspace-number">{pct(row.specialist_recall)}</td>
                    <td className="workspace-number">{pct(row.over_deferral_rate)}
                      <small>{row.over_deferral_count}/{row.over_deferral_denominator}</small></td>
                    <td className="workspace-number">{pct(row.macro_f1)}</td>
                    <td className="workspace-number">{pct(row.missing_field_f1)}</td>
                    <td className="workspace-number">{pct(row.conflict_fact_f1)}</td>
                    <td className="workspace-number">{pct(row.key_evidence_recall)}</td>
                  </>}
                </>}
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function BatchEvaluationView({
  cases,
  evaluation,
  scope,
  referenceSource,
  selectedIds,
  busy,
  error,
  onScopeChange,
  onReferenceSourceChange,
  onToggleCase,
  onSelectIds,
  onRun,
}: {
  cases: CaseIndexItem[];
  evaluation?: LibraryEvaluation;
  scope: 'all' | 'latest';
  referenceSource: 'merged' | 'single_only';
  selectedIds: string[];
  busy: boolean;
  error: unknown;
  onScopeChange: (v: 'all' | 'latest') => void;
  onReferenceSourceChange: (v: 'merged' | 'single_only') => void;
  onToggleCase: (id: string) => void;
  onSelectIds: (ids: string[]) => void;
  onRun: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const [stratAxis, setStratAxis] = useState<StratAxis>('overall');
  const [caseSearch, setCaseSearch] = useState('');
  const [showDetailedMetrics, setShowDetailedMetrics] = useState(false);
  const exportReferences = useMutation({
    mutationFn: researchApi.annotations,
    onSuccess: records => {
      const payload = Object.fromEntries(records.map(item => [item.scenario_id, item]));
      downloadText('mdt_blind_annotations.json', JSON.stringify(payload, null, 2) + '\n', 'application/json;charset=utf-8');
    },
  });
  const [scenarioFilter, setScenarioFilter] = useState<'all' | 'memory' | 'annotated' | 'unannotated'>('all');

  const filteredPickCases = useMemo(() => {
    const q = caseSearch.trim().toLowerCase();
    const matched = q
      ? cases.filter(c => [c.case_id, c.title, c.disease].some(v => v.toLowerCase().includes(q)))
      : cases;
    return { total: matched.length, rows: matched.slice(0, 60) };
  }, [cases, caseSearch]);

  const activeLatex = stratAxis === 'overall'
    ? evaluation?.latex_table ?? ''
    : evaluation?.stratified_latex_tables?.[stratAxis] || evaluation?.latex_table || '';

  async function copyLatex() {
    if (!activeLatex) return;
    try {
      await navigator.clipboard.writeText(activeLatex);
      setCopied(true);
      setTimeout(() => setCopied(false), 2200);
    } catch {
      downloadText('mdt_ablation_table.tex', activeLatex, 'text/plain;charset=utf-8');
    }
  }

  const b3 = evaluation?.methods.find(m => m.method_id === 'B3');
  const maxAvgCalls = Math.max(1, ...(evaluation?.methods.map(m => m.avg_calls) ?? [4]));
  const stratBuckets = stratAxis !== 'overall' ? evaluation?.stratified_evaluation?.[stratAxis] ?? [] : [];
  const filteredScenarios = useMemo(() => {
    if (!evaluation) return [];
    return evaluation.scenarios.filter(item => {
      if (scenarioFilter === 'memory') return Boolean(item.memory_impacted);
      if (scenarioFilter === 'annotated') return item.annotated;
      if (scenarioFilter === 'unannotated') return !item.annotated;
      return true;
    });
  }, [evaluation, scenarioFilter]);

  return (
    <div className="workspace-column">
      <section className="panel exp-control-panel">
        <div className="workspace-section-heading">
          <div>
            <h2>选择对比病例</h2>
            <p className="muted">
              已选 {selectedIds.length} 份（单次最多 {maxBatchCases} 份 · 当前库共 {cases.length} 份）
            </p>
          </div>
          <div className="button-group">
            <button type="button" className="button secondary" disabled={exportReferences.isPending}
              onClick={() => exportReferences.mutate()}>
              <Icon name="download" size={15} />导出单人参考
            </button>
            <select aria-label="参考答案来源" value={referenceSource} onChange={e => onReferenceSourceChange(e.target.value as 'merged' | 'single_only')}>
              <option value="merged">多人共识优先</option>
              <option value="single_only">仅单人答案</option>
            </select>
            <select aria-label="时间点范围" value={scope} onChange={e => onScopeChange(e.target.value as 'all' | 'latest')}>
              <option value="all">全部时间点</option>
              <option value="latest">仅最新时间点</option>
            </select>
            <button type="button" className="button primary" disabled={busy || selectedIds.length === 0} onClick={onRun}>
              <Icon name="play" size={15} />
              {busy ? '正在对比…' : `开始对比（${selectedIds.length} 份）`}
            </button>
          </div>
        </div>

        <div className="scenario-filter-bar" role="group" aria-label="快速选病例">
          <button
            type="button"
            className="filter-chip"
            onClick={() => onSelectIds(cases.slice(0, maxBatchCases).map(c => c.case_id))}
          >
            选前 {Math.min(maxBatchCases, cases.length)} 例
          </button>
          <button
            type="button"
            className="filter-chip"
            onClick={() => onSelectIds(cases.filter(c => c.event_count <= 30).slice(0, maxBatchCases).map(c => c.case_id))}
          >
            仅选轻量短病例
          </button>
          <button
            type="button"
            className="filter-chip"
            disabled={selectedIds.length === 0}
            onClick={() => onSelectIds([])}
          >
            清空已选
          </button>
        </div>

        <details className="workspace-advanced">
          <summary>按编号搜索或微调勾选病例（展示匹配前 60 份，防止列表过长）</summary>
          <div className="workspace-toolbar">
            <label className="workspace-search">
              <span className="sr-only">搜索对比病例</span>
              <input
                type="search"
                value={caseSearch}
                onChange={e => setCaseSearch(e.target.value)}
                placeholder="输入病例编号、名称或病种筛选…"
              />
            </label>
            <span className="workspace-meta">
              匹配 {filteredPickCases.total} 份，显示前 {filteredPickCases.rows.length} 份
            </span>
          </div>
          <div className="exp-case-chips" role="group" aria-label="选择参与评测的病例">
            {filteredPickCases.rows.map(item => {
              const active = selectedIds.includes(item.case_id);
              return (
                <label key={item.case_id} className={`fact-toggle-chip ${active ? 'is-active' : ''}`}>
                  <input type="checkbox" disabled={!active && selectedIds.length >= maxBatchCases} checked={active} onChange={() => onToggleCase(item.case_id)} />
                  <span>{item.case_id}</span>
                  <small>v{item.version} · {item.event_count}</small>
                </label>
              );
            })}
          </div>
        </details>
        <InlineError error={error || exportReferences.error} />
      </section>

      {evaluation && (
        <>
          <div className="telemetry-grid">
            <div className="telemetry-card stagger-item" style={{ '--stagger-i': 0 } as React.CSSProperties}>
              <span>对比规模</span>
              <strong>{evaluation.family_count} 例患者 <small>/ {evaluation.scenario_count} 时间点</small></strong>
              <p>{evaluation.scenario_count * evaluation.methods.length} 条分析记录</p>
            </div>
            <div className="telemetry-card stagger-item accent" style={{ '--stagger-i': 1 } as React.CSSProperties}>
              <span>自动选科节省调用</span>
              <strong>{b3 ? `${b3.call_saving_vs_fixed_pct}%` : '—'}</strong>
              <p>均值 {b3?.avg_calls ?? 0} vs 全员 {evaluation.methods.find(m => m.method_id === 'A3')?.avg_calls ?? 0} 次</p>
            </div>
            <div className="telemetry-card stagger-item" style={{ '--stagger-i': 2 } as React.CSSProperties}>
              <span>历史记忆带来的改变</span>
              <strong>{evaluation.memory_impact_scenarios ?? '—'} <small>/ {evaluation.scenario_count}</small></strong>
              <p>有连续病历记忆前后结论发生变化的节点</p>
            </div>
            <div className="telemetry-card stagger-item" style={{ '--stagger-i': 3 } as React.CSSProperties}>
              <span>已有参考答案</span>
              <strong>{evaluation.annotated_scenario_count} <small>/ {evaluation.scenario_count}</small></strong>
              <p>{referenceSource === 'merged' ? '多人共识优先' : '仅单人标注'}</p>
            </div>
          </div>

          <section className="panel workflow-card">
            <div className="workspace-section-heading">
              <div>
                <h2>对比结果汇总</h2>
                <div className="scenario-filter-bar" role="group" aria-label="分组维度切换">
                  {(Object.keys(stratLabels) as StratAxis[]).map(axis => (
                    <button
                      key={axis}
                      type="button"
                      className={`filter-chip ${stratAxis === axis ? 'is-active' : ''}`}
                      onClick={() => setStratAxis(axis)}
                    >
                      {stratLabels[axis]}
                    </button>
                  ))}
                  {evaluation.annotated_scenario_count > 0 && (
                    <button
                      type="button"
                      className={`filter-chip ${showDetailedMetrics ? 'is-active' : ''}`}
                      onClick={() => setShowDetailedMetrics(v => !v)}
                    >
                      {showDetailedMetrics ? '收起详细指标 (F1 / 召回)' : '显示详细指标 (F1 / 召回)'}
                    </button>
                  )}
                </div>
              </div>
              <div className="button-group">
                <button type="button" className="button secondary" onClick={() => void copyLatex()}>
                  <Icon name={copied ? 'check' : 'file'} size={15} />
                  {copied ? '已复制 LaTeX' : '复制论文表格'}
                </button>
                <button
                  type="button"
                  className="button primary"
                  onClick={() => downloadText('mdt_ablation_scores.csv', evaluation.scores_csv, 'text/csv;charset=utf-8')}
                >
                  <Icon name="download" size={15} />导出成绩表 (CSV)
                </button>
                {evaluation.error_analysis && evaluation.error_analysis.length > 0 && (
                  <button
                    type="button"
                    className="button secondary"
                    onClick={() => downloadText('mdt_error_analysis.csv', evaluation.error_analysis_csv ?? '', 'text/csv;charset=utf-8')}
                  >
                    <Icon name="download" size={15} />导出错题明细
                  </button>
                )}
              </div>
            </div>

            {stratAxis === 'overall' ? (
              <EvaluationMethodTable
                methods={evaluation.methods}
                annotatedCount={evaluation.annotated_scenario_count}
                maxAvgCalls={maxAvgCalls}
                showDetailedMetrics={showDetailedMetrics}
              />
            ) : stratBuckets.length === 0 ? (
              <p className="workspace-empty">该分组维度暂无记录。</p>
            ) : (
              <div className="workspace-column">
                {stratBuckets.map(bucket => (
                  <div key={bucket.stratum} className="workflow-card">
                    <div className="workspace-section-heading heading-flush">
                      <h3>{formatStratumName(stratAxis, bucket.stratum)}</h3>
                      <span className="pill outline">
                        {bucket.family_count} 例患者 · {bucket.scenario_count} 时间点 · 已标 {bucket.annotated_scenario_count}
                      </span>
                    </div>
                    <EvaluationMethodTable
                      methods={bucket.methods}
                      annotatedCount={bucket.annotated_scenario_count}
                      maxAvgCalls={Math.max(1, ...bucket.methods.map(m => m.avg_calls))}
                      showDetailedMetrics={showDetailedMetrics}
                    />
                  </div>
                ))}
              </div>
            )}

            <details className="workspace-advanced">
              <summary>预览 LaTeX 三线表</summary>
              <pre className="json-view">{activeLatex}</pre>
            </details>
          </section>

          {evaluation.paired_statistics && (
            <section className="panel workflow-card">
              <div className="workspace-section-heading">
                <div>
                  <h2>关键方案对比与统计检验 (95% 置信区间)</h2>
                  <p className="muted">
                    按患者分组重采样 {evaluation.paired_statistics.bootstrap_resamples} 次（随机种子 {evaluation.paired_statistics.bootstrap_seed}）
                  </p>
                </div>
                <span className="pill soft">{evaluation.paired_statistics.family_count} 位患者</span>
              </div>

              <div className="contrast-grid">
                {evaluation.paired_statistics.contrasts.map((item, idx) => (
                  <article key={item.contrast_id} className="contrast-card stagger-item" style={{ '--stagger-i': idx } as React.CSSProperties}>
                    <div className="contrast-head">
                      <strong>{item.label}</strong>
                      <span className="pill outline">{item.eligible_scenarios}/{item.total_scenarios}</span>
                    </div>
                    <div className="contrast-metric-row">
                      <span className="contrast-metric-label">{item.metric_name}</span>
                      <strong className="contrast-point workspace-number">{item.point_estimate === null ? '—' : `${item.point_estimate.toFixed(1)}${item.unit}`}</strong>
                    </div>
                    <small className="muted">{item.metric_numerator}/{item.metric_denominator}{item.contrast_id === 'B3_vs_A3' ? ' 次' : ' 截点'}</small>
                    <div className="contrast-ci-row">
                      <span className="ci-badge workspace-number">
                        {item.ci_low === null || item.ci_high === null
                          ? `${item.eligible_family_count} 族（区间略）`
                          : `95% CI [${item.ci_low.toFixed(1)}${item.unit}, ${item.ci_high.toFixed(1)}${item.unit}]`}
                      </span>
                      {item.mcnemar_exact_p !== null && (
                        <span className={`pill ${item.mcnemar_exact_p < 0.05 ? 'status-completed' : 'outline'} workspace-number`}>
                          McNemar p = {item.mcnemar_exact_p.toFixed(4)}
                        </span>
                      )}
                    </div>
                    {item.mcnemar_status === 'repeated_family' && <small className="muted">同族多截点，跳过 McNemar</small>}
                    {item.annotated_pairs > 0 && <small className="muted">配对 {item.annotated_pairs} · B3胜 {item.b3_only_correct} · 对照胜 {item.comparator_only_correct}</small>}
                  </article>
                ))}
              </div>

              <details className="workspace-advanced">
                <summary>统计口径说明</summary>
                <p className="muted">{evaluation.paired_statistics.sample_size_note}</p>
              </details>
            </section>
          )}

          {evaluation.error_analysis && evaluation.error_analysis.length > 0 && (
            <section className="panel workflow-card">
              <div className="workspace-section-heading">
                <h2>逐例误差归因</h2>
                <span className="pill outline">{evaluation.error_analysis.length} 条</span>
              </div>
              <div className="workspace-table-scroll">
                <table className="workspace-table">
                  <thead>
                    <tr>
                      <th>截点 / 方法</th>
                      <th>误差类型</th>
                      <th>参考 vs 预测</th>
                      <th>遗漏专科</th>
                      <th>归因</th>
                    </tr>
                  </thead>
                  <tbody>
                    {evaluation.error_analysis.slice(0, 40).map((err, i) => (
                      <tr key={`${err.scenario_id}-${err.method_id}-${i}`}>
                        <td>
                          <strong>{err.scenario_id}</strong>
                          <small>{err.method_id}</small>
                        </td>
                        <td>
                          <div className="badge-row">
                            {err.error_types.map(t => (
                              <span key={t} className={`pill ${t === 'false_pass' || t === 'no_output' ? 'status-failed' : 'outline'}`}>{t}</span>
                            ))}
                          </div>
                        </td>
                        <td>
                          <DecisionBadge decision={err.expected_decision} />
                          <span className="muted"> → </span>
                          {err.predicted_decision ? <DecisionBadge decision={err.predicted_decision} /> : <span className="pill outline">无输出</span>}
                        </td>
                        <td>{err.missed_agents.length > 0 ? err.missed_agents.map(r => roleNames[r as Role] ?? r).join('、') : '—'}</td>
                        <td>{err.root_cause_hint}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </section>
          )}

          <section className="panel workflow-card">
            <div className="workspace-section-heading">
              <h2>逐截点配对明细</h2>
              <div className="scenario-filter-bar" role="group" aria-label="筛选评测截点">
                {([
                  ['all', `全部 (${evaluation.scenarios.length})`],
                  ['memory', `记忆影响 (${evaluation.memory_impact_scenarios ?? 0})`],
                  ['annotated', `已盲标 (${evaluation.annotated_scenario_count})`],
                  ['unannotated', `待盲标 (${evaluation.scenarios.length - evaluation.annotated_scenario_count})`],
                ] as const).map(([key, label]) => (
                  <button
                    key={key}
                    type="button"
                    className={`filter-chip ${scenarioFilter === key ? 'is-active' : ''}`}
                    onClick={() => setScenarioFilter(key)}
                  >
                    {label}
                  </button>
                ))}
              </div>
            </div>

            <div className="workspace-table-scroll">
              <table className="workspace-table">
                <thead>
                  <tr>
                    <th>病例 / 触发截点</th>
                    <th>可见事件</th>
                    <th>B3 结论</th>
                    <th>调用对比 (B3 vs A3)</th>
                    <th>特性标记</th>
                    <th>操作</th>
                  </tr>
                </thead>
                <tbody>
                  {filteredScenarios.map(item => (
                    <tr key={item.scenario_id}>
                      <td>
                        <strong>{item.case_id} · v{item.case_version} · {item.trigger_event_id}</strong>
                        <small>{item.occurred_at} · {item.trigger_event_title}</small>
                      </td>
                      <td className="workspace-number">{item.visible_events} 条</td>
                      <td>{item.b3_decision ? <DecisionBadge decision={item.b3_decision} /> : <span className="pill outline">无输出</span>}</td>
                      <td className="workspace-number">
                        <strong>{item.b3_calls}</strong> / {item.fixed_calls} 次
                      </td>
                      <td>
                        <div className="badge-row">
                          {item.memory_impacted && <span className="pill soft">纵向记忆影响</span>}
                          <span className={`pill ${item.annotated ? 'status-completed' : 'outline'}`}>
                            {item.annotated ? '已盲标' : '待盲标'}
                          </span>
                        </div>
                      </td>
                      <td>
                        <div className="table-quick-links">
                          <Link
                            className="text-link"
                            to={`/research/cases/${encodeURIComponent(item.case_id)}?version=${item.case_version}&trigger=${encodeURIComponent(item.trigger_event_id)}&view=workflow`}
                          >
                            查看工作流 <Icon name="arrow" size={13} />
                          </Link>
                          <Link
                            className="text-link"
                            to={`/research/experiments?view=annotate&scenario=${encodeURIComponent(item.scenario_id)}`}
                          >
                            {item.annotated ? '复核盲标' : '去盲标'}
                          </Link>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {filteredScenarios.length === 0 && (
                    <tr><td colSpan={6} className="muted table-empty-cell">当前筛选条件下无匹配截点。</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </div>
  );
}

function DataCapabilitiesView() {
  const query = useQuery({ queryKey: researchKeys.dataCapabilities, queryFn: researchApi.dataCapabilities });
  if (query.isPending) return <Loading />;
  if (query.isError) return <InlineError error={query.error} />;

  return (
    <section className="panel workflow-card">
      <div className="workspace-section-heading">
        <h2>支持的数据类型与防泄漏保护</h2>
        <span className="pill soft">5 类数据类型</span>
      </div>
      <div className="capability-grid">
        {query.data.map((item, idx) => (
          <article key={item.modality_id} className="capability-card stagger-item" style={{ '--stagger-i': idx } as React.CSSProperties}>
            <div className="capability-head">
              <h3>{item.title}</h3>
              <span className="pill soft">{item.status}</span>
            </div>
            <div className="capability-formats">
              {item.formats.map(f => <code key={f}>{f}</code>)}
            </div>
            <dl className="capability-dl">
              <div><dt>整理方式</dt><dd>{item.processing}</dd></div>
              <div><dt>隐私与时间边界保护</dt><dd>{item.temporal_guard}</dd></div>
            </dl>
          </article>
        ))}
      </div>
    </section>
  );
}

export function ExperimentsPage() {
  const { params, update } = useWorkspaceParams();
  const view = currentView(expTabs, params.get('view'));
  const requestedCase = params.get('case') ?? '';
  const requestedScenario = params.get('scenario') ?? '';
  const casesQuery = useQuery({ queryKey: researchKeys.cases, queryFn: researchApi.cases, enabled: view === 'batch' });

  const [scope, setScope] = useState<'all' | 'latest'>('all');
  const [referenceSource, setReferenceSource] = useState<'merged' | 'single_only'>('merged');
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [initialized, setInitialized] = useState(false);
  const [reviewMode, setReviewMode] = useState<'multi' | 'single'>('multi');

  const evaluate = useMutation({
    mutationFn: researchApi.evaluateExperiments,
  });

  useEffect(() => {
    if (casesQuery.data && !initialized) {
      const requested = requestedCase ? casesQuery.data.filter(c => c.case_id === requestedCase) : [];
      if (requested.length > 0) {
        setScope(requested[0].event_count <= 80 ? 'all' : 'latest');
        setSelectedIds([requested[0].case_id]);
        setInitialized(true);
        return;
      }
      const compact = casesQuery.data.filter(c => c.event_count <= 30);
      const defaultCases = (compact.length > 0 ? compact : casesQuery.data).slice(0, maxBatchCases);
      const totalCutoffs = defaultCases.reduce((sum, c) => sum + c.event_count, 0);
      const initialScope: 'all' | 'latest' = totalCutoffs <= 80 ? 'all' : 'latest';
      const ids = defaultCases.map(c => c.case_id);
      setScope(initialScope);
      setSelectedIds(ids);
      setInitialized(true);
    }
  }, [casesQuery.data, initialized, requestedCase]);

  if (view === 'batch' && casesQuery.isPending) return <Loading />;
  if (view === 'batch' && casesQuery.isError) return <ErrorState error={casesQuery.error} retry={() => void casesQuery.refetch()} />;

  function toggleCase(id: string) {
    evaluate.reset();
    setSelectedIds(prev => prev.includes(id) ? prev.filter(x => x !== id) : [...prev, id]);
  }

  const tabsWithBadges = [
    { key: 'batch' as const, label: '8 种方案对比', badge: evaluate.data ? `${evaluate.data.scenario_count} 时间点` : undefined },
    { key: 'annotate' as const, label: '人工参考答案' },
    { key: 'pipeline' as const, label: '数据支持范围' },
  ];

  return (
    <div className="page-enter research-page workspace-page">
      <header className="workspace-heading">
        <div>
          <h1>对比实验</h1>
          <p>批量对比 8 种分析方案表现，或填写人工参考答案</p>
        </div>
      </header>

      <WorkspaceViews
        label="实验与标注视图"
        tabs={tabsWithBadges}
        value={view}
        onChange={v => update({ view: v === 'batch' ? '' : v })}
      />

      <TabPanelTransition tabs={expTabs} activeKey={view}>
        {view === 'batch' && casesQuery.data && (
          <BatchEvaluationView
            cases={casesQuery.data}
            evaluation={evaluate.data}
            scope={scope}
            referenceSource={referenceSource}
            selectedIds={selectedIds}
            busy={evaluate.isPending}
            error={evaluate.error}
            onScopeChange={value => { evaluate.reset(); setScope(value); }}
            onReferenceSourceChange={value => { evaluate.reset(); setReferenceSource(value); }}
            onToggleCase={toggleCase}
            onSelectIds={ids => { evaluate.reset(); setSelectedIds(ids); }}
            onRun={() => evaluate.mutate({
              case_ids: selectedIds, trigger_scope: scope, reference_source: referenceSource,
              case_versions: Object.fromEntries(casesQuery.data.filter(item => selectedIds.includes(item.case_id))
                .map(item => [item.case_id, item.version])),
            })}
          />
        )}
        {view === 'annotate' && (
          <div className="workspace-column">
            <div className="scenario-filter-bar" role="group" aria-label="标注方式切换">
              <button type="button" className={`filter-chip ${reviewMode === 'multi' ? 'is-active' : ''}`}
                onClick={() => setReviewMode('multi')}>多人核对与仲裁</button>
              <button type="button" className={`filter-chip ${reviewMode === 'single' ? 'is-active' : ''}`}
                onClick={() => setReviewMode('single')}>单人快速填写</button>
            </div>
            {reviewMode === 'multi'
              ? <MultiRaterPanel requestedScenario={requestedScenario} onChanged={evaluate.reset} />
              : <BlindReviewWorkbench requestedScenario={requestedScenario} onChanged={evaluate.reset} />}
          </div>
        )}
        {view === 'pipeline' && <DataCapabilitiesView />}
      </TabPanelTransition>
    </div>
  );
}
