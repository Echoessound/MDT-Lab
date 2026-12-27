import { useEffect, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ErrorState, Icon, Loading } from '../ui';
import { researchApi } from './api';
import { eventNames, InlineError, roleNames, roleOrder } from './components';
import { researchKeys } from './query-keys';
import type { AnnotationTask, BlindAnnotation, BlindMaterial, Role } from './schemas';
import { PageLinks, pageSlice } from './workspace-controls';
import { factKeyLabel } from './zh-dict';
import { ConflictAssessmentControl, initialConflictState, serializeConflictState, type ConflictMode } from './conflict-assessment';

type Decision = BlindAnnotation['expected_decision'];

function toggle<T>(values: T[], value: T) {
  return values.includes(value) ? values.filter(item => item !== value) : [...values, value];
}

function ReferenceForm({ task, reviewer, material, existing, onChanged }: {
  task: AnnotationTask;
  reviewer: string;
  material: BlindMaterial;
  existing: BlindAnnotation | null;
  onChanged: () => void;
}) {
  const client = useQueryClient();
  const [decision, setDecision] = useState<Decision | ''>(existing?.expected_decision ?? '');
  const [roles, setRoles] = useState<Role[]>(existing?.required_agents ?? []);
  const [evidence, setEvidence] = useState(existing?.evidence_ids ?? []);
  const [missing, setMissing] = useState(existing?.missing_fields.join('\n') ?? '');
  const initConflict = initialConflictState(existing?.expected_conflicts);
  const [conflictMode, setConflictMode] = useState<ConflictMode>(initConflict.mode);
  const [conflictText, setConflictText] = useState(initConflict.text);
  const [rationale, setRationale] = useState(existing?.rationale ?? '');
  const ownKey = ['own-annotation', task.scenario_id, reviewer];
  const allEvidenceIds = material.events.flatMap(ev => Object.keys(ev.facts).map(k => `${ev.event_id}:${k}`));
  const conflictPayload = serializeConflictState(conflictMode, conflictText);
  const conflictIncomplete = conflictMode === 'present' && (!conflictPayload || conflictPayload.length === 0);

  const save = useMutation({
    mutationFn: (label: Decision) => researchApi.saveAnnotation(task.scenario_id, {
      case_id: task.case_id, case_version: task.case_version, trigger_event_id: task.trigger_event_id,
      annotator_id: reviewer, input_sha256: material.input_sha256, evidence_ids: evidence,
      required_agents: roles, expected_decision: label,
      missing_fields: [...new Set(missing.split(/\r?\n/).map(field => field.trim()).filter(Boolean))],
      ...(conflictPayload !== undefined ? { expected_conflicts: conflictPayload } : {}),
      rationale: rationale.trim(),
    }),
    onSuccess: record => { client.setQueryData(ownKey, record); onChanged(); },
  });
  const remove = useMutation({
    mutationFn: () => researchApi.deleteAnnotation(task.scenario_id, reviewer),
    onSuccess: () => { client.setQueryData(ownKey, null); onChanged(); },
  });
  const busy = save.isPending || remove.isPending;
  const locked = !reviewer || (task.annotated && !existing);
  const stale = Boolean(existing?.input_sha256 && existing.input_sha256 !== material.input_sha256);
  return <div className="workspace-column">
    <section className="panel blind-material-panel">
      <div className="workspace-section-heading">
        <div><h2>当时可见病历资料</h2>
          <p className="muted">{task.case_id} · v{task.case_version} · {material.events.at(-1)?.occurred_at}（{task.trigger_event_id}）</p>
        </div>
        <span className="pill outline">{material.events.length} 条记录</span>
      </div>
      <div className="blind-frozen-events">{material.events.map(event =>
        <article key={event.event_id} className={`blind-event-card ${event.event_id === task.trigger_event_id ? 'is-cutoff' : ''}`}>
          <div className="blind-event-head"><strong>{event.occurred_at} · {event.title}</strong>
            <span className="pill soft">{eventNames[event.event_type]} · {event.event_id}</span></div>
          <div className="blind-evidence-list">{Object.entries(event.facts).map(([key, value]) => {
            const id = `${event.event_id}:${key}`;
            return <label key={id} className="blind-evidence-row">
              <input type="checkbox" aria-label={`引用 ${id}`} checked={evidence.includes(id)}
                disabled={locked || busy || stale} onChange={() => setEvidence(prev => toggle(prev, id))} />
              <span><strong>{factKeyLabel(key)}</strong><small>{id}</small></span>
              <span>{value === null ? '未记录' : typeof value === 'boolean' ? (value ? '是' : '否') : String(value)}</span>
            </label>;
          })}</div>
        </article>)}</div>
    </section>
    <section className="panel">
      <div className="workspace-section-heading"><h2>我的参考判断</h2>
        {existing && <span className="pill soft" role="status">已保存 · {reviewer}</span>}</div>
      {locked ? <p className="muted">{reviewer ? '已有其他人填写参考答案，请选下一项或切换为「多人核对与仲裁」。' : '请先在左侧输入你的标注人编号。'}</p>
        : <form className="research-form" onSubmit={e => {
            e.preventDefault();
            if (decision && roles.length && !busy && !stale && !conflictIncomplete) save.mutate(decision);
          }}>
          {stale && <p className="notice" role="alert">病例内容有更新，请刷新后再核对。</p>}
          <label>参考结论
            <select value={decision} required onChange={e => setDecision(e.target.value as Decision)}>
              <option value="" disabled>请选择结论</option>
              <option value="READY_FOR_REVIEW">建议推进方案评估</option>
              <option value="NEED_MORE_INFORMATION">资料不足，需先补充检查</option>
              <option value="DEFER_DECISION">风险高或有分歧，建议暂缓</option>
            </select></label>
          <fieldset className="blind-roles"><legend>应参与讨论的科室（至少选 1 个）</legend>
            <div className="fact-toggle-grid">{roleOrder.map(role =>
              <label key={role} className={`fact-toggle-chip ${roles.includes(role) ? 'is-active' : ''}`}>
                <input type="checkbox" checked={roles.includes(role)} onChange={() => setRoles(prev => toggle(prev, role))} />
                <span>{roleNames[role]}</span></label>)}</div>
          </fieldset>
          <ConflictAssessmentControl
            mode={conflictMode}
            text={conflictText}
            disabled={busy || stale}
            availableEvidenceIds={allEvidenceIds}
            onModeChange={setConflictMode}
            onTextChange={setConflictText}
          />
          <label>缺失字段（每行一项）
            <textarea rows={2} value={missing} onChange={e => setMissing(e.target.value)} /></label>
          <label>判断依据
            <textarea rows={3} maxLength={2000} value={rationale} onChange={e => setRationale(e.target.value)}
              placeholder="关键事实、缺口或冲突依据" /></label>
          <p className="muted">已引用 {evidence.length} 项事实</p>
          <InlineError error={save.error || remove.error} />
          <div className="button-group">
            <button className="button primary" type="submit" disabled={!decision || !roles.length || busy || stale || conflictIncomplete}>
              <Icon name="check" size={15} />{save.isPending ? '保存中…' : '保存参考'}</button>
            {existing && <button className="button secondary" type="button" disabled={busy}
              onClick={() => remove.mutate()}>删除</button>}
          </div>
        </form>}
    </section>
  </div>;
}

