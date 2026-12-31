import { describe, expect, it } from 'vitest';
import contract from '../../tests/fixtures/dataset-contract.json';
import { checkedRunInput } from './run-input';
import { caseSchema, datasetCatalogSchema, importBatchSchema, importPreviewSchema, reportSchema, runSchema } from './schemas';

describe('external dataset API to agent workspace contract', () => {
  it('parses public and mixed cases without dropping provenance or related information', () => {
    const source = caseSchema.parse(contract.case);
    expect(source.case_kind).toBe('public_research');
    expect(source.unplaced_records).toHaveLength(2);
    expect(source.provenance[0].artifact_sha256).toBe(contract.preview.artifact_sha256);
    expect(source.timeline[0].source_fields.recorded_date).toBe('CT Date');
    expect(caseSchema.parse(contract.mixed).case_kind).toBe('mixed');
  });
  it('accepts actual preview, committed batch and persisted catalog output', () => {
    expect(importPreviewSchema.parse(contract.preview).case_count).toBe(1);
    expect(importBatchSchema.parse(contract.batch).imported_case_ids).toEqual([contract.case.case_id]);
    expect(datasetCatalogSchema.parse(contract.catalog).sources.map(item => item.source).sort()).toEqual([
      'msk_chord_zip', 'nlst_idc_zip', 'research_json', 'synthea_csv', 'tcga_cbioportal_tsv', 'tcia_nsclc_csv',
    ]);
  });
  it('accepts the frozen run input and rejects a full case, unplaced rows or a different binding', () => {
    const run = runSchema.parse(contract.run);
    const source = caseSchema.parse(contract.case);
    const input = reportSchema.parse(contract.report).case_snapshot;
    expect(checkedRunInput(input, run)).toBe(input);
    for (const item of [source, { ...input, unplaced_records: source.unplaced_records },
      { ...input, case_id: 'OTHER' }, { ...input, version: 2 }, { ...input, timeline: [] },
      { ...input, timeline: [...input.timeline, ...input.timeline] }]) {
      expect(() => checkedRunInput(item, run)).toThrow('冻结资料');
    }
    expect(() => checkedRunInput(input, { ...run, trigger_event_id: 'absent' })).toThrow('触发截点');
    expect(source.unplaced_records).toHaveLength(2);
  });
  it('carries frozen evidence from imported data through agents and reports', () => {
    const run = runSchema.parse(contract.run);
    const report = reportSchema.parse(contract.report);
    expect(run.agents.filter(agent => agent.status === 'completed')).toHaveLength(2);
    expect(report.case_snapshot.timeline).toHaveLength(1);
    expect(report.case_snapshot.unplaced_records).toEqual([]);
    expect(report.evidence_registry[0].source_record_locator).toContain('clinical.csv');
    expect(report.evidence_registry[0].artifact_sha256).toBe(contract.preview.artifact_sha256);
    expect(report.final_decision).toBe('NEED_MORE_INFORMATION');
  });
});
