import { Link, useLocation } from 'react-router-dom';
import { useQueries, useQuery } from '@tanstack/react-query';
import { DecisionBadge, ErrorState, Icon, Loading, Status, dateTime, shortId } from '../ui';
import { researchApi } from './api';
import { InlineError, sexName, stageNames } from './components';
import { researchKeys } from './query-keys';
import { terminal } from './realtime';
import type { CaseIndexItem, ResearchCase, Run } from './schemas';
import { PageLinks, pageSlice, useWorkspaceParams } from './workspace-controls';
import { caseBaselineHint, clinicalCaseTitle, modeNameZh, routingModeNameZh } from './zh-dict';

const kindLabels = { synthetic: '合成场景', public_research: '公开队列', mixed: '混合扩展' };
const modeLabel = (run: Run) => modeNameZh(run.mode);
const casePath = (id: string) => `/research/cases/${encodeURIComponent(id)}`;
const runPath = (id: string) => `/research/runs/${encodeURIComponent(id)}`;

function RegistryPage({ items, runs }: { items: CaseIndexItem[]; runs: Run[] }) {
  const details = useQueries({ queries: items.map(item => ({
    queryKey: researchKeys.caseDetail(item.case_id, item.version),
    queryFn: () => researchApi.case(item.case_id, item.version),
    staleTime: Infinity,
  })) });
  const detailMap = new Map<string, ResearchCase>();
  details.forEach(query => {
    if (query.data) detailMap.set(query.data.case_id, query.data);
  });
  return <RegistryRows items={items} details={detailMap} runs={runs} />;
}

function RegistryRows({ items, details, runs }: { items: CaseIndexItem[]; details: Map<string, ResearchCase>; runs: Run[] }) {
  const { search } = useLocation();
  return <div className="workspace-table-scroll"><table className="workspace-table case-register">
    <caption className="sr-only">病例目录</caption>
    <thead><tr><th scope="col">病例 / 摘要</th><th scope="col">来源</th><th scope="col">事件</th><th scope="col">进度</th><th scope="col">操作</th></tr></thead>
    <tbody>{items.map(item => {
      const detail = details.get(item.case_id);
      const last = detail?.timeline.at(-1);
      const caseRuns = runs.filter(r => r.case_id === item.case_id);
      const activeRun = caseRuns.find(r => !terminal(r.status));
      const latestRun = caseRuns[0];
      const title = detail ? clinicalCaseTitle(detail) : item.title;
      return <tr key={item.case_id}>
        <td>
          <Link className="case-id-title" to={casePath(item.case_id)} state={{ librarySearch: search }}>{item.case_id}</Link>
          <span className="case-clinical-name">{title}</span>
          <small>{detail ? `${sexName(detail.patient.sex)} · ${detail.patient.age} 岁 · ` : ''}{item.disease}</small>
        </td>
        <td>
          <span className={`workspace-type kind-${item.case_kind}`}>{kindLabels[item.case_kind]}</span>
          <small className="workspace-version">v{item.version}</small>
        </td>
        <td>
          <span className="workspace-number">{item.event_count}</span>
          <small>{last ? `${last.occurred_at} (${last.event_id})` : item.last_date || '—'}</small>
        </td>
        <td>
          {activeRun ? (
            <div className="case-progress-cell">
              <Status status={activeRun.status} />
              <small>
                <Link className="text-link" to={runPath(activeRun.run_id)}>
                  {stageNames[activeRun.stage] ?? activeRun.stage} · {activeRun.trigger_event_id}
                </Link>
              </small>
            </div>
          ) : latestRun ? (
            <div className="case-progress-cell">
              {latestRun.safety ? <DecisionBadge decision={latestRun.safety.decision} /> : <Status status={latestRun.status} />}
              <small>
                <Link className="text-link" to={latestRun.report_ready ? `${runPath(latestRun.run_id)}/report` : runPath(latestRun.run_id)}>
                  {latestRun.trigger_event_id} · {caseRuns.length} 次
                </Link>
              </small>
            </div>
          ) : (
            <div className="case-progress-cell">
              <span className="pill outline">尚未分析</span>
              {detail && <small>{caseBaselineHint(detail)}</small>}
            </div>
          )}
        </td>
        <td>
          <div className="table-quick-links">
            <Link className="text-link" to={casePath(item.case_id)} state={{ librarySearch: search }}>进入会诊</Link>
            <Link className="text-link" to={`${casePath(item.case_id)}?view=workflow`} state={{ librarySearch: search }}>资料概况</Link>
            {last && (
              <Link
                className="text-link"
                to={`/research/experiments?view=annotate&scenario=${encodeURIComponent(`${item.case_id}:v${item.version}:${last.event_id}`)}`}
              >
                人工标注
              </Link>
            )}
          </div>
        </td>
      </tr>;
    })}</tbody>
  </table></div>;
}

