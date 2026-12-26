import { z } from 'zod';

export const roleSchema = z.enum(['oncology', 'radiology', 'surgery', 'pathology']);
export const decisionSchema = z.enum(['READY_FOR_REVIEW', 'NEED_MORE_INFORMATION', 'DEFER_DECISION']);
export const eventTypeSchema = z.enum(['diagnosis', 'imaging', 'pathology', 'molecular_test', 'procedure', 'treatment', 'medication', 'toxicity', 'follow_up', 'progression', 'recurrence', 'observation']);
export const scalarSchema = z.union([z.string(), z.number(), z.boolean(), z.null()]);
export const factsSchema = z.record(z.string(), scalarSchema);
export const clinicalEventSchema = z.object({
  event_id: z.string(), occurred_at: z.string(), event_type: eventTypeSchema,
  title: z.string(), facts: factsSchema, source: z.string(), source_record_id: z.string().nullable(),
  synthetic_extension: z.boolean(), confidence: z.string(), introduced_in_version: z.number().int().default(1),
  original_timestamp: z.string().nullable().optional(), source_record_locator: z.string().nullable().optional(),
  source_fields: z.record(z.string(), z.string()).default({}), time_note: z.string().nullable().optional(),
});
export const caseSchema = z.object({
  case_id: z.string(), title: z.string(), disease: z.string(), case_kind: z.enum(['synthetic', 'public_research', 'mixed']).default('synthetic'),
  version: z.number().int().positive(), patient: z.object({ age: z.number(), sex: z.string() }),
  current_question: z.string().nullable(), timeline: z.array(clinicalEventSchema),
  provenance: z.array(z.object({ source_name: z.string(), source_url: z.string().nullable().optional().default(null), dataset_version: z.string(), license: z.string(), synthetic: z.boolean(),
    artifact_sha256: z.string().nullable().optional(), artifact_name: z.string().nullable().optional(),
    mapping_version: z.string().nullable().optional(), citation: z.string().nullable().optional() })),
  unplaced_records: z.array(z.object({ record_id: z.string(), title: z.string(), facts: factsSchema,
    source: z.string(), source_record_id: z.string(), source_record_locator: z.string(),
    source_fields: z.record(z.string(), z.string()), exclusion_reason: z.string() })).default([]),
  data_notes: z.array(z.string()).default([]),
});
export const caseIndexSchema = caseSchema.pick({ case_id: true, title: true, disease: true, case_kind: true, version: true }).extend({
  sources: z.array(z.string()), event_count: z.number().int(), last_date: z.string(),
});
export type CaseIndexItem = z.infer<typeof caseIndexSchema>;
export const evidenceSchema = z.object({
  evidence_id: z.string(), event_id: z.string(), fact_key: z.string(), value: scalarSchema,
  source_name: z.string(), source_record_id: z.string().nullable(), dataset_version: z.string(),
  synthetic: z.boolean(), quote_or_fact: z.string(),
  artifact_sha256: z.string().nullable().optional(), source_record_locator: z.string().nullable().optional(),
  source_field: z.string().nullable().optional(),
});
export const opinionSchema = z.object({
  opinion_id: z.string(), agent_id: roleSchema, decision: decisionSchema, summary: z.string(),
  evidence_ids: z.array(z.string()), evidence_refs: z.array(evidenceSchema),
  claims: z.array(z.object({ fact_key: z.string(), value: scalarSchema, evidence_id: z.string() })),
  missing_information: z.array(z.string()), confidence: z.enum(['low', 'medium', 'high']),
  model_info: z.object({
    provider: z.string(), model: z.string(), prompt_version: z.string(), attempts: z.number().int(),
    prompt_tokens: z.number().nullable().default(null), completion_tokens: z.number().nullable().default(null),
  }),
});
export const routingSchema = z.object({
  strategy_version: z.string(), trigger_event_id: z.string(), selected_agents: z.array(roleSchema), skipped_agents: z.array(roleSchema),
  reasons: z.array(z.object({ agent_id: roleSchema, rule_id: z.string(), description: z.string() })),
});
export const conflictSchema = z.object({ conflict_id: z.string(), dimension: z.string(), agent_ids: z.array(roleSchema), description: z.string(), evidence_ids: z.array(z.string()) });
export const safetySchema = z.object({
  decision: decisionSchema, status: z.enum(['passed', 'needs_information', 'blocked']),
  checks: z.array(z.object({ code: z.string(), status: z.enum(['passed', 'warning', 'blocked']), message: z.string(), evidence_ids: z.array(z.string()) })),
  missing_information: z.array(z.string()), warnings: z.array(z.string()),
});
export const metricsSchema = z.object({ agent_calls: z.number(), llm_calls: z.number(), tool_calls: z.number(), retry_count: z.number(), prompt_tokens: z.number().nullable(), completion_tokens: z.number().nullable(), elapsed_ms: z.number() });
export const modeSchema = z.enum(['mock', 'llm']);
export const scenarioSchema = z.enum(['standard', 'partial_failure', 'persistent_disagreement', 'invalid_evidence']);
export const routingModeSchema = z.enum(['event', 'fixed', 'adaptive']);
export const runRequestSchema = z.object({ case_id: z.string(), case_version: z.number().int(), trigger_event_id: z.string(), mode: modeSchema, mock_scenario: scenarioSchema, routing_mode: routingModeSchema });
const profileReference = { profile_id: z.string().nullish(), profile_name: z.string().nullish() };
export const modelSnapshotSchema = z.object({ ...profileReference, agent_id: roleSchema, configuration_source: z.enum(['agent', 'default']), provider: z.string(), base_url: z.string(), model: z.string(), timeout_seconds: z.number(), temperature: z.number(), max_output_tokens: z.number() });
export const runSchema = z.object({
  run_id: z.string(), case_id: z.string(), case_version: z.number().int(), trigger_event_id: z.string(), mode: modeSchema,
  mock_scenario: scenarioSchema, routing_mode: routingModeSchema, status: z.string(), stage: z.string(),
  created_at: z.string(), updated_at: z.string(), last_seq: z.number().int().nonnegative(), routing: routingSchema.nullable(),
  agents: z.array(z.object({ agent_id: roleSchema, status: z.enum(['idle', 'queued', 'running', 'completed', 'failed', 'skipped']), opinion: opinionSchema.nullable(), previous_opinion: opinionSchema.nullable(), error: z.string().nullable() })),
  conflicts: z.array(conflictSchema), safety: safetySchema.nullable(), report_ready: z.boolean(), cancel_requested: z.boolean(),
  completed_nodes: z.array(z.string()), running_nodes: z.array(z.string()), pending_nodes: z.array(z.string()), metrics: metricsSchema, error: z.string().nullable(),
  model_configuration: z.array(modelSnapshotSchema).default([]),
});
export const auditEventSchema = z.object({ event_id: z.string(), run_id: z.string(), seq: z.number().int().positive(), timestamp: z.string(), type: z.string(), stage: z.string(), agent_id: z.string().nullable(), payload: z.record(z.string(), z.unknown()) });
export const auditPageSchema = z.object({ events: z.array(auditEventSchema), next_seq: z.number().int().nonnegative() });
export const reportSchema = z.object({
  run_id: z.string(), case_id: z.string(), case_version: z.number().int(), trigger_event_id: z.string(), mode: modeSchema, mock_scenario: scenarioSchema, routing_mode: routingModeSchema,
  case_snapshot: caseSchema, routing: routingSchema, evidence_registry: z.array(evidenceSchema), initial_opinions: z.array(opinionSchema), final_opinions: z.array(opinionSchema),
  conflicts: z.array(conflictSchema), unresolved_conflicts: z.array(conflictSchema),
  discussion_records: z.array(z.object({ agent_id: roleSchema, before: opinionSchema, after: opinionSchema.nullable(), changed: z.boolean() })), discussion_rounds: z.number().int(),
  safety: safetySchema, final_decision: decisionSchema, status: z.string(), metrics: metricsSchema, disclaimer: z.string(),
  model_configuration: z.array(modelSnapshotSchema).default([]),
});
export const modelStatusSchema = z.object({
  ...profileReference,
  provider: z.string(), base_url: z.string(), model: z.string(), has_api_key: z.boolean(),
  configured: z.boolean().optional(), timeout_seconds: z.number(), temperature: z.number(), max_output_tokens: z.number(),
});
export const modelProfileSchema = modelStatusSchema.omit({ profile_name: true }).extend({
  profile_id: z.string().min(1), name: z.string().min(1),
});
export type ModelProfile = z.infer<typeof modelProfileSchema>;
export const modelTestSchema = z.object({ ok: z.boolean(), message: z.string(), model: z.string().optional() });
export const agentModelSchema = modelStatusSchema.extend({ agent_id: roleSchema, configuration_source: z.enum(['agent', 'default', 'unconfigured']), overridden: z.boolean(), configured: z.boolean() });
export const storageSchema = z.object({ backend: z.enum(['mongodb', 'sqlite']), database: z.string(), status: z.literal('connected'), connected: z.literal(true), transactions: z.boolean(), schema_version: z.number() });
export type AgentModelStatus = z.infer<typeof agentModelSchema>;

