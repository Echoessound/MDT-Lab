import { useRef, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { DecisionBadge, Icon, Loading } from '../ui';
import { researchApi } from './api';
import { InlineError, eventNames, roleNames } from './components';
import type { AblationMatrix, CaseAttachment, ImagingPipeline, LongitudinalDynamics, ResearchCase, WorkflowPlan } from './schemas';

import { factKeyLabel, sourceNameLabel } from './zh-dict';

type RealImageFilter = 'normal' | 'lung' | 'mediastinal' | 'invert';

function RealAttachmentPanel({ caseId, eventId, allowUpload }: {
  caseId: string;
  eventId: string;
  allowUpload?: boolean;
}) {
  const client = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [filter, setFilter] = useState<RealImageFilter>('normal');
  const [zoomed, setZoomed] = useState(false);

  const listQuery = useQuery({
    queryKey: ['research-attachments', caseId, eventId],
    queryFn: () => researchApi.listAttachments(caseId, eventId),
  });

  const upload = useMutation({
    mutationFn: (file: File) => researchApi.uploadAttachment(caseId, eventId, file),
    onSuccess: () => {
      if (fileRef.current) fileRef.current.value = '';
      void client.invalidateQueries({ queryKey: ['research-attachments', caseId, eventId] });
    },
  });

  const remove = useMutation({
    mutationFn: (attachmentId: string) => researchApi.deleteAttachment(caseId, attachmentId),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: ['research-attachments', caseId, eventId] });
    },
  });

  const attachments = listQuery.data ?? [];

  function renderAttachmentBody(item: CaseAttachment) {
    const contentUrl = `/api/v2/cases/${encodeURIComponent(caseId)}/attachments/${encodeURIComponent(item.attachment_id)}/content`;
    const meta = item.metadata;
    const dicomTags = (meta.dicom_tags && typeof meta.dicom_tags === 'object') ? meta.dicom_tags as Record<string, unknown> : null;
    const piiSkipped = typeof meta.pii_group_0010_skipped === 'number' ? meta.pii_group_0010_skipped : 0;

    return (
      <div key={item.attachment_id} className="real-attachment-card">
        <div className="real-attachment-head">
          <div>
            <strong>{item.filename}</strong>
            <small>
              {String(meta.format ?? item.kind.toUpperCase())} · {(item.byte_count / 1024).toFixed(1)} KB
              {meta.width && meta.height ? ` · 真实尺寸 ${meta.width} × ${meta.height} px` : ''}
              {piiSkipped > 0 ? ` · 已安全剥离 ${piiSkipped} 项 0x0010 患者隐私标签` : ''}
            </small>
          </div>
          <div className="button-group">
            <a className="workspace-tool" href={contentUrl} target="_blank" rel="noreferrer">
              <Icon name="download" size={13} />原始文件
            </a>
            {allowUpload && (
              <button
                type="button"
                className="workspace-tool"
                disabled={remove.isPending}
                onClick={() => remove.mutate(item.attachment_id)}
              >
                移除
              </button>
            )}
          </div>
        </div>

        {item.kind === 'image' && (
          <div className="real-image-viewer">
            <div className="imaging-controls-bar">
              <div className="imaging-window-group" role="group" aria-label="真实影像视觉窗位滤镜">
                {([
                  ['normal', '原始灰度'],
                  ['lung', '高对比肺窗'],
                  ['mediastinal', '柔和纵隔'],
                  ['invert', '反相突出'],
                ] as const).map(([key, label]) => (
                  <button key={key} type="button" aria-pressed={filter === key} onClick={() => setFilter(key)}>
                    {label}
                  </button>
                ))}
              </div>
              <button type="button" className="workspace-tool" onClick={() => setZoomed(z => !z)}>
                <Icon name="eye" size={13} />{zoomed ? '还原 1×' : '放大 1.5×'}
              </button>
            </div>
            <div className={`real-image-frame filter-${filter} ${zoomed ? 'is-zoomed' : ''}`}>
              <img src={contentUrl} alt={item.filename} loading="lazy" />
            </div>
          </div>
        )}

        {dicomTags && Object.keys(dicomTags).length > 0 && (
          <dl className="event-facts">
            {Object.entries(dicomTags).map(([k, v]) => (
              <div key={k}><dt>DICOM · {k}</dt><dd>{String(v)}</dd></div>
            ))}
          </dl>
        )}

        <small className="source-hash">内容寻址指纹 (SHA-256)：<code>{item.sha256}</code></small>
      </div>
    );
  }

  return (
    <div className="real-attachment-section">
      <div className="real-attachment-bar">
        <div>
          <h3>真实医学影像与检查附件（已挂载 {attachments.length} 份）</h3>
          <p className="muted">支持真实 DICOM (.dcm，自动剥离 0x0010 患者隐私标签)、断层图像 (.png/.jpg/.webp) 或检查报告 (.pdf)；仅展示文件真实解析头信息，不虚构任何测量值。</p>
        </div>
        {allowUpload && (
          <label className="button secondary real-upload-btn">
            <Icon name="download" size={14} />
            {upload.isPending ? '正在校验并解析…' : '挂载真实影像 / DICOM'}
            <input
              ref={fileRef}
              type="file"
              accept=".png,.jpg,.jpeg,.webp,.dcm,.pdf"
              hidden
              disabled={upload.isPending}
              onChange={e => {
                const f = e.target.files?.[0];
                if (f) upload.mutate(f);
              }}
            />
          </label>
        )}
      </div>
      <InlineError error={upload.error || remove.error || listQuery.error} />
      {attachments.length > 0 && (
        <div className="real-attachment-list">{attachments.map(renderAttachmentBody)}</div>
      )}
    </div>
  );
}