function RecentRuns() {
  const runs = useQuery({ queryKey: researchKeys.runs, queryFn: researchApi.runs, refetchInterval: 5000 });
  return <section className="panel workspace-recent" aria-labelledby="recent-runs-title">
    <div className="workspace-section-heading"><h2 id="recent-runs-title">最近会诊记录</h2><Link className="text-link" to="/research/runs">全部记录 <Icon name="arrow" size={14} /></Link></div>
    {runs.isPending ? <Loading /> : runs.isError ? <InlineError error={runs.error} /> : runs.data.length === 0 ?
      <p className="workspace-empty">暂无协同运行记录</p> : <ul className="workspace-recent-list">
        {runs.data.slice(0, 4).map(run => <li key={run.run_id}>
          <Link to={runPath(run.run_id)} aria-label={`打开运行 ${shortId(run.run_id)}，病例 ${run.case_id}`}>
            <div><code>#{shortId(run.run_id)}</code><Status status={run.status} /></div>
            <strong>{run.case_id}</strong><small>{dateTime(run.created_at)} · v{run.case_version} · {modeLabel(run)}</small>
          </Link>
        </li>)}
      </ul>}
  </section>;
}

export function ResearchHome() {
  const cases = useQuery({ queryKey: researchKeys.cases, queryFn: researchApi.cases });
  const runs = useQuery({ queryKey: researchKeys.runs, queryFn: researchApi.runs, refetchInterval: 5000 });
  const agreement = useQuery({ queryKey: researchKeys.reviewPanelAgreement, queryFn: researchApi.reviewPanelAgreement });
  const { params, update } = useWorkspaceParams();
  const keyword = params.get('q') ?? '';
  const queryText = keyword.trim().toLowerCase();
  const kind = params.get('kind') ?? '';
  const sort = params.get('sort') ?? '';
  if (cases.isPending) return <Loading />;
  if (cases.isError) return <ErrorState error={cases.error} retry={() => void cases.refetch()} />;
  const matches = cases.data.filter(item => (!kind || item.case_kind === kind) && (!queryText || [item.case_id, item.title, item.disease, ...item.sources].some(value => value.toLowerCase().includes(queryText))));
  if (sort === 'latest') matches.sort((a, b) => b.last_date.localeCompare(a.last_date) || a.case_id.localeCompare(b.case_id));
  if (sort === 'events') matches.sort((a, b) => b.event_count - a.event_count || a.case_id.localeCompare(b.case_id));
  const page = pageSlice(matches, Number(params.get('page')));
  const filtered = Boolean(kind || keyword);
  function reset() { update({ q: '', kind: '', page: '' }); }
  const activeRuns = runs.data?.filter(r => !terminal(r.status)).length ?? 0;
  const totalRuns = runs.data?.length ?? 0;
  const firstCaseHref = cases.data[0] ? casePath(cases.data[0].case_id) : '/research/datasets';
  const totalCutoffs = cases.data.reduce((sum, item) => sum + item.event_count, 0);
  const ag = agreement.data;

  const pipelineSteps = [
    {
      step: '第一步 · 准备病例',
      title: `共 ${cases.data.length} 份病例`,
      desc: `已整理 ${totalCutoffs} 个随访时间点，支持导入更多公开数据集`,
      status: '就绪',
      href: '/research/datasets',
      cta: '去导入数据',
      isNext: false,
    },
    {
      step: '第二步 · 发起会诊',
      title: activeRuns > 0 ? `${activeRuns} 项正在分析` : `${totalRuns} 次分析记录`,
      desc: '选择任意随访时间点，让多科室 AI 只基于当时可见资料进行讨论',
      status: activeRuns > 0 ? '执行中' : '核心步骤',
      href: firstCaseHref,
      cta: '打开首份病例',
      isNext: true,
    },
    {
      step: '第三步 · 人工标注',
      title: ag ? `${ag.multi_rated_scenarios} 条已核对 · ${ag.unadjudicated_disputes} 条待裁决` : '填写人工参考答案',
      desc: '由研究人员独立填写标准结论，并对多人意见不一致的条目进行裁决',
      status: ag && ag.unadjudicated_disputes > 0 ? '待裁决' : '参考标准',
      href: '/research/experiments?view=annotate',
      cta: '填写参考答案',
      isNext: false,
    },
    {
      step: '第四步 · 方法对比',
      title: '8 种方案评测',
      desc: '批量对比不同分析策略的准确率与安全表现，一键导出汇总结果表',
      status: '实验汇总',
      href: '/research/experiments',
      cta: '查看对比结果',
      isNext: false,
    },
  ];

  return <div className="page-enter research-page workspace-page">
    <header className="workspace-heading">
      <div>
        <h1>病例工作台</h1>
        <p>共 {cases.data.length} 份病例 · {activeRuns > 0 ? `${activeRuns} 项分析中` : `已完成 ${totalRuns} 次会诊`} · <Link className="text-link" to="/roadmap">新手不知道从哪开始？看使用指南</Link></p>
      </div>
      <div className="button-group">
        <Link className="button secondary" to="/research/experiments"><Icon name="route" size={16} />对比实验</Link>
        <Link className="button primary" to="/research/datasets"><Icon name="download" size={16} />导入数据</Link>
      </div>
    </header>
    <section className="panel research-pipeline-panel" aria-label="快速开始四步流程">
      <div className="workspace-section-heading">
        <h2>快速开始 · 四步完成研究流程</h2>
        <Link className="text-link" to="/roadmap">查看使用指南 <Icon name="arrow" size={14} /></Link>
      </div>
      <div className="research-pipeline-strip">
        {pipelineSteps.map(item => (
          <Link key={item.step} to={item.href} className={`pipeline-step-card ${item.isNext ? 'is-next' : ''}`}>
            <div className="pipeline-step-top">
              <span className="dag-step-num">{item.step}</span>
              <span className="pill outline">{item.status}</span>
            </div>
            <strong className="workspace-number">{item.title}</strong>
            <p>{item.desc}</p>
            <span className="pipeline-step-cta">{item.cta} <Icon name="arrow" size={12} /></span>
          </Link>
        ))}
      </div>
    </section>
    <div className="workspace-library-layout"><section className="panel workspace-registry" aria-labelledby="registry-title">
      <div className="workspace-section-heading"><h2 id="registry-title">病例名录</h2><button type="button" className="workspace-tool" disabled={cases.isFetching} onClick={() => void cases.refetch()}><Icon name="refresh" size={14} />{cases.isFetching ? '刷新中…' : '刷新'}</button></div>
      <div className="workspace-toolbar">
        <label className="workspace-search"><span className="sr-only">查找病例</span><input type="search" value={keyword} onChange={event => update({ q: event.target.value, page: '' })} placeholder="搜索编号、名称或来源…" /></label>
        <select aria-label="病例来源类型" value={kind} onChange={event => update({ kind: event.target.value, page: '' })}><option value="">全部来源</option>{Object.entries(kindLabels).map(([value, name]) => <option key={value} value={value}>{name}</option>)}</select>
        <select aria-label="病例排序" value={sort} onChange={event => update({ sort: event.target.value, page: '' })}><option value="">编号排序</option><option value="latest">最新日期</option><option value="events">事件数量</option></select>
      </div>
      {matches.length ? <RegistryPage items={page.rows} runs={runs.data ?? []} /> : <div className="workspace-empty"><p>{filtered ? '无匹配病例' : '病例库为空'}</p>{filtered ? <button className="text-link" onClick={reset}>重置筛选</button> : <Link className="text-link" to="/research/datasets">导入病例</Link>}</div>}
      <footer className="workspace-list-footer"><span aria-live="polite">{matches.length ? `${page.first}–${page.last} / ${matches.length}` : '0 例'}</span>{filtered && matches.length > 0 && <button className="text-link" onClick={reset}>重置</button>}<PageLinks {...page} onPage={next => update({ page: String(next) })} /></footer>
    </section><RecentRuns /></div>
  </div>;
}