export type ResearchCase = z.infer<typeof caseSchema>;
export type ClinicalEvent = z.infer<typeof clinicalEventSchema>;
export type EventType = z.infer<typeof eventTypeSchema>;
export type Evidence = z.infer<typeof evidenceSchema>;
export type Opinion = z.infer<typeof opinionSchema>;
export type Routing = z.infer<typeof routingSchema>;
export type Safety = z.infer<typeof safetySchema>;
export type Run = z.infer<typeof runSchema>;
export type RunRequest = z.infer<typeof runRequestSchema>;
export type AuditEvent = z.infer<typeof auditEventSchema>;
export type Report = z.infer<typeof reportSchema>;
export type Role = z.infer<typeof roleSchema>;
export type Metrics = z.infer<typeof metricsSchema>;
export type ModelStatus = z.infer<typeof modelStatusSchema>;

export const datasetSourceSchema = z.object({
  source: z.string(), name: z.string(), format: z.string(), filename: z.string(), synthetic: z.boolean().nullable(),
  source_url: z.string().nullable(), download_url: z.string().nullable(), license: z.string(), citation: z.string(), description: z.string(),
});
export const importSummarySchema = z.object({
  batch_id: z.string(), source: z.string(), source_name: z.string(), artifact_sha256: z.string(), artifact_name: z.string(),
  byte_count: z.number(), mapping_version: z.string(), requested_limit: z.number(), case_count: z.number(), event_count: z.number(),
  unplaced_count: z.number(), table_counts: z.record(z.string(), z.number()),
  warnings: z.array(z.object({ message: z.string(), count: z.number() })),
  rejected: z.array(z.object({ case_id: z.string(), reason: z.string() })), rejected_count: z.number(),
  cases: z.array(z.object({ case_id: z.string(), title: z.string(), case_kind: caseSchema.shape.case_kind, event_count: z.number(), unplaced_count: z.number() })),
});
export const importPreviewSchema = importSummarySchema.extend({ preview_id: z.string(), expires_at: z.string() });
export const importBatchSchema = importSummarySchema.extend({ created_at: z.string(), imported_case_ids: z.array(z.string()), skipped_case_ids: z.array(z.string()), already_imported: z.boolean() });
export const datasetCatalogSchema = z.object({ sources: z.array(datasetSourceSchema), max_upload_bytes: z.number(), batches: z.array(importBatchSchema) });
export type ImportPreview = z.infer<typeof importPreviewSchema>;
export type ImportBatch = z.infer<typeof importBatchSchema>;