export function MedicalImagingWorkbench({ imaging, allowUpload = false }: { imaging: ImagingPipeline; allowUpload?: boolean }) {
  const [selectedId, setSelectedId] = useState('');
  const study = imaging.studies.find(item => item.study_id === selectedId) ?? imaging.studies[0];
  if (!study) {
    return <section className="panel workflow-card"><h2>影像检查登记</h2>
      <p className="muted">截至 {imaging.trigger_event_id} 没有可见的影像检查记录。</p>
    </section>;
  }
  const badge = {
    documented: { label: '已有登记', cls: 'outline' },
    incomplete: { label: '登记注明资料不全', cls: 'status-running' },
    conflict: { label: '同日记录有矛盾', cls: 'status-failed' },
  }[study.record_status];

  return (
    <section className="panel workflow-card" aria-label="影像检查登记">
      <div className="workspace-section-heading">
        <div>
          <h2>影像检查登记</h2>
          <p className="muted">截至 {imaging.trigger_event_id} 共 {imaging.study_count} 条。当前仅有登记元数据，像素质控与病灶测量均未执行。</p>
        </div>
        <span className={`pill ${badge.cls}`}>{badge.label}</span>
      </div>
      {imaging.studies.length > 1 && (
        <label className="workspace-version-select">选择检查
          <select value={study.study_id} onChange={event => setSelectedId(event.target.value)}>
            {imaging.studies.map(item => (
              <option key={item.study_id} value={item.study_id}>{item.occurred_at} · {item.title}（{item.event_id}）</option>
            ))}
          </select>
        </label>
      )}
      <div>
        <h3>{study.title}</h3>
        <p className="workspace-meta">{study.occurred_at} · {study.event_id} · {sourceNameLabel(study.source_name)}（{study.synthetic ? '合成来源' : '公开来源'}）</p>
      </div>
      {study.record_fields.length > 0 && (
        <div className="workspace-table-scroll">
          <table className="workspace-table">
            <thead><tr><th>登记字段</th><th>记录值</th><th>原始列</th><th>证据编号</th></tr></thead>
            <tbody>{study.record_fields.map(field => (
              <tr key={field.evidence_id}>
                <td>{factKeyLabel(field.fact_key)}</td>
                <td>{field.value === null ? '未记录' : typeof field.value === 'boolean' ? (field.value ? '是' : '否') : String(field.value)}</td>
                <td>{field.source_field ?? '—'}</td><td><code>{field.evidence_id}</code></td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}
      {study.conflict_evidence_ids.length > 0 && (
        <p className="subtle-note">需核对的相反记录　{study.conflict_evidence_ids.join('、')}</p>
      )}
      <details className="workspace-advanced">
        <summary>查看来源定位</summary>
        <dl className="detail-list">
          <div><dt>来源版本</dt><dd>{study.dataset_version}</dd></div>
          {study.source_record_id && <div><dt>记录编号</dt><dd>{study.source_record_id}</dd></div>}
          {study.source_record_locator && <div><dt>原始位置</dt><dd>{study.source_record_locator}</dd></div>}
          {study.artifact_sha256 && <div><dt>文件指纹 SHA-256</dt><dd><code>{study.artifact_sha256}</code></dd></div>}
        </dl>
      </details>
      <RealAttachmentPanel caseId={imaging.case_id} eventId={study.event_id} allowUpload={allowUpload} />
    </section>
  );
}

export function AutomatedWorkflowBlueprint({
  plan,
  isLatestVersion,
  onEnriched,
}: {
  plan: WorkflowPlan;
  isLatestVersion: boolean;
  onEnriched?: (updated: ResearchCase) => void;
}) {
  const enrich = useMutation({
    mutationFn: () => researchApi.autoEnrich(plan.case_id, plan.case_version, plan.trigger_event_id),
    onSuccess: updated => {
      onEnriched?.(updated);
    },
  });

  const complexityBadge = {
    standard: 'status-completed',
    elevated: 'status-running',
    high_risk: 'status-failed',
  }[plan.complexity_level];

  const showEnrichAction = isLatestVersion && plan.completeness.can_auto_enrich;

  return (
    <section className="panel workflow-card" aria-label="案例自适应医疗流程蓝图">
      <div className="workspace-section-heading">
        <div>
          <h2>当前截点审阅计划</h2>
          <p className="muted">截断边界与派生完备度对比</p>
        </div>
        <span className={`pill ${complexityBadge}`}>{plan.complexity_label}</span>
      </div>

      <div className="workflow-summary-banner">
        <div>
          <span>当前临床审阅阶段</span>
          <strong>{plan.clinical_phase}</strong>
          <small>已纳入 {plan.visible_event_count} 条可见事件 · 屏蔽 {plan.excluded_future_event_count} 条未来事件</small>
        </div>
        <div>
          <span>严格规则资料完备度</span>
          <strong>{plan.completeness.strict_completeness_score}%</strong>
          <div className="completeness-bar">
            <div style={{ '--bar-scale': plan.completeness.strict_completeness_score / 100 } as React.CSSProperties} />
          </div>
        </div>
        <div>
          <span>语义推导后完备度</span>
          <strong>{plan.completeness.semantic_completeness_score}%</strong>
          <div className="completeness-bar semantic">
            <div style={{ '--bar-scale': plan.completeness.semantic_completeness_score / 100 } as React.CSSProperties} />
          </div>
        </div>
        <div>
          <span>预期审阅结论对比</span>
          <div className="predicted-badges">
            <DecisionBadge decision={plan.predicted_decisions.strict_rule_decision} />
            {plan.predicted_decisions.semantic_enriched_decision !== plan.predicted_decisions.strict_rule_decision && (
              <>
                <Icon name="arrow" size={13} />
                <DecisionBadge decision={plan.predicted_decisions.semantic_enriched_decision} />
              </>
            )}
          </div>
        </div>
      </div>

      {plan.completeness.semantic_inferred.length > 0 && (
        <div className="semantic-inference-box">
          <div className="semantic-box-header">
            <div>
              <strong>有来源证据的补齐建议（{plan.completeness.semantic_inferred.length} 项）</strong>
              <p>生成新版本后，可沿证据编号复核所用的历史记录。</p>
            </div>
            {showEnrichAction && (
              <button
                type="button"
                className="button primary"
                disabled={enrich.isPending}
                onClick={() => enrich.mutate()}
              >
                <Icon name="check" size={15} />
                {enrich.isPending ? '正在生成版本…' : `按证据生成 v${plan.case_version + 1}`}
              </button>
            )}
          </div>
          <ul className="semantic-inference-list">
            {plan.completeness.semantic_inferred.map(item => (
              <li key={item.fact_key}>
                <span className="pill soft">{item.fact_label}</span>
                <span>{item.reason}</span>
                <code>{item.source_evidence_id}</code>
              </li>
            ))}
          </ul>
          <InlineError error={enrich.error} />
        </div>
      )}

      {plan.completeness.post_inference_missing.length > 0 && (
        <p className="subtle-note">现有记录尚不足以确认{plan.completeness.post_inference_missing_labels.join('、')}，建议结合下方检查详情核对。</p>
      )}

      <details className="workspace-advanced">
        <summary>查看六步处理流程与各科室任务分工（{plan.selected_agents.length} 个参与科室）</summary>
        <div className="workflow-dag-grid" aria-label="自动化工作流六阶拓扑">
          {plan.workflow_stages.map(stage => (
            <div key={stage.stage_id} className={`workflow-dag-node status-${stage.status}`}>
              <div className="dag-node-top">
                <span className="dag-step-num">0{stage.step_number}</span>
                <strong>{stage.title}</strong>
                <span className="dag-status-tag">
                  {{ active: '已启用', recommended: '按需', skipped: '跳过' }[stage.status]}
                </span>
              </div>
              <p>{stage.description}</p>
            </div>
          ))}
        </div>

        <div className="specialist-task-cards">
          <h3>建议的科室分工（{plan.selected_agents.length} 个科室）</h3>
          <div className="specialist-task-grid">
            {plan.specialist_plan.map(spec => (
              <div key={spec.agent_id} className={`specialist-task-card ${spec.selected ? 'is-selected' : 'is-skipped'}`}>
                <div className="specialist-card-head">
                  <strong>{spec.agent_label}</strong>
                  <div className="badge-row">
                    {spec.utility_score !== undefined && (
                      <span className="pill outline">关联度 {spec.utility_score.toFixed(2)}</span>
                    )}
                    <span className={`pill ${spec.selected ? 'soft' : 'outline'}`}>{spec.routing_type}</span>
                  </div>
                </div>
                <p className="specialist-focus">{spec.focus}</p>
                <ul>
                  {spec.clinical_tasks.map((task, idx) => <li key={idx}>{task}</li>)}
                </ul>
              </div>
            ))}
          </div>
        </div>
      </details>
    </section>
  );
}

export function AblationExperimentMatrix({ matrix }: { matrix: AblationMatrix }) {
  return (
    <section className="panel workflow-card" aria-label="基线方法组与单因素消融实验矩阵">
      <div className="workspace-section-heading">
        <div>
          <h2>不同分析方案结论对照</h2>
          <p className="muted">对比 8 种规则方案在当前时间点给出的判断差异</p>
        </div>
        <span className="pill soft">按事件选科 {matrix.routed_total_calls} 次 vs 全员 {matrix.fixed_total_calls} 次（省 {matrix.call_saving_pct}%）</span>
      </div>

      <div className="workspace-table-scroll">
        <table className="workspace-table ablation-table">
          <thead>
            <tr>
              <th>分析方案</th>
              <th>参与角色</th>
              <th>调用 / 失败</th>
              <th>讨论轮次</th>
              <th>初步汇聚</th>
              <th>最终结论</th>
              <th>缺口 / 分歧</th>
              <th>主要特点</th>
            </tr>
          </thead>
          <tbody>
            {matrix.methods.map(row => (
              <tr key={row.method_id} className={row.method_id === 'B3' ? 'ablation-highlight-row' : ''}>
                <td>
                  <strong>{row.name}</strong>
                  <small>{row.category} · {row.routing_strategy}</small>
                </td>
                <td>{row.selected_agents.map(r => r === 'general_reviewer' ? '通用审阅者' : roleNames[r]).join('、')}</td>
                <td className="workspace-number"><strong>{row.agent_calls}</strong> / {row.failed_calls}</td>
                <td className="workspace-number">{row.discussion_rounds} 轮</td>
                <td>{row.pre_gate_decision ? <DecisionBadge decision={row.pre_gate_decision} /> : '无输出'}</td>
                <td>{row.final_decision ? <DecisionBadge decision={row.final_decision} /> : '无输出'}</td>
                <td className="workspace-number">{row.missing_count} 项缺口 / {row.unresolved_conflicts} 项冲突</td>
                <td className="ablation-finding-cell">{row.key_finding}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function LongitudinalDynamicsSection({ dynamics }: { dynamics: LongitudinalDynamics }) {
  return (
    <section className="panel workflow-card" aria-label="纵向全截点轨迹与调度对比">
      <div className="workspace-section-heading">
        <div>
          <h2>纵向全截点轨迹与自适应调度对比</h2>
          <p className="muted">
            首次可复核截点：{dynamics.first_ready_event_id ?? '尚无'} · 决策跃迁 {dynamics.transition_count} 次 · 震荡 {dynamics.decision_oscillation_count} 次 · 自适应风险增补 {dynamics.adaptive_risk_escalations} 处
          </p>
        </div>
        <span className="pill soft">
          累计调用：事件 {dynamics.cumulative_calls.event} / 自适应 {dynamics.cumulative_calls.adaptive} / 固定 {dynamics.cumulative_calls.fixed}（省 {dynamics.event_saving_vs_fixed_pct}%）
        </span>
      </div>
      <div className="workspace-table-scroll">
        <table className="workspace-table">
          <thead>
            <tr>
              <th>截点</th>
              <th>类型与日期</th>
              <th>事件路由</th>
              <th>自适应路由</th>
              <th>调用 (事件 / 自适应 / 固定)</th>
              <th>结论与影像间隔</th>
            </tr>
          </thead>
          <tbody>
            {dynamics.checkpoints.map(cp => (
              <tr key={cp.event_id}>
                <td><code>{cp.event_id}</code></td>
                <td>{eventNames[cp.event_type]}<small>{cp.occurred_at}</small></td>
                <td>{cp.event_selected_agents.map(r => roleNames[r]).join('、')}</td>
                <td>{cp.adaptive_selected_agents.map(r => roleNames[r]).join('、')}</td>
                <td className="workspace-number">{cp.event_calls} / {cp.adaptive_calls} / {cp.fixed_calls}</td>
                <td>
                  <DecisionBadge decision={cp.event_decision} />
                  <small>{cp.imaging_staleness_days === null ? '无前置影像' : `距前次影像 ${cp.imaging_staleness_days} 天`}</small>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function CaseWorkflowAndImagingSection({
  caseId,
  version,
  triggerEventId,
  isLatestVersion,
  onEnriched,
}: {
  caseId: string;
  version: number;
  triggerEventId: string;
  isLatestVersion: boolean;
  onEnriched?: (updated: ResearchCase) => void;
}) {
  const planQuery = useQuery({
    queryKey: ['research-workflow-plan', caseId, version, triggerEventId],
    queryFn: () => researchApi.workflowPlan(caseId, version, triggerEventId),
  });
  const imagingQuery = useQuery({
    queryKey: ['research-imaging', caseId, version, triggerEventId],
    queryFn: () => researchApi.imagingPipeline(caseId, version, triggerEventId),
  });
  const ablationQuery = useQuery({
    queryKey: ['research-ablation', caseId, version, triggerEventId],
    queryFn: () => researchApi.ablationMatrix(caseId, version, triggerEventId),
  });
  const dynamicsQuery = useQuery({
    queryKey: ['research-longitudinal-dynamics', caseId, version],
    queryFn: () => researchApi.longitudinalDynamics(caseId, version),
  });

  if (planQuery.isPending || imagingQuery.isPending || ablationQuery.isPending) {
    return <Loading />;
  }
  if (planQuery.isError || imagingQuery.isError || ablationQuery.isError) {
    return <InlineError error={planQuery.error || imagingQuery.error || ablationQuery.error} />;
  }

  return (
    <div className="workspace-column">
      <AutomatedWorkflowBlueprint
        plan={planQuery.data}
        isLatestVersion={isLatestVersion}
        onEnriched={onEnriched}
      />
      <MedicalImagingWorkbench imaging={imagingQuery.data} allowUpload={isLatestVersion} />
      {dynamicsQuery.data && (
        <details className="panel workspace-advanced">
          <summary>查看全病程各时间点分析轨迹对比（{dynamicsQuery.data.checkpoints.length} 个时间点）</summary>
          <LongitudinalDynamicsSection dynamics={dynamicsQuery.data} />
        </details>
      )}
      <details className="panel workspace-advanced">
        <summary>查看 8 种对照方案在当前时间点的结果差异</summary>
        <AblationExperimentMatrix matrix={ablationQuery.data} />
      </details>
    </div>
  );
}
