import pytest

from mdt_demo.research.blind_review import material_from_frozen
from mdt_demo.research.engine import freeze_context
from mdt_demo.research.experiments import digest
from scripts import audit_acrin_registration as audit
from scripts import audit_acrin_history as history
from test_acrin_benchmark_timing import REGISTER, adapter_case


def test_capacity_excludes_calibration_family_before_filtering(adapter_case):
    dev, blind, cases = {}, {}, {}
    for name in ('calibration', 'unused'):
        events = [event.model_copy(update={'event_type': 'observation'}) for event in adapter_case.timeline]
        case = adapter_case.model_copy(update={'case_id': name, 'timeline': events})
        cases[name] = case
        for trigger in ['E001', '000_same_day', REGISTER, 'E002', 'E003']:
            frozen = freeze_context(case, trigger)
            material = material_from_frozen(frozen)
            sid = material['scenario_id']
            blind[sid] = material
            dev[sid] = dict(case_id=name, case_family_id=name, case_version=case.version,
                            trigger_event_id=trigger, trigger_event_type=frozen.timeline[-1].event_type,
                            split='dev', temporal_audit_passed=True,
                            temporal_audit_warnings=[] if trigger == 'E003' else ['same_day_ordering_notice'],
                            frozen_input_sha256=digest(frozen.model_dump(mode='json')),
                            blind_material_sha256=material['input_sha256'])
    first = next(iter(dev))
    tasks = {first: blind[first]}
    result = audit._development(dev, cases, tasks, blind)
    assert all(group == {'scenarios': 2, 'families': 2} for group in result['timing'].values())
    assert result['registration_visible']['scenarios'] == 3
    assert result['visible_without_same_day_notice']['scenarios'] == 1
    assert result['structured_key_hits']['not_visible_snapshot'] == 4
    assert result['calibration']['notice_not_visible'] == 1
    with pytest.raises(ValueError, match='范围'):
        audit._development(dev, cases, tasks, tasks)
    dev[first]['frozen_input_sha256'] = '0' * 64
    with pytest.raises(ValueError, match='冻结输入'):
        audit._development(dev, cases, tasks, blind)


def test_field_check_and_failure_output_do_not_disclose_values(monkeypatch, capsys):
    assert history.has_demographics({'events': [{'facts': {'A0E11': 'private'}}]})
    assert not history.has_demographics({'text': 'patient, sex, age'})
    def fail():
        raise ValueError('private')
    monkeypatch.setattr(audit, 'audit', fail)
    assert audit.main() == 2
    output = capsys.readouterr()
    assert not output.out and output.err and 'private' not in output.err


@pytest.mark.parametrize('bad', ['unconfirmed', 'prefix', 'plan'])
def test_archive_versions_require_continuous_confirmed_ledger(tmp_path, monkeypatch, bad):
    first = {'number': 1, 'unconfirmed': False}
    second = {'number': 2, 'unconfirmed': bad == 'unconfirmed'}
    ledger = [dict(first, number=0) if bad == 'prefix' else first, second]
    paths = [tmp_path / 'llm_paired_results.abc.json', tmp_path / 'llm_paired_results.json']
    for path in paths:
        path.touch()
    def read(path, **kwargs):
        idx = paths.index(path)
        return ({'attempt_history': ledger if idx else [first], 'matrices': {},
                 'plan_sha256': 'changed' if idx and bad == 'plan' else 'base'},
                {'dataset': {}, 'results_sha256': ['abc', 'def'][idx], 'execution_source': 'provider_http'})
    monkeypatch.setattr(history, '_read_archive', read)
    monkeypatch.setattr(history.pilot, '_verify_selection', lambda *args: None)
    monkeypatch.setattr(history.pilot, '_reconcile_attempts', lambda *args: None)
    with pytest.raises(ValueError, match='账本'):
        list(history._versions(tmp_path, ['abc', 'def'], None))


@pytest.mark.parametrize("tid", ["B0", "B1", "B3", "A1", "A3", "A4"])
def test_archived_snapshot_checks_the_full_method_projection(adapter_case, tid):
    frozen = freeze_context(adapter_case, "E003")
    snapshot = frozen.model_dump(mode="json")
    if tid == "B0":
        snapshot = {k: snapshot[k] for k in ("case_id", "version", "current_question", "timeline", "unplaced_records")}
    if tid == "A1":
        snapshot["timeline"] = [snapshot["timeline"][-1]]
    trace = {"report": {"case_snapshot": snapshot}}
    history._check_snapshot(frozen, tid, trace)
    if tid == "B0":
        snapshot["patient"] = frozen.patient.model_dump(mode="json")
    elif tid == "A1":
        snapshot["timeline"] = frozen.model_dump(mode="json")["timeline"]
    else:
        snapshot["patient"]["age"] += 1
    with pytest.raises(ValueError, match="快照"):
        history._check_snapshot(frozen, tid, trace)


def test_history_requires_exact_calibration_set(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "_RELEASE", {})
    with pytest.raises(ValueError, match="完整覆盖"):
        history.audit_history(tmp_path, None, {}, {"missing"})
    monkeypatch.setattr(history, "_RELEASE", {"pilot": ("sha",)})
    monkeypatch.setattr(history, "_versions", lambda *_: [{"matrices": {"unexpected": {}}}])
    with pytest.raises(ValueError, match="超出校准范围"):
        history.audit_history(tmp_path, None, {}, {"expected"})


def test_typed_task_binding_rejects_equal_numeric_or_boolean_values(adapter_case):
    frozen = freeze_context(adapter_case, REGISTER)
    task = material_from_frozen(frozen)
    sid = task["scenario_id"]
    row = dict(case_id=adapter_case.case_id, case_family_id=adapter_case.case_id, case_version=1,
               trigger_event_id=REGISTER, trigger_event_type="observation", split="dev",
               temporal_audit_passed=True, temporal_audit_warnings=["same_day_ordering_notice"],
               frozen_input_sha256=digest(frozen.model_dump(mode="json")), blind_material_sha256=task["input_sha256"])
    changed = material_from_frozen(frozen)
    changed["events"][-1]["facts"]["offset_days"] = float(changed["events"][-1]["facts"]["offset_days"])
    assert task == changed and digest(task) != digest(changed)
    cases = {adapter_case.case_id: adapter_case}
    for blind, calibration in ((task, changed), (changed, task)):
        with pytest.raises(ValueError, match="冻结输入"):
            audit._development({sid: row}, cases, {sid: calibration}, {sid: blind})
    with pytest.raises(ValueError, match="开发截点"):
        audit._development({sid: {**row, "case_version": True}}, cases, {sid: task}, {sid: task})