export const semanticCompletenessSchema = z.object({
  trigger_event_id: z.string(),
  trigger_event_type: eventTypeSchema,
  required_fields: z.array(z.object({
    fact_key: z.string(),
    fact_label: z.string(),
    strict_satisfied: z.boolean(),
    semantic_satisfied: z.boolean(),
  })),
  strict_missing: z.array(z.string()),
  strict_missing_labels: z.array(z.string()),
  semantic_inferred: z.array(z.object({
    fact_key: z.string(),
    fact_label: z.string(),
    inferred_value: scalarSchema,
    source_event_id: z.string(),
    source_evidence_id: z.string(),
    rule_id: z.string(),
    confidence: z.string(),
    reason: z.string(),
  })),
  post_inference_missing: z.array(z.string()),
  post_inference_missing_labels: z.array(z.string()),
  strict_completeness_score: z.number(),
  semantic_completeness_score: z.number(),
  can_auto_enrich: z.boolean(),
  recommended_facts: factsSchema,
});

const imagingRecordStatus = z.enum(['documented', 'incomplete', 'conflict']);
const overallImagingRecordStatus = z.enum(['documented', 'incomplete', 'conflict', 'no_studies']);

export const workflowPlanSchema = z.object({
  workflow_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  trigger_event_title: z.string(),
  trigger_event_type: eventTypeSchema,
  strategy_version: z.string(),
  clinical_phase: z.string(),
  complexity_level: z.enum(['standard', 'elevated', 'high_risk']),
  complexity_label: z.string(),
  visible_event_count: z.number().int(),
  excluded_future_event_count: z.number().int(),
  unplaced_record_count: z.number().int(),
  source_conflict_count: z.number().int(),
  selected_agents: z.array(roleSchema),
  specialist_plan: z.array(z.object({
    agent_id: roleSchema,
    agent_label: z.string(),
    selected: z.boolean(),
    routing_type: z.string(),
    focus: z.string(),
    clinical_tasks: z.array(z.string()),
    utility_score: z.number().optional(),
    utility_signals: z.array(z.string()).optional(),
  })),
  workflow_stages: z.array(z.object({
    stage_id: z.string(),
    step_number: z.number().int(),
    title: z.string(),
    category: z.string(),
    status: z.enum(['active', 'recommended', 'skipped']),
    automated_operator: z.string(),
    description: z.string(),
  })),
  completeness: semanticCompletenessSchema,
  imaging_summary: z.object({
    study_count: z.number().int(),
    overall_qc_status: z.literal('not_assessed'),
    overall_record_status: overallImagingRecordStatus,
  }),
  predicted_decisions: z.object({
    strict_rule_decision: decisionSchema,
    semantic_enriched_decision: decisionSchema,
  }),
});

