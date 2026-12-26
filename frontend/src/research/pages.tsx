import { Link } from 'react-router-dom';
import { Icon } from '../ui';
import './styles.css';
import './workspace.css';

export { ResearchHome, ResearchHistoryPage } from './workspace-lists';
export { ResearchCasePage } from './workspace-case';
export { ResearchRunPage, ResearchReportPage } from './workspace-run';
export { ModelSettingsPage } from './model-settings';

// The /roadmap route serves as the compact visual architecture & G01-G07 gate matrix.
export function ResearchRoadmapPage() {
  const gates = [
    { id: 'G01', title: '模型联调与遥测', tag: '已核验', tone: 'is-done', metric: '首轮校验计数 · 断点续跑' },
    { id: 'G02', title: '队列冻结与 A0 时序', tag: '已核验', tone: 'is-done', metric: 'ACRIN · TCIA · TCGA · MSK' },
    { id: 'G03', title: '五维盲标与仲裁', tag: '已核验', tone: 'is-done', metric: 'κ · SHA-256 · consensus.jsonl' },
    { id: 'G04', title: '8 组配对消融', tag: '已核验', tone: 'is-done', metric: 'B0–B3 · A1–A5 · 分层评分' },
    { id: 'G05', title: '先导规划与封存', tag: '封存核验中', tone: 'is-active', metric: '43 族开发 · 100 族留出封存' },
    { id: 'G06', title: '正式测试集实验', tag: '待解封', tone: '', metric: 'Bootstrap CI · McNemar · 归因' },
    { id: 'G07', title: '答辩演示与复现', tag: '0-HTTP 就绪', tone: 'is-done', metric: '3 路线离线回放 · 0 泄漏' },
  ];

  const mechanisms = [
    { step: '01 截断', title: 'freeze_context', meta: '(occurred_at, event_id) + unplaced 隔离', href: '/' },
    { step: '02 调度', title: 'event / adaptive', meta: '四科路由 · 单轮快照协商', href: '/research/agents' },
    { step: '03 盲标', title: '5-dim κ + SHA-256', meta: '共识 > 一致 > 单人', href: '/research/experiments?view=annotate' },
    { step: '04 评测', title: 'mdt-library-eval-v3', meta: '分层指标 · LaTeX / CSV', href: '/research/experiments' },
  ];

  return (
    <div className="page-enter research-page workspace-page">
      <header className="workspace-heading">
        <div>
          <h1>架构与里程碑</h1>
          <p>重大疾病全病程 MDT 序贯协同研究台 · feat/plan-aligned-ui</p>
        </div>
        <div className="button-group">
          <Link className="button secondary" to="/research/experiments?view=annotate"><Icon name="check" size={15} />盲标工作台</Link>
          <Link className="button primary" to="/"><Icon name="grid" size={15} />病例库</Link>
        </div>
      </header>

      <section className="panel research-pipeline-panel" aria-label="核心机制链">
        <div className="research-pipeline-strip">
          {mechanisms.map(item => (
            <Link key={item.step} to={item.href} className="pipeline-step-card">
              <div className="pipeline-step-top">
                <span className="dag-step-num">{item.step}</span>
                <span className="pipeline-step-cta"><Icon name="arrow" size={12} /></span>
              </div>
              <strong><code>{item.title}</code></strong>
              <p>{item.meta}</p>
            </Link>
          ))}
        </div>
      </section>

      <section className="panel workflow-card">
        <div className="workspace-section-heading">
          <h2>G01–G07 计划门禁矩阵</h2>
          <span className="pill status-completed">非诊疗科研工具</span>
        </div>
        <div className="roadmap-grid">
          {gates.map(gate => (
            <article key={gate.id} className={`roadmap-phase-card ${gate.tone}`.trim()}>
              <div className="pipeline-step-top">
                <span className="dag-step-num">{gate.id}</span>
                <span className={`pill ${gate.tone === 'is-done' ? 'status-completed' : gate.tone === 'is-active' ? 'soft' : 'outline'}`}>{gate.tag}</span>
              </div>
              <h3>{gate.title}</h3>
              <p>{gate.metric}</p>
            </article>
          ))}
        </div>
      </section>
    </div>
  );
}
