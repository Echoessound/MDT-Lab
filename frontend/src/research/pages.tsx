import { Link } from 'react-router-dom';
import { DecisionBadge, Icon } from '../ui';
import './styles.css';
import './workspace.css';

export { ResearchHome, ResearchHistoryPage } from './workspace-lists';
export { ResearchCasePage } from './workspace-case';
export { ResearchRunPage, ResearchReportPage } from './workspace-run';
export { ModelSettingsPage } from './model-settings';

// /roadmap：面向首次使用者的使用指南，清晰说明操作步骤与三种安全结论含义。
export function ResearchRoadmapPage() {
  const steps = [
    {
      step: '01 准备研究病例',
      title: '导入或检查病例资料',
      tag: '起点',
      tone: 'is-done',
      desc: '先在「导入数据」加入公开队列或示例病例，系统会自动整理每次就诊、影像、基因检测与病理记录。',
      href: '/research/datasets',
      cta: '去导入数据',
    },
    {
      step: '02 发起多科会诊',
      title: '选定时间点，系统只看当时资料',
      tag: '核心操作',
      tone: 'is-active',
      desc: '进入任意病例，在时间轴上点击某一天的就诊记录。AI 模拟多个科室分工讨论，不会提前偷看之后的结果。',
      href: '/',
      cta: '去选病例开始',
    },
    {
      step: '03 填写人工参考答案',
      title: '由研究人员独立判定并解决分歧',
      tag: '对齐标准',
      tone: 'is-done',
      desc: '为同一病程节点勾选人工参考答案；当两位评价者结论不一致时，再由仲裁人给出最终标准答案。',
      href: '/research/experiments?view=annotate',
      cta: '去填写答案',
    },
    {
      step: '04 方法对比与导表',
      title: '对比不同分析方案的表现',
      tag: '实验汇总',
      tone: 'is-done',
      desc: '批量运行 8 种对照方案，查看准确率和安全指标差异，并一键导出论文可用的表格或数据文件。',
      href: '/research/experiments',
      cta: '去对比实验',
    },
  ];

  const conclusions = [
    {
      decision: 'READY_FOR_REVIEW' as const,
      summary: '资料完整且无明显冲突，可以支持按当前方向继续推进方案评估。',
    },
    {
      decision: 'NEED_MORE_INFORMATION' as const,
      summary: '当前时间点缺少关键检查（例如尚未拿到病理、分期或核心基因检测），建议先补齐资料。',
    },
    {
      decision: 'DEFER_DECISION' as const,
      summary: '病程出现明显进展、风险升高或科室之间存在较大分歧，建议交由高年资专家或线下重点复核。',
    },
  ];

  const faqs = [
    {
      q: '为什么在时间轴上选了某一天之后，后面的检查记录看不到了？',
      a: '这是系统故意做的“防剧透”保护：为了公平测试系统在历史某个时刻能不能做出正确判断，该时间点之后的记录会被自动隐藏。',
    },
    {
      q: '没有大模型 API 密钥也能体验完整流程吗？',
      a: '可以。在发起会诊或对比实验时选择「本地模拟（免密钥）」，即可直接跑通整个会诊与实验导表流程；需要真实大模型推演时再到「模型配置」填写密钥。',
    },
    {
      q: '这里生成的报告可以直接用于真实患者看病吗？',
      a: '不可以。本系统仅用于医学人工智能科研与教学实验，所有分析和结论都不能替代临床医生的真实诊疗判断。',
    },
  ];

  return (
    <div className="page-enter research-page workspace-page">
      <header className="workspace-heading">
        <div>
          <h1>使用指南</h1>
          <p>第一次使用 MDT 协同台？按下面 4 步即可完成从病例准备到实验导表的全过程</p>
        </div>
        <div className="button-group">
          <Link className="button secondary" to="/research/experiments?view=annotate"><Icon name="check" size={15} />填写参考答案</Link>
          <Link className="button primary" to="/"><Icon name="grid" size={15} />回到病例库</Link>
        </div>
      </header>

      <section className="panel research-pipeline-panel" aria-label="快速上手四步">
        <div className="workspace-section-heading">
          <h2>四步上手流程</h2>
          <span className="pill status-completed">科研模拟 · 非真实诊疗</span>
        </div>
        <div className="research-pipeline-strip">
          {steps.map(item => (
            <Link key={item.step} to={item.href} className={`pipeline-step-card ${item.tone === 'is-active' ? 'is-next' : ''}`}>
              <div className="pipeline-step-top">
                <span className="dag-step-num">{item.step}</span>
                <span className="pill outline">{item.tag}</span>
              </div>
              <strong>{item.title}</strong>
              <p>{item.desc}</p>
              <span className="pipeline-step-cta">{item.cta} <Icon name="arrow" size={12} /></span>
            </Link>
          ))}
        </div>
      </section>

      <section className="panel workflow-card" aria-label="三种审阅结论含义">
        <div className="workspace-section-heading">
          <h2>会诊报告里的三种结论分别代表什么？</h2>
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

      <section className="panel workflow-card" aria-label="常见问题">
        <div className="workspace-section-heading">
          <h2>常见问题</h2>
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