export const imagingStudySchema = z.object({
  study_id: z.string(),
  event_id: z.string(),
  occurred_at: z.string(),
  title: z.string(),
  modality: z.string().nullable(),
  anatomical_site: z.string().nullable(),
  source_name: z.string(),
  dataset_version: z.string(),
  synthetic: z.boolean(),
  source_record_id: z.string().nullable(),
  source_record_locator: z.string().nullable(),
  artifact_sha256: z.string().nullable(),
  record_status: imagingRecordStatus,
  conflict_evidence_ids: z.array(z.string()),
  record_fields: z.array(z.object({
    fact_key: z.string(), value: scalarSchema, evidence_id: z.string(), source_field: z.string().nullable(),
  })),
  qc_status: z.literal('not_assessed'),
  qc_score: z.null(),
  dicom_metadata: z.null(),
  radiomics: z.null(),
  svg_slice: z.null(),
});

export const imagingPipelineSchema = z.object({
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  pipeline_version: z.string(),
  study_count: z.number().int(),
  input_kind: z.literal('event_metadata'),
  overall_qc_status: z.literal('not_assessed'),
  overall_record_status: overallImagingRecordStatus,
  studies: z.array(imagingStudySchema),
});

export const ablationMatrixSchema = z.object({
  protocol_version: z.string(),
  execution_mode: z.literal('mock'),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  visible_events: z.number().int(),
  call_saving_pct: z.number(),
  fixed_total_calls: z.number().int(),
  routed_total_calls: z.number().int(),
  methods: z.array(z.object({
    method_id: z.string(),
    trajectory_id: z.string(),
    input_case_version: z.number().int().positive(),
    input_trigger_event_id: z.string(),
    visible_events: z.number().int().positive(),
    name: z.string(),
    category: z.string(),
    routing_strategy: z.string(),
    selected_agents: z.array(z.union([roleSchema, z.literal('general_reviewer')])),
    agent_calls: z.number().int(),
    discussion_rounds: z.number().int(),
    valid_opinions: z.number().int().nonnegative(),
    failed_calls: z.number().int().nonnegative(),
    gate_applied: z.boolean(),
    pre_gate_decision: decisionSchema.nullable(),
    final_decision: decisionSchema.nullable(),
    missing_count: z.number().int(),
    unresolved_conflicts: z.number().int(),
    key_finding: z.string(),
  })),
});

export type WorkflowPlan = z.infer<typeof workflowPlanSchema>;
export type ImagingStudy = z.infer<typeof imagingStudySchema>;
export type ImagingPipeline = z.infer<typeof imagingPipelineSchema>;
export type AblationMatrix = z.infer<typeof ablationMatrixSchema>;

export const attachmentSchema = z.object({
  attachment_id: z.string(),
  case_id: z.string(),
  event_id: z.string(),
  filename: z.string(),
  mime_type: z.string(),
  kind: z.enum(['image', 'dicom', 'pdf']),
  byte_count: z.number().int(),
  sha256: z.string(),
  uploaded_at: z.string(),
  metadata: z.record(z.string(), z.unknown()),
});

export const dataCapabilitySchema = z.object({
  modality_id: z.string(),
  title: z.string(),
  formats: z.array(z.string()),
  processing: z.string(),
  temporal_guard: z.string(),
  status: z.string(),
});

export const annotationSchema = z.object({
  scenario_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int().positive(),
  trigger_event_id: z.string(),
  annotator_id: z.string(),
  required_agents: z.array(roleSchema),
  expected_decision: decisionSchema,
  missing_fields: z.array(z.string()),
  input_sha256: z.string().regex(/^[a-f0-9]{64}$/).nullish(),
  evidence_ids: z.array(z.string()).default([]),
  expected_conflicts: z.array(z.string()).nullable().optional(),
  rationale: z.string(),
  updated_at: z.string(),
});

