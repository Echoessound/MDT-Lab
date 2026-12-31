import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it } from 'vitest';
import contract from '../../tests/fixtures/research-contract.json';
import imported from '../../tests/fixtures/dataset-contract.json';
import { EvidenceButtons, EvidenceDialog } from './components';
import { checkedRunInput } from './run-input';
import { reportSchema, runSchema, type Evidence, type ResearchCase } from './schemas';

const run = runSchema.parse(contract.run);
const report = reportSchema.parse(contract.report);
const source = report.case_snapshot;
const ref = report.evidence_registry.find(row => row.evidence_id === 'E001:pathology_confirmed')!;
function dialog(evidence: Evidence, researchCase?: ResearchCase, inputError?: Error) {
  return renderToStaticMarkup(<EvidenceDialog evidence={evidence} researchCase={researchCase}
    inputError={inputError} onClose={() => {}} />);
}

describe('run evidence', () => {
  it('rejects records after the trigger, including later IDs on the same date', () => {
    const [first, trigger] = source.timeline;
    expect(checkedRunInput(source, run)).toBe(source);
    for (const extra of [
      { ...first, occurred_at: '2030-01-01' },
      { ...first, occurred_at: trigger.occurred_at, event_id: 'E003' },
      { ...trigger, occurred_at: first.occurred_at },
    ]) {
      expect(() => checkedRunInput({ ...source, timeline: [extra, trigger] }, run)).toThrow('冻结资料');
    }
  });

  it('shows the typed value and the selected trigger without claiming a missing field or a passed audit', () => {
    const html = dialog(ref, source);
    expect(html).toContain('病理学已确诊</strong> = 否');
    expect(html).toContain('pathology_confirmed = false');
    expect(html).toContain('截点 E002');
    expect(html).not.toMatch(/待补齐|证据门控已核验|未引用截点后未来信息/);
    const chips = renderToStaticMarkup(<EvidenceButtons evidence={report.evidence_registry} onSelect={() => {}} />);
    expect(chips).toContain('E001 · 影像资料齐备 = 否');
    expect(chips).toContain('E002 · 影像资料齐备 = 是');
  });

  it('withholds details when the input is pending, failed, or disagrees with the citation', () => {
    expect(dialog(ref)).toContain('正在核对冻结资料');
    expect(dialog(ref, source, new Error('核验失败'))).not.toContain(ref.evidence_id);
    for (const change of [
      { value: 0 }, { value: 'false' }, { value: null }, { evidence_id: 'E003:pathology_confirmed' },
      { event_id: 'E003' }, { dataset_version: 'other' }, { synthetic: false }, { source_record_id: 'other' },
    ]) {
      const html = dialog({ ...ref, ...change }, source);
      expect(html).toContain('与本次冻结资料不一致');
      expect(html).not.toContain('字段取值');
    }
  });

  it('checks imported record locations, source columns and artifact signatures', () => {
    const { case_snapshot, evidence_registry } = reportSchema.parse(imported.report);
    const item = evidence_registry[0];
    expect(dialog(item, case_snapshot)).toContain('源文件定位符');
    for (const key of ['source_field', 'source_record_locator', 'artifact_sha256']) {
      expect(dialog({ ...item, [key]: 'other' }, case_snapshot)).toContain('与本次冻结资料不一致');
    }
  });
});