const stateFilters = { '': '全部运行状态', active: '进行中', completed: '已完成', incomplete: '部分异常', failed: '执行失败', cancelled: '已停止' };

export function ResearchHistoryPage() {
  const { search: historySearch } = useLocation();
  const query = useQuery({ queryKey: ['research-runs'], queryFn: researchApi.runs, refetchInterval: 4000 });
  const { params, update } = useWorkspaceParams();
  const keyword = params.get('q') ?? '';
  const status = params.get('status') ?? '';
  const mode = params.get('mode') ?? '';
  if (query.isPending) return <Loading />;
  if (query.isError) return <ErrorState error={query.error} retry={() => void query.refetch()} />;
  const search = keyword.trim().toLowerCase();
  const matches = query.data.filter(run => {
    const inState = !status || (status === 'active' ? !terminal(run.status) : run.status === status);
    return inState && (!mode || mode === run.mode) && (!search || [run.case_id, run.run_id, run.trigger_event_id].some(value => value.toLowerCase().includes(search)));
  });
  const page = pageSlice(matches, Number(params.get('page')));
  return <div className="page-enter research-page workspace-page">
    <header className="workspace-heading"><div><h1>审阅记录</h1><p>共保存 {query.data.length} 次分析 · {query.data.filter(run => !terminal(run.status)).length} 次正在运行</p></div><Link className="button primary" to="/">挑选病例发起会诊 <Icon name="arrow" size={15} /></Link></header>
    <section className="panel workspace-registry" aria-label="运行队列"><div className="workspace-toolbar">
      <label className="workspace-search"><span className="sr-only">查找运行</span><input type="search" placeholder="搜索记录编号、病例编号或时间点…" value={keyword} onChange={event => update({ q: event.target.value, page: '' })} /></label>
      <select aria-label="运行状态" value={status} onChange={event => update({ status: event.target.value, page: '' })}>{Object.entries(stateFilters).map(([value, name]) => <option value={value} key={value}>{name}</option>)}</select>
      <select aria-label="运行方式" value={mode} onChange={event => update({ mode: event.target.value, page: '' })}><option value="">全部运行方式</option><option value="mock">本地模拟（免密钥）</option><option value="llm">大模型分析</option></select>
    </div>
    {matches.length ? <div className="workspace-table-scroll"><table className="workspace-table runs-register"><caption className="sr-only">运行结果</caption><thead><tr><th>记录编号 / 关联病例</th><th>选定时间点</th><th>运行方式与科室分工</th><th>状态</th><th>创建时间</th><th>查看</th></tr></thead><tbody>
      {page.rows.map(run => <tr key={run.run_id}>
        <td><Link className="workspace-row-title" state={{ historySearch }} to={runPath(run.run_id)}>#{shortId(run.run_id)}</Link><code>{run.case_id} · v{run.case_version}</code></td>
        <td><code>{run.trigger_event_id}</code></td>
        <td>{modeLabel(run)}<small>{routingModeNameZh(run.routing_mode)}</small></td>
        <td><Status status={run.status} /></td>
        <td><time dateTime={run.created_at}>{dateTime(run.created_at)}</time></td>
        <td>
          <div className="table-quick-links">
            <Link to={runPath(run.run_id)} state={{ historySearch }} className="text-link">查看过程</Link>
            {run.report_ready && <Link to={`${runPath(run.run_id)}/report`} state={{ historySearch }} className="text-link">会诊报告</Link>}
          </div>
        </td>
      </tr>)}
    </tbody></table></div> : <div className="workspace-empty"><p>{query.data.length ? '没有符合筛选条件的审阅记录' : '暂无审阅记录'}</p></div>}
    <footer className="workspace-list-footer"><span aria-live="polite">共 {matches.length} 条记录</span>{(keyword || status || mode) && <button className="text-link" onClick={() => update({ status: '', q: '', mode: '', page: '' })}>重置筛选</button>}<PageLinks {...page} onPage={next => update({ page: String(next) })} /></footer></section>
  </div>;
}
