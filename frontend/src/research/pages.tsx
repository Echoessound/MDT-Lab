import { Link } from 'react-router-dom';
import { DecisionBadge, Icon } from '../ui';
import './styles.css';
import './workspace.css';

export { ResearchHome, ResearchHistoryPage } from './workspace-lists';
export { ResearchCasePage } from './workspace-case';
export { ResearchRunPage, ResearchReportPage } from './workspace-run';
export { ModelSettingsPage } from './model-settings';

// /roadmap：极简使用指南
export function ResearchRoadmapPage() {
  const steps = [
    {
      step: '1 · 准备病例',
      title: '导入数据',
      tone: 'is-done',
      desc: '导入公开队列或 JSON',
      href: '/research/datasets',
      cta: '导入数据',
    },
    {
      step: '2 · 发起会诊',
      title: '选时点分析',
      tone: 'is-active',
      desc: '锁定日期，屏蔽后续记录',
      href: '/',
      cta: '选择病例',
    },
    {
      step: '3 · 人工标注',
      title: '填写参考答案',
      tone: 'is-done',
      desc: '独立填写标准答案并裁决',
      href: '/research/experiments?view=annotate',
      cta: '填写答案',
    },
    {
      step: '4 · 方法对比',
      title: '实验与导表',
      tone: 'is-done',
      desc: '运行 8 组对照，导出表格',
      href: '/research/experiments',
      cta: '对比实验',
    },
  ];

  const conclusions = [
    { decision: 'READY_FOR_REVIEW' as const, summary: '资料齐备且无冲突，可进入复核。' },
    { decision: 'NEED_MORE_INFORMATION' as const, summary: '缺少关键检查，需先补齐资料。' },
    { decision: 'DEFER_DECISION' as const, summary: '存在分歧或异常，需人工复核。' },
  ];

  const faqs = [
    { q: '时间截断', a: '选定日期后的记录自动隐藏，防止提前剧透。' },
    { q: '免密钥模式', a: '未配 API Key 时可直接用本地模拟运行。' },
    { q: '科研边界', a: '仅供科研与教学实验，不作临床诊疗依据。' },
  ];

  return (
    <div className="page-enter research-page workspace-page">
      <header className="workspace-heading">
        <div>
          <h1>使用指南</h1>
        </div>
        <Link className="button primary" to="/"><Icon name="grid" size={15} />进入病例库</Link>
      </header>

      <section className="panel research-pipeline-panel" aria-label="四步流程">
        <div className="workspace-section-heading">
          <h2>四步流程</h2>
        </div>
        <div className="research-pipeline-strip">
          {steps.map(item => (
            <Link key={item.step} to={item.href} className={`pipeline-step-card ${item.tone === 'is-active' ? 'is-next' : ''}`}>
              <div className="pipeline-step-top">
                <span className="dag-step-num">{item.step}</span>
              </div>
              <strong>{item.title}</strong>
              <p>{item.desc}</p>
              <span className="pipeline-step-cta">{item.cta} <Icon name="arrow" size={12} /></span>
            </Link>
          ))}
        </div>
      </section>

      <section className="panel workflow-card" aria-label="三种结论">
        <div className="workspace-section-heading">
          <h2>三种结论</h2>
        </div>
        <div className="roadmap-grid">
          {conclusions.map(item => (
            <article key={item.decision} className="roadmap-phase-card">
              <div className="pipeline-step-top">
                <DecisionBadge decision={item.decision} />
              </div>
              <p>{item.summary}</p>
            </article>
          ))}
        </div>
      </section>

      <section className="panel workflow-card" aria-label="关键说明">
        <div className="workspace-section-heading">
          <h2>关键说明</h2>
        </div>
        <div className="roadmap-grid">
          {faqs.map(item => (
            <article key={item.q} className="roadmap-phase-card">
              <h3>{item.q}</h3>
              <p>{item.a}</p>
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
