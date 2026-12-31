import { useQuery } from '@tanstack/react-query';
import { researchApi } from './api';
import { researchKeys } from './query-keys';
import type { ResearchCase, Run } from './schemas';

/** Refuse a mismatched response. The server owns the cutoff, including same-day order. */
export function checkedRunInput(input: ResearchCase, run: Run): ResearchCase {
  const ids = new Set<string>();
  const ordered = input.timeline.every((item, index, rows) => {
    if (ids.has(item.event_id)) return false;
    ids.add(item.event_id);
    const prior = rows[index - 1];
    return !prior || prior.occurred_at < item.occurred_at ||
      (prior.occurred_at === item.occurred_at && prior.event_id < item.event_id);
  });
  if (!ordered || input.case_id !== run.case_id || input.version !== run.case_version ||
      input.timeline.at(-1)?.event_id !== run.trigger_event_id || input.unplaced_records.length) {
    throw new Error('冻结资料与该运行的病例版本或触发截点不一致。');
  }
  return input;
}

export function useRunInput(run: Run | undefined, enabled = true) {
  return useQuery({
    queryKey: researchKeys.runInput(run?.run_id ?? ''),
    queryFn: () => researchApi.runInput(run!.run_id),
    select: input => checkedRunInput(input, run!),
    enabled: !!run && enabled,
    retry: false,
  });
}