function ReviewTask({ task, reviewer, onChanged }: {
  task: AnnotationTask; reviewer: string; onChanged: () => void;
}) {
  const material = useQuery({ queryKey: researchKeys.blindMaterial(task.scenario_id), queryFn: () => researchApi.blindMaterial(task) });
  const own = useQuery({
    queryKey: researchKeys.ownAnnotation(task.scenario_id, reviewer),
    queryFn: () => researchApi.ownAnnotation(task.scenario_id, reviewer), enabled: Boolean(reviewer),
  });
  if (material.isError || (reviewer && own.isError)) return <ErrorState error={material.error || own.error}
    retry={() => { void material.refetch(); if (reviewer) void own.refetch(); }} />;
  if (!material.data || (reviewer && own.isPending)) return <Loading />;
  return <ReferenceForm key={JSON.stringify([task.scenario_id, material.data.input_sha256, reviewer, own.data?.updated_at])}
    task={task} material={material.data} existing={own.data ?? null} reviewer={reviewer} onChanged={onChanged} />;
}

export function BlindReviewWorkbench({ requestedScenario = '', onChanged }: { requestedScenario?: string; onChanged: () => void }) {
  const tasks = useQuery({ queryKey: researchKeys.annotationTasks, queryFn: researchApi.annotationTasks });
  const [selected, setSelected] = useState(requestedScenario);
  const [reviewer, setReviewer] = useState(() => {
    try { return sessionStorage.getItem('mdt-active-reviewer') ?? ''; } catch { return ''; }
  });
  const [identity, setIdentity] = useState(reviewer);
  const [page, setPage] = useState(1);

  useEffect(() => {
    if (!requestedScenario || !tasks.data) return;
    const idx = tasks.data.findIndex(t => t.scenario_id === requestedScenario);
    if (idx >= 0) {
      setSelected(requestedScenario);
      setPage(Math.floor(idx / 20) + 1);
    }
  }, [requestedScenario, tasks.data]);
  if (tasks.isError) return <ErrorState error={tasks.error} retry={() => void tasks.refetch()} />;
  if (!tasks.data) return <Loading />;
  const queue = tasks.data;
  const active = queue.find(t => t.scenario_id === selected) ?? queue[0];
  if (!active) return <p className="workspace-empty">当前病例库没有可标注的截点。</p>;
  const done = queue.filter(t => t.annotated).length;
  const { rows, page: currentPage, pages, first } = pageSlice(queue, page);
  const selectNext = () => {
    const start = queue.indexOf(active) + 1;
    const next = [...queue.slice(start), ...queue.slice(0, start)].find(t => !t.annotated && t !== active);
    if (next) { setSelected(next.scenario_id); setPage(Math.floor(queue.indexOf(next) / 20) + 1); }
  };
  return <div className="blind-annotation-layout">
    <aside className="panel blind-scenario-list" aria-label="盲标任务队列">
      <div className="workspace-section-heading"><h2>截点队列</h2><span className="pill soft">{done} / {queue.length} 已标</span></div>
      <div className="blind-progress-wrap">
        <progress max={queue.length} value={done} aria-label="当前版本标注进度" />
        <form className="research-form" onSubmit={e => { e.preventDefault(); setReviewer(identity.trim()); }}>
          <label>标注人编号<input value={identity} maxLength={80} required readOnly={Boolean(reviewer)}
            onChange={e => setIdentity(e.target.value)} autoComplete="off" /></label>
          {reviewer ? <button type="button" className="button secondary" onClick={() => { setIdentity(''); setReviewer(''); }}>切换标注人</button>
            : <button className="button secondary" disabled={!identity.trim()}>使用此编号</button>}
        </form>
        <button type="button" className="text-link" disabled={!queue.some(t => !t.annotated && t !== active)}
          onClick={selectNext}>下一待标截点 <Icon name="arrow" size={14} /></button>
      </div>
      <div className="blind-list-scroll">{rows.map((task, index) =>
        <button type="button" key={task.scenario_id} aria-current={task === active ? 'true' : undefined}
          className={`blind-scenario-btn ${task === active ? 'is-selected' : ''}`} onClick={() => setSelected(task.scenario_id)}>
          <strong>任务 {first + index}</strong>
          <span className={`pill ${task.annotated ? 'status-completed' : 'outline'}`}>{task.annotated ? '已标注' : '待标'}</span>
        </button>)}</div>
      <PageLinks page={currentPage} pages={pages} onPage={setPage} />
    </aside>
    <ReviewTask key={active.scenario_id} task={active} reviewer={reviewer}
      onChanged={() => { void tasks.refetch(); onChanged(); }} />
  </div>;
}