export const annotationTaskSchema = z.object({
  scenario_id: z.string(), case_id: z.string(), case_version: z.number().int().positive(),
  trigger_event_id: z.string(), annotated: z.boolean(),
});
export const blindMaterialSchema = z.object({
  scenario_id: z.string(), input_sha256: z.string().regex(/^[a-f0-9]{64}$/),
  events: z.array(clinicalEventSchema.pick({
    event_id: true, occurred_at: true, event_type: true, title: true, facts: true,
  })).min(1),
});
export type AnnotationTask = z.infer<typeof annotationTaskSchema>;
export type BlindMaterial = z.infer<typeof blindMaterialSchema>;

export const evaluationMethodSchema = z.object({
  method_id: z.string(),
  name: z.string(),
  category: z.string(),
  routing_strategy: z.string(),
  scenario_count: z.number().int(),
  total_calls: z.number().int(),
  avg_calls: z.number(),
  avg_discussion_rounds: z.number(),
  call_saving_vs_fixed_pct: z.number(),
  decisions: z.record(z.string(), z.number().int()),
  gate_interceptions: z.number().int(),
  annotated_count: z.number().int(),
  specialist_recall: z.number().nullable(),
  avg_irrelevant_agents: z.number().nullable().optional(),
  false_pass_rate: z.number().nullable(),
  false_pass_count: z.number().int(),
  false_pass_denominator: z.number().int(),
  evaluable_false_pass_rate: z.number().nullable().optional(),
  over_deferral_rate: z.number().nullable(),
  over_deferral_count: z.number().int(),
  over_deferral_denominator: z.number().int(),
  accuracy: z.number().nullable(),
  macro_f1: z.number().nullable().optional(),
  confusion_matrix: z.record(z.string(), z.record(z.string(), z.number().int())).nullable().optional(),
  missing_field_precision: z.number().nullable().optional(),
  missing_field_recall: z.number().nullable().optional(),
  missing_field_f1: z.number().nullable().optional(),
  no_output_count: z.number().int().optional(),
  no_output_rate: z.number().nullable().optional(),
  conflict_fact_f1: z.number().nullable().optional(),
  conflict_pair_f1: z.number().nullable().optional(),
  conflict_resolution_rate: z.number().nullable().optional(),
  key_evidence_recall: z.number().nullable().optional(),
});

export const libraryEvaluationSchema = z.object({
  protocol_version: z.string(),
  execution_mode: z.literal('mock'),
  trigger_scope: z.enum(['all', 'latest']),
  family_count: z.number().int(),
  scenario_count: z.number().int(),
  annotated_scenario_count: z.number().int(),
  memory_impact_scenarios: z.number().int().nullable(),
  methods: z.array(evaluationMethodSchema),
  stratified_evaluation: z.record(z.string(), z.array(z.object({
    stratum: z.string(),
    scenario_count: z.number().int(),
    family_count: z.number().int(),
    annotated_scenario_count: z.number().int(),
    methods: z.array(evaluationMethodSchema),
  }))).optional(),
  stratified_latex_tables: z.record(z.string(), z.string()).optional(),
  scenarios: z.array(z.object({
    scenario_id: z.string(),
    case_family_id: z.string(),
    case_id: z.string(),
    case_version: z.number().int(),
    case_title: z.string(),
    trigger_event_id: z.string(),
    trigger_event_title: z.string(),
    trigger_event_type: eventTypeSchema,
    occurred_at: z.string(),
    visible_events: z.number().int(),
    annotated: z.boolean(),
    memory_impacted: z.boolean().optional().default(false),
    b3_decision: decisionSchema.nullable(),
    b3_calls: z.number().int(),
    fixed_calls: z.number().int(),
  })),
  paired_statistics: z.object({
    bootstrap_resamples: z.number().int(),
    bootstrap_seed: z.number().int(),
    cluster_unit: z.string(),
    family_count: z.number().int(),
    sample_size_note: z.string(),
    contrasts: z.array(z.object({
      contrast_id: z.string(),
      label: z.string(),
      metric_name: z.string(),
      point_estimate: z.number().nullable(),
      ci_low: z.number().nullable(),
      ci_high: z.number().nullable(),
      unit: z.string(),
      discordant_scenarios: z.number().int(),
      total_scenarios: z.number().int(),
      eligible_scenarios: z.number().int(),
      eligible_family_count: z.number().int(),
      metric_numerator: z.number(),
      metric_denominator: z.number(),
      mcnemar_status: z.enum(['ok', 'no_annotations', 'repeated_family', 'not_applicable']),
      annotated_pairs: z.number().int(),
      b3_only_correct: z.number().int(),
      comparator_only_correct: z.number().int(),
      mcnemar_exact_p: z.number().nullable(),
      interpretation: z.string(),
    })),
  }).optional(),
  error_analysis: z.array(z.object({
    scenario_id: z.string(),
    case_family_id: z.string(),
    trigger_event_type: eventTypeSchema,
    method_id: z.string(),
    error_types: z.array(z.string()),
    expected_decision: decisionSchema,
    predicted_decision: decisionSchema.nullable(),
    required_agents: z.array(z.string()),
    selected_agents: z.array(z.string()),
    missed_agents: z.array(z.string()),
    missing_count: z.number().int(),
    unresolved_conflicts: z.number().int(),
    root_cause_hint: z.string(),
  })).optional().default([]),
  error_analysis_csv: z.string().optional().default(''),
  latex_table: z.string(),
  scores_csv: z.string(),
});

