"""Offline organizer audit of registration timing, blind material and archived inputs."""

from collections import Counter, defaultdict
import hashlib
import json
import sys

from mdt_demo.research.acrin_timing import registration_event
from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.engine import freeze_context, _review_input
from mdt_demo.research.experiments import digest

if __package__:
    from . import prepare_acrin_calibration as packets
    from .audit_acrin_history import audit_history, has_demographics
else:
    import prepare_acrin_calibration as packets
    from audit_acrin_history import audit_history, has_demographics


BLIND_SHA = '03c349dbb41650e1d19f6ca33058b9994007dfd0703a33db465657cdd0c6ca59'
PERIODS = ('before', 'same_day_before', 'registration', 'same_day_after', 'later')


def _period(frozen, registration):
    trigger = frozen.timeline[-1]
    if trigger.occurred_at < registration.occurred_at:
        return 'before'
    if trigger == registration:
        return 'registration'
    if trigger.occurred_at == registration.occurred_at:
        return 'same_day_after' if registration in frozen.timeline else 'same_day_before'
    return 'later'


def _summary(rows):
    return {'scenarios': len(rows), 'families': len({r['case_family_id'] for r in rows})}


def _development(dev, cases, tasks, blind):
    if not tasks or not tasks.keys() <= dev.keys() or blind.keys() != dev.keys():
        raise ValueError('开发集与盲标范围不一致。')
    excluded = {dev[sid]['case_family_id'] for sid in tasks}
    groups = defaultdict(list)
    inputs = Counter()
    for sid, row in dev.items():
        case = cases[row['case_id']]
        reg = registration_event(case)
        if (reg is None or type(row['case_version']) is not int or case.version != row['case_version']
                or row['split'] != 'dev' or row['temporal_audit_passed'] is not True):
            raise ValueError('仅支持经核验的 ACRIN 开发截点。')
        frozen = freeze_context(case, row['trigger_event_id'])
        payload = frozen.model_dump(mode='json')
        material = material_from_frozen(frozen)
        if (digest(payload) != row['frozen_input_sha256'] or material['scenario_id'] != sid
                or digest(material) != digest(blind[sid])
                or material['input_sha256'] != row['blind_material_sha256']
                or (sid in tasks and digest(tasks[sid]) != digest(material))):
            raise ValueError('冻结输入或盲标材料与发布版不一致。')
        period = _period(frozen, reg)
        groups[period].append(row)
        visible = reg in frozen.timeline
        notice = 'same_day_ordering_notice' in row['temporal_audit_warnings']
        for label, value in [('snapshot', payload), ('review_input', _review_input(frozen)), ('blind', material)]:
            hit = int(has_demographics(value))
            inputs[label] += hit
            if not visible:
                inputs['not_visible_' + label] += hit
        if sid in tasks:
            groups['calibration_visible' if visible else 'calibration_not_visible'].append(row)
            if notice:
                groups['notice_visible' if visible else 'notice_not_visible'].append(row)
        if row['case_family_id'] not in excluded:
            groups['pool'].append(row)
            if visible:
                groups['visible'].append(row)
                if not notice:
                    groups['clean'].append(row)
    return {'development': _summary(list(dev.values())),
            'timing': {k: _summary(groups[k]) for k in PERIODS},
            'before_by_trigger': packets._capacity(groups['before'])['by_trigger'],
            'structured_key_hits': dict(inputs),
            'calibration': {k: len(groups[k]) for k in ('calibration_visible', 'calibration_not_visible',
                                                         'notice_visible', 'notice_not_visible')},
            'excluding_calibration_families': _summary(groups['pool']),
            'registration_visible': packets._capacity(groups['visible']),
            'visible_without_same_day_notice': packets._capacity(groups['clean'])}


def audit():
    outputs = packets.ROOT / 'outputs'
    parent = outputs / 'acrin_6668_increment_v1'
    release = outputs / 'acrin_6668_increment_v1_unseen'
    scope = packets._development_index(parent / 'frozen_cohort', release / 'organizer/scenario_manifest.jsonl')
    pins = json.loads((packets.ROOT / 'docs/dev_baseline_sha256.json').read_bytes())['acrin_unseen']
    if (scope.dataset_sha != pins['dataset_manifest.json'] or scope.parent_scenario_sha != pins['scenario_manifest.jsonl']
            or scope.subset_sha != pins['subset_manifest.jsonl'] or scope.subset_sha != packets.SCOPE_SHA256):
        raise ValueError('开发范围或冻结父清单指纹不符。')
    tasks, _ = packets._verified_tasks()
    raw = (release / 'blind_review/dev_tasks.jsonl').read_bytes()
    if hashlib.sha256(raw).hexdigest() != BLIND_SHA:
        raise ValueError('盲标文件指纹不符。')
    blind = {item['scenario_id']: item for item in map(json.loads, raw.splitlines())}
    versions, _, _ = packets.replay_frozen_split(parent / 'frozen_cohort', sorted((parent / 'inputs').glob('*.json')), 'dev')
    selected = {r['case_id'] for r in scope.dev.values()}
    cases = {case.case_id: case for case in versions if case.case_id in selected}
    if len(blind) != len(raw.splitlines()) or len(cases) != len(selected):
        raise ValueError('盲标任务重复或开发病例缺失。')
    return {'protocol_version': 'acrin-registration-dev-v1', 'scope_sha256': scope.subset_sha,
            'blind_sha256': BLIND_SHA, 'calibration_sha256': packets.TASK_SHA256,
            **_development(scope.dev, cases, tasks, blind),
            'history': audit_history(outputs, scope, cases, tasks.keys())}


def main():
    try:
        report = audit()
    except Exception:
        print('ACRIN 登记核验失败，请在本地核对开发发布版和历史归档。', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == '__main__':
    sys.exit(main())
