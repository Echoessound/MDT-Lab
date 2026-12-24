"""The local archive is optional in clean checkouts. Fixture checks run everywhere."""

import hashlib
import json
import socket

import pytest

from scripts import verify_g01_replay as verifier


def test_originals_require_one_matching_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(verifier, 'FILES', ('sample.json',))
    path = tmp_path / 'sample.json'
    path.write_bytes(b'{}')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    record = f'| `sample.json` | `{digest}` |\n'
    assert verifier.originals(tmp_path, record)[0] == {'sample.json': {}}
    for invalid in ('', record * 2):
        with pytest.raises(ValueError, match='指纹'):
            verifier.originals(tmp_path, invalid)
    path.write_bytes(b'{}\n')
    with pytest.raises(ValueError, match='指纹'):
        verifier.originals(tmp_path, record)


def test_fixture_must_match_input_and_cutoff():
    fixture = json.loads(verifier.FIXTURE.read_bytes())
    report = dict(fixture, final_decision=fixture['archived_decision'])
    digest = fixture['source_report_sha256']
    for change in ({'initial_opinions': []}, {'trigger_event_id': 'E002'}):
        with pytest.raises(ValueError, match='回放样本'):
            verifier.replay(report, {**fixture, **change}, digest)
    case = next(c for c in verifier.seed_cases() if c.case_id == fixture['case_id'])
    report['case_snapshot'] = case.model_dump(mode='json')
    with pytest.raises(ValueError, match='归档快照'):
        verifier.replay(report, fixture, digest)


@pytest.mark.skipif(not verifier.ARCHIVE.exists(), reason='local G01 originals unavailable')
def test_local_evidence_index_is_offline_and_stable(monkeypatch):
    monkeypatch.setattr(socket.socket, 'connect', lambda *args: pytest.fail('unexpected network'))
    text = verifier.build_index()
    assert text == verifier.build_index()
    for item in ('11/14', '92/92', '22 次', '44 条', 'DEFER_DECISION', 'READY_FOR_REVIEW', '4/4', '5/8', '总费用未知'):
        assert item in text
