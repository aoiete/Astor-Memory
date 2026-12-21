"""policy_model provenance: writer declares it, precedent surfaces it.

SIM (arXiv:2611.18856) measured a harness evolved on one model scoring
0.60-5.48 points *below* the target model's own starting point, so "which
model was this recipe recorded on" is load-bearing provenance for any
cross-model reuse. astor had no field for it.

Contract under test:
- absent / blank / non-string -> nothing stored, precedent reports None
  (the field must never invent provenance)
- declared -> survives candidate -> canonical, and precedent reports it
- over-long values are truncated to 64 chars at the write boundary
"""
from __future__ import annotations

import os
import tempfile

import pytest


@pytest.fixture()
def bus(monkeypatch):
    tmp = tempfile.mkdtemp(prefix='astor_pm_')
    monkeypatch.setenv('ASTOR_DIR', tmp)
    from astor_memory._internal.acl import astor_init_acl
    astor_init_acl(actor='admin:admin', role='admin', tier='public')
    from astor_memory.bus.store import astor_bus
    return astor_bus(tier='public')


def _write(bus, metadata):
    ev = bus.append_event(namespace='t', agent_id='t', source='t',
                          action='write', content='pm test')
    cid = bus.insert_candidate(event_id=ev, namespace='t',
                               content='policy model test fact', kind='fact',
                               confidence=0.5, importance=0.5, tags=[],
                               metadata=metadata)
    return bus.promote_candidate(cid, promoted_by='t', visibility='commons')


def test_policy_model_survives_to_canonical(bus):
    fid = _write(bus, {'policy_model': 'probe-model-x'})
    row = bus.conn.execute(
        'SELECT metadata FROM memory_canonical WHERE id=?', (fid,)).fetchone()
    assert '"policy_model": "probe-model-x"' in row[0]


def test_absent_policy_model_stores_nothing(bus):
    fid = _write(bus, None)
    row = bus.conn.execute(
        'SELECT metadata FROM memory_canonical WHERE id=?', (fid,)).fetchone()
    assert 'policy_model' not in (row[0] or '')


def test_policy_model_of_reads_json_string():
    from astor_memory._internal.precedent import _policy_model_of
    assert _policy_model_of('{"policy_model": "m1"}') == 'm1'


@pytest.mark.parametrize('value', [
    None, '', '   ', '{}', 'not json', '[]', '{"policy_model": 7}',
    '{"policy_model": null}', '{"policy_model": ["a"]}',
])
def test_policy_model_of_never_invents(value):
    from astor_memory._internal.precedent import _policy_model_of
    assert _policy_model_of(value) is None


def test_policy_model_of_truncates_and_strips():
    from astor_memory._internal.precedent import _policy_model_of
    assert _policy_model_of('{"policy_model": "  m1  "}') == 'm1'
    assert _policy_model_of('{"policy_model": "%s"}' % ('x' * 200)) == 'x' * 64