export const reviewPanelTaskSchema = z.object({
  scenario_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  submission_count: z.number().int(),
  own_submitted: z.boolean(),
  adjudicated: z.boolean(),
  disputed: z.boolean().optional(),
  resolved: z.boolean().optional(),
});

export const multiRaterSubmissionSchema = z.object({
  scenario_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  annotator_id: z.string(),
  protocol_version: z.string(),
  required_agents: z.array(roleSchema),
  expected_decision: decisionSchema,
  input_sha256: z.string().regex(/^[a-f0-9]{64}$/).nullable().optional(),
  evidence_ids: z.array(z.string()).default([]),
  missing_fields: z.array(z.string()).default([]),
  expected_conflicts: z.array(z.string()).optional(),
  rationale: z.string(),
  created_at: z.string(),
  updated_at: z.string(),
});

export const adjudicationSchema = z.object({
  scenario_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  adjudicator_id: z.string(),
  submissions_sha256: z.string().regex(/^[a-f0-9]{64}$/).optional(),
  protocol_version: z.string(),
  required_agents: z.array(roleSchema),
  expected_decision: decisionSchema,
  input_sha256: z.string().regex(/^[a-f0-9]{64}$/).nullable().optional(),
  evidence_ids: z.array(z.string()).default([]),
  missing_fields: z.array(z.string()).default([]),
  expected_conflicts: z.array(z.string()).optional(),
  adjudication_rationale: z.string(),
  resolved_from_annotators: z.array(z.string()),
  source_disagreement_types: z.array(z.string()),
  created_at: z.string(),
  updated_at: z.string(),
});

const kappaStatsSchema = z.object({
  pair_count: z.number().int(),
  raw_agreement: z.number().nullable(),
  expected_agreement: z.number().nullable(),
  cohens_kappa: z.number().nullable(),
});

export const agreementReportSchema = z.object({
  protocol_version: z.string(),
  scenarios_with_submissions: z.number().int(),
  multi_rated_scenarios: z.number().int(),
  disputed_count: z.number().int(),
  adjudicated_count: z.number().int(),
  unadjudicated_disputes: z.number().int(),
  annotator_counts: z.record(z.string(), z.number().int()),
  rater_pair_agreement: z.array(z.object({
    annotators: z.tuple([z.string(), z.string()]),
    decision_agreement: kappaStatsSchema,
    per_role: z.record(z.string(), kappaStatsSchema),
  })).default([]),
  decision_agreement: kappaStatsSchema.extend({
    confusion_matrix: z.record(z.string(), z.record(z.string(), z.number().int())),
  }),
  specialist_agreement: z.object({
    pair_count: z.number().int(),
    mean_jaccard: z.number().nullable(),
    exact_set_agreement: z.number().nullable(),
    per_role: z.record(z.string(), kappaStatsSchema),
  }),
  evidence_mean_jaccard: z.number().nullable(),
  missing_fields_mean_jaccard: z.number().nullable(),
  disputed_scenarios: z.array(z.object({
    scenario_id: z.string(),
    case_id: z.string(),
    case_version: z.number().int(),
    trigger_event_id: z.string(),
    annotators: z.array(z.string()),
    disagreement_types: z.array(z.string()),
    adjudicated: z.boolean(),
    submissions_sha256: z.string().regex(/^[a-f0-9]{64}$/).optional(),
    submissions: z.array(multiRaterSubmissionSchema),
    adjudication: adjudicationSchema.nullable().optional(),
  })),
  summary_note: z.string(),
});

