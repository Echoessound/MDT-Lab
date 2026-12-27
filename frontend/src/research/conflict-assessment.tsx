import { useState } from 'react';
import { factKeyLabel } from './zh-dict';

export type ConflictMode = 'unassessed' | 'none' | 'present';

export function initialConflictState(values: string[] | null | undefined): { mode: ConflictMode; text: string } {
  if (values === undefined || values === null) return { mode: 'unassessed', text: '' };
  if (values.length === 0) return { mode: 'none', text: '' };
  return { mode: 'present', text: values.join('\n') };
}

export function serializeConflictState(mode: ConflictMode, text: string): string[] | undefined {
  if (mode === 'unassessed') return undefined;
  if (mode === 'none') return [];
  return [...new Set(text.split(/\r?\n/).map(item => item.trim()).filter(Boolean))];
}

export function ConflictAssessmentControl({
  mode,
  text,
  disabled,
  availableEvidenceIds = [],
  required = false,
  onModeChange,
  onTextChange,
}: {
  mode: ConflictMode;
  text: string;
  disabled?: boolean;
  availableEvidenceIds?: string[];
  required?: boolean;
  onModeChange: (next: ConflictMode) => void;
  onTextChange: (next: string) => void;
}) {
  const [pairA, setPairA] = useState('');
  const [pairB, setPairB] = useState('');

  const appendEntry = (entry: string) => {
    const current = serializeConflictState('present', text) ?? [];
    if (!current.includes(entry)) {
      onTextChange([...current, entry].join('\n'));
    }
  };

  return (
    <fieldset className="blind-roles">
      <legend>
        资料之间是否存在矛盾？
        {required && mode === 'unassessed' && <span className="pill status-warning">请选择是否存在矛盾</span>}
      </legend>
      <div className="scenario-filter-bar" role="group" aria-label="资料矛盾判断">
        {([
          ['unassessed', '暂不判断'],
          ['none', '确认无矛盾'],
          ['present', '存在矛盾'],
        ] as const).map(([key, label]) => (
          <button
            key={key}
            type="button"
            disabled={disabled}
            aria-pressed={mode === key}
            className={`filter-chip ${mode === key ? 'is-active' : ''}`}
            onClick={() => onModeChange(key)}
          >
            {label}
          </button>
        ))}
      </div>
      {mode === 'present' && (
        <div className="visual-facts-builder">
          {availableEvidenceIds.length > 0 && (
            <div className="research-form-row">
              <label>
                互相矛盾的记录 1
                <select value={pairA} disabled={disabled} onChange={e => setPairA(e.target.value)}>
                  <option value="">选择证据</option>
                  {availableEvidenceIds.map(eid => {
                    const key = eid.split(':').slice(1).join(':');
                    return <option key={eid} value={eid}>{eid} · {factKeyLabel(key)}</option>;
                  })}
                </select>
              </label>
              <label>
                互相矛盾的记录 2
                <select value={pairB} disabled={disabled} onChange={e => setPairB(e.target.value)}>
                  <option value="">选择证据</option>
                  {availableEvidenceIds.map(eid => {
                    const key = eid.split(':').slice(1).join(':');
                    return <option key={eid} value={eid}>{eid} · {factKeyLabel(key)}</option>;
                  })}
                </select>
              </label>
              <button
                type="button"
                className="workspace-tool"
                disabled={disabled || !pairA || !pairB || pairA === pairB}
                onClick={() => {
                  appendEntry(`${pairA}|${pairB}`);
                  setPairA('');
                  setPairB('');
                }}
              >
                添加这组矛盾
              </button>
            </div>
          )}
          <textarea
            rows={2}
            disabled={disabled}
            value={text}
            onChange={e => onTextChange(e.target.value)}
            placeholder="输入 fact_key 或 E002:k|E003:k（每行一项）"
          />
        </div>
      )}
    </fieldset>
  );
}
