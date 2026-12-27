export type Destination = {
  label: string;
  href: string;
  icon: string;
  group: '工作区' | '管理';
};

export const destinations: Destination[] = [
  { label: '病例库', href: '/', icon: 'grid', group: '工作区' },
  { label: '审阅记录', href: '/research/runs', icon: 'history', group: '工作区' },
  { label: '会诊看板', href: '/research/agents', icon: 'network', group: '工作区' },
  { label: '自定义流程', href: '/research/orchestration', icon: 'route', group: '工作区' },
  { label: '对比实验', href: '/research/experiments', icon: 'route', group: '工作区' },
  { label: '导入数据', href: '/research/datasets', icon: 'database', group: '管理' },
  { label: '模型配置', href: '/settings/models', icon: 'settings', group: '管理' },
];

export const help = { label: '使用指南', href: '/roadmap', icon: 'book' };

export function locationContext(path: string) {
  const [, first, second, third, fourth] = path.split('/');
  if (first === 'research' && second === 'cases' && third) {
    return { section: destinations[0], detail: third };
  }
  if (first === 'research' && second === 'runs' && third) {
    return { section: destinations[1], detail: fourth === 'report' ? '会诊报告' : '运行详情' };
  }
  if (['legacy', 'cases', 'runs'].includes(first)) {
    return { section: { label: '旧版工作台', href: '/legacy' }, detail: '' };
  }
  const normalized = path.replace(/\/+$/, '') || '/';
  const section = [...destinations, help].find(item => item.href === normalized);
  return { section: section ?? { label: '页面未找到', href: '' }, detail: '' };
}

export type JumpItem = { label: string; detail: string; href: string; icon: string };
type SearchCase = { case_id: string; title: string };
type SearchRun = { run_id: string; case_id: string; case_version: number };

export const quickActions: JumpItem[] = [
  { label: '填写人工参考答案（盲标）', detail: '快捷操作 · 人工评估与分歧裁决', href: '/research/experiments?view=annotate', icon: 'check' },
  { label: '设计自定义会诊流程', detail: '快捷操作 · 按需增删科室与流程步骤', href: '/research/orchestration', icon: 'route' },
  { label: '运行方法对比与统计分析', detail: '快捷操作 · 对比 8 种分析方案与导出表格', href: '/research/experiments', icon: 'route' },
  { label: '导入患者资料与外部数据集', detail: '快捷操作 · 检验数据完整性并入库', href: '/research/datasets', icon: 'database' },
  { label: '切换 AI 大模型连接方案', detail: '快捷操作 · 为各科室指定不同模型', href: '/settings/models', icon: 'settings' },
];

export function jumpResults(raw: string, cases: SearchCase[], runs: SearchRun[]): JumpItem[] {
  const term = raw.trim().toLocaleLowerCase();
  const matches = (...fields: string[]) => fields.some(field => field.toLocaleLowerCase().includes(term));
  const pages = [...destinations, help]
    .filter(page => matches(page.label))
    .map(page => ({ ...page, detail: '页面' }));
  const actions = quickActions.filter(act => matches(act.label, act.detail));
  if (!term) return [...quickActions.slice(0, 3), ...pages];
  const matchingCases = cases.filter(item => matches(item.case_id, item.title)).slice(0, 6);
  const matchingRuns = runs.filter(item => matches(item.run_id, item.case_id)).slice(0, 6);
  return [
    ...actions,
    ...pages,
    ...matchingCases.map(item => ({
      label: item.case_id, detail: item.title, icon: 'file',
      href: '/research/cases/' + encodeURIComponent(item.case_id),
    })),
    ...matchingRuns.map(item => ({
      label: item.run_id, detail: item.case_id + ' · v' + item.case_version, icon: 'history',
      href: '/research/runs/' + encodeURIComponent(item.run_id),
    })),
  ];
}