export const temporalAuditSchema = z.object({
  audit_version: z.string(),
  passed: z.boolean(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  cutoff_date: z.string(),
  original_event_count: z.number().int(),
  allowed_event_count: z.number().int(),
  excluded_future_event_count: z.number().int(),
  original_unplaced_count: z.number().int(),
  audited_evidence_count: z.number().int(),
  audited_opinion_citations: z.number().int(),
  audited_claims: z.number().int(),
  same_day_events_on_cutoff: z.array(z.string()),
  future_dates_in_question: z.array(z.string()),
  leaked_count: z.number().int(),
  leaked_items: z.array(z.object({
    check_code: z.string(),
    location: z.string(),
    item_id: z.string(),
    detail: z.string(),
  })),
  checks: z.array(z.object({
    code: z.string(),
    status: z.enum(['passed', 'warning', 'failed']),
    message: z.string(),
  })),
});

export const consensusMetricsSchema = z.object({
  run_id: z.string(),
  case_id: z.string(),
  case_version: z.number().int(),
  trigger_event_id: z.string(),
  routing_mode: routingModeSchema,
  fact_selection_scope: z.literal('current_effective').optional(),
  current_effective_evidence_count: z.number().int().nonnegative().optional(),
  initial_entropy: z.number(),
  final_entropy: z.number(),
  entropy_reduction: z.number(),
  opinions_revised_count: z.number().int(),
  converged: z.boolean().nullable(),
  coverage_ratio: z.number(),
  evidence_jaccard_mean: z.number().nullable(),
  evidence_pair_count: z.number().int().nonnegative().optional(),
  claim_agreement_rate: z.number().nullable(),
  comparable_claim_pairs: z.number().int().nonnegative().optional(),
  matched_claim_pairs: z.number().int().nonnegative().optional(),
  unique_cited_evidence_count: z.number().int(),
  unique_current_cited_evidence_count: z.number().int().nonnegative().optional(),
  evidence_utilization_rate: z.number(),
  historical_trajectory_evidence_jaccard_mean: z.number().nullable().optional(),
  historical_trajectory_evidence_pair_count: z.number().int().nonnegative().optional(),
  historical_trajectory_claim_agreement_rate: z.number().nullable().optional(),
  historical_trajectory_comparable_claim_pairs: z.number().int().nonnegative().optional(),
  historical_trajectory_matched_claim_pairs: z.number().int().nonnegative().optional(),
  consensus_score: z.number(),
  safety_veto_applied: z.boolean(),
  final_decision: decisionSchema,
});

export const longitudinalDynamicsSchema = z.object({
  case_id: z.string(),
  case_version: z.number().int(),
  checkpoint_count: z.number().int(),
  first_ready_event_id: z.string().nullable(),
  transition_count: z.number().int(),
  decision_oscillation_count: z.number().int(),
  cumulative_calls: z.object({
    event: z.number().int(),
    adaptive: z.number().int(),
    fixed: z.number().int(),
  }),
  event_saving_vs_fixed_pct: z.number(),
  adaptive_saving_vs_fixed_pct: z.number(),
  adaptive_risk_escalations: z.number().int(),
  checkpoints: z.array(z.object({
    event_id: z.string(),
    occurred_at: z.string(),
    event_type: eventTypeSchema,
    title: z.string(),
    event_selected_agents: z.array(roleSchema),
    adaptive_selected_agents: z.array(roleSchema),
    event_calls: z.number().int(),
    adaptive_calls: z.number().int(),
    fixed_calls: z.number().int(),
    missing_count: z.number().int(),
    source_conflict_count: z.number().int(),
    event_decision: decisionSchema,
    adaptive_decision: decisionSchema,
    imaging_staleness_days: z.number().int().nullable(),
  })),
});

export const orchestrationToolsetSchema = z.object({
  id: z.string(),
  label: z.string(),
  description: z.string(),
});

export const customAgentSchema = z.object({
  id: z.string(),
  name: z.string(),
  role_tag: z.string(),
  description: z.string(),
  system_prompt: z.string(),
  toolset: z.enum(['none', 'timeline_readonly', 'evidence_readonly']),
  model_profile_id: z.string().nullable(),
  output_contract: z.enum(['mdt_opinion', 'artifact_freeform']),
  seed_key: z.string().nullable(),
  created_at: z.string(),
  updated_at: z.string(),
});

export const orchestrationNodeSchema = z.object({
  id: z.string().optional(),
  key: z.string(),
  label: z.string(),
  agent_id: z.string(),
  prompt_template: z.string(),
  requires_approval: z.boolean(),
  position: z.object({ x: z.number(), y: z.number() }),
});

export const orchestrationEdgeSchema = z.object({
  id: z.string().optional(),
  source: z.string(),
  target: z.string(),
  condition: z.string().default('always'),
});

export const workflowTemplateSummarySchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string(),
  seed_key: z.string().nullable(),
  node_count: z.number().int(),
  created_at: z.string(),
  updated_at: z.string(),
});

