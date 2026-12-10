"""v1.17.108: write-path auto_link is OFF unless ASTOR_AUTO_LINK=1.

The gate is verified by observing whether the hot path CALLS the linker,
not by whether edges appear: the linker has its own pre-existing gates
(cosine >= 0.85, same kind, confidence >= 0.6) that are out of scope here.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from astor_memory._internal.acl import astor_init_acl
from astor_memory._internal.acl_layout import get_db_path, Tier
from astor_memory.bus.schema import astor_init_schema
from astor_memory.bus.store import astor_bus
from astor_memory.nest import auto_link


@pytest.fixture
def bus(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTOR_DIR", str(tmp_path / "astor_gate"))
    p = get_db_path(Tier.PUBLIC.value, "bus", None)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=5)
    astor_init_schema(conn)
    conn.close()
    astor_init_acl(actor='admin:admin', role='admin', tier='public')
    return astor_bus(tier=Tier.PUBLIC.value, user_id=None)


def _seed(bus, content, kind='fact', confidence=0.9):
    eid = bus.append_event(namespace='/t', agent_id='pytest', source='rest',
                           action='write', content=content, metadata={})
    cid = bus.insert_candidate(event_id=eid, namespace='/t', content=content,
                               kind=kind, confidence=confidence, importance=0.7)
    return bus.promote_candidate(candidate_id=cid, promoted_by='pytest',
                                 user_id=None, tier='public',
                                 visibility='commons', scope_type='long_term')


def test_linker_itself_still_builds_edges(bus):
    """Baseline: near-identical facts still link (linker not broken by the gate)."""
    a = _seed(bus, 'the operator prefers widgetsearch as the default engine')
    b = _seed(bus, 'the operator prefers widgetsearch as the default engine, not websearch')
    res = auto_link.auto_link_for_fact(
        bus, new_fact_id=b,
        content='the operator prefers widgetsearch as the default engine, not websearch',
        kind='fact', tier='public', user_id=None)
    assert res['edges_added'] > 0, f"linker baseline broken: {res}"


def _client(monkeypatch):
    from astor_memory._internal import bot_binding as bb
    monkeypatch.setattr(bb, '_con', None)
    bb.upsert_user(user_id='admin', short_alias='admin', role='admin',
                   subscription_plan='power')
    from astor_memory.server import create_app
    return create_app(os.environ['ASTOR_DIR']).test_client()


def test_write_path_calls_linker_only_when_env_enabled(bus, monkeypatch):
    """Anti-proof: env=1 MUST reach the linker, else the gate could be dead code."""
    calls = []
    monkeypatch.setattr(auto_link, 'auto_link_for_fact',
                        lambda *a, **k: calls.append(k.get('new_fact_id')) or
                        {'new_fact_id': k.get('new_fact_id'), 'linked_to': [], 'edges_added': 0})
    client = _client(monkeypatch)

    def write(text):
        r = client.post('/v1/write', json={
            'user': 'admin', 'tier': 'public', 'text': text, 'scope': 'long_term'})
        assert r.status_code == 200
        return r.get_json()['fact_ids'][0]

    monkeypatch.delenv('ASTOR_AUTO_LINK', raising=False)
    write('the operator prefers widgetsearch as the default engine')
    assert calls == [], "default must not call the linker"

    monkeypatch.setenv('ASTOR_AUTO_LINK', '1')
    write('the operator prefers widgetsearch as the default engine, not websearch')
    assert calls, "env=1 must reach the linker (anti-proof)"