export const workflowTemplateDetailSchema = z.object({
  id: z.string(),
  name: z.string(),
  description: z.string(),
  seed_key: z.string().nullable(),
  nodes: z.array(orchestrationNodeSchema),
  edges: z.array(orchestrationEdgeSchema),
  created_at: z.string(),
  updated_at: z.string(),
});

export const orchestrationArtifactSchema = z.object({
  id: z.string(),
  run_id: z.string().nullable(),
  node_key: z.string().nullable(),
  name: z.string(),
  kind: z.enum(['markdown', 'json', 'code', 'table']),
  content: z.string(),
  created_at: z.string(),
});

export const orchestrationToolLogSchema = z.object({
  tool: z.string(),
  status: z.string(),
  summary: z.string(),
});

export const orchestrationRunNodeSchema = z.object({
  id: z.string(),
  run_id: z.string(),
  node_key: z.string(),
  label: z.string(),
  agent_id: z.string(),
  agent_name: z.string(),
  status: z.string(),
  prompt_rendered: z.string().nullable(),
  reasoning_text: z.string().nullable(),
  tool_logs: z.array(orchestrationToolLogSchema),
  output_text: z.string().nullable(),
  error: z.string().nullable(),
  started_at: z.string().nullable(),
  finished_at: z.string().nullable(),
});

export const orchestrationRunSchema = z.object({
  id: z.string(),
  kind: z.string(),
  template_id: z.string().nullable(),
  template_name: z.string(),
  case_id: z.string().nullable(),
  case_version: z.number().int().nullable(),
  trigger_event_id: z.string().nullable(),
  mode: z.enum(['mock', 'llm']),
  status: z.string(),
  template_snapshot: z.object({
    id: z.string().optional(),
    name: z.string().optional(),
    nodes: z.array(orchestrationNodeSchema),
    edges: z.array(orchestrationEdgeSchema),
  }),
  input_text: z.string(),
  output: z.record(z.string(), z.unknown()).nullable(),
  error: z.string().nullable(),
  started_at: z.string(),
  finished_at: z.string().nullable(),
  created_at: z.string(),
  nodes: z.array(orchestrationRunNodeSchema),
  artifacts: z.array(orchestrationArtifactSchema),
});

export const agentTrialResultSchema = z.object({
  agent_id: z.string(),
  agent_name: z.string(),
  mode: z.enum(['mock', 'llm']),
  case_id: z.string().nullable(),
  trigger_event_id: z.string().nullable(),
  prompt_rendered: z.string(),
  reasoning_text: z.string(),
  tool_logs: z.array(orchestrationToolLogSchema),
  output_text: z.string(),
  parsed_artifact: z.object({
    kind: z.enum(['markdown', 'json', 'code', 'table']),
    name: z.string(),
    content: z.string(),
  }).nullable(),
});

export type CaseAttachment = z.infer<typeof attachmentSchema>;
export type DataCapability = z.infer<typeof dataCapabilitySchema>;
export type BlindAnnotation = z.infer<typeof annotationSchema>;
export type LibraryEvaluation = z.infer<typeof libraryEvaluationSchema>;
export type ReviewPanelTask = z.infer<typeof reviewPanelTaskSchema>;
export type MultiRaterSubmission = z.infer<typeof multiRaterSubmissionSchema>;
export type AdjudicationRecord = z.infer<typeof adjudicationSchema>;
export type AgreementReport = z.infer<typeof agreementReportSchema>;
export type TemporalAudit = z.infer<typeof temporalAuditSchema>;
export type ConsensusMetrics = z.infer<typeof consensusMetricsSchema>;
export type LongitudinalDynamics = z.infer<typeof longitudinalDynamicsSchema>;
export type CustomAgent = z.infer<typeof customAgentSchema>;
export type OrchestrationNode = z.infer<typeof orchestrationNodeSchema>;
export type OrchestrationEdge = z.infer<typeof orchestrationEdgeSchema>;
export type WorkflowTemplateSummary = z.infer<typeof workflowTemplateSummarySchema>;
export type WorkflowTemplateDetail = z.infer<typeof workflowTemplateDetailSchema>;
export type OrchestrationRun = z.infer<typeof orchestrationRunSchema>;
export type OrchestrationRunNode = z.infer<typeof orchestrationRunNodeSchema>;
export type OrchestrationArtifact = z.infer<typeof orchestrationArtifactSchema>;
export type AgentTrialResult = z.infer<typeof agentTrialResultSchema>;
