"""v1.17.113: /v1/write fills event_date from an absolute ISO date.

The column was 100% NULL in production, so time_range filtering (which matches
on event_date) never filtered anything. These tests pin the fill and its
limits: an ISO date is read, a relative phrase is not, and a bare year or a
digit-glued number is rejected.
"""
from __future__ import annotations

import os
import sqlite3

import pytest

from astor_memory._internal.acl import astor_init_acl
from astor_memory._internal.acl_layout import get_db_path, Tier
from astor_memory.bus.schema import astor_init_schema


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTOR_DIR", str(tmp_path / "astor_ed"))
    for tier in (Tier.PUBLIC.value, Tier.PRIVATE.value):
        p = get_db_path(tier, "bus", "admin" if tier == Tier.PRIVATE.value else None)
        p.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(p), timeout=5)
        astor_init_schema(conn)
        conn.close()
    p = get_db_path(Tier.PRIVATE.value, "bus", "admin")
    astor_init_acl(actor='admin:admin', role='admin', tier='public')
    from astor_memory._internal import bot_binding as bb
    monkeypatch.setattr(bb, '_con', None)
    bb.upsert_user(user_id='admin', short_alias='admin', role='admin',
                   subscription_plan='power')
    from astor_memory.server import create_app
    return create_app(os.environ['ASTOR_DIR']).test_client(), p


def _write_and_read(client_pair, text):
    """A public-tier write from an admin key routes to the admin private bus,
    so read that one."""
    client, db = client_pair
    r = client.post('/v1/write', json={
        'user': 'admin', 'tier': 'public', 'text': text, 'scope': 'long_term'})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    fid = r.get_json()['fact_ids'][0]
    conn = sqlite3.connect(str(db), timeout=5)
    try:
        row = conn.execute(
            "SELECT event_date, event_date_precision FROM memory_canonical WHERE id = ?",
            (int(fid),)).fetchone()
    finally:
        conn.close()
    assert row is not None, f"fact {fid} not in {db}"
    return row


def test_absolute_iso_date_is_stored(client):
    ed, prec = _write_and_read(client, 'the migration ran on 2026-11-28 without incident')
    assert ed == '2026-11-28', f"event_date not filled: {ed!r}"
    assert prec == 'day'


def test_relative_phrase_is_not_stored(client):
    ed, _ = _write_and_read(client, 'the migration ran yesterday without incident')
    assert ed is None, f"a relative phrase must not become an event_date: {ed!r}"


def test_text_without_a_date_stays_null(client):
    ed, _ = _write_and_read(client, 'the migration ran without incident')
    assert ed is None


def test_only_the_first_date_is_taken(client):
    ed, _ = _write_and_read(client, 'window 2026-01-05 to 2026-03-09 was quiet')
    assert ed == '2026-01-05'


def test_a_bare_year_is_not_a_date(client):
    ed, _ = _write_and_read(client, 'the 2026 roadmap is unchanged')
    assert ed is None, f"bare year leaked through: {ed!r}"


def test_a_number_that_looks_like_a_date_is_rejected(client):
    ed, _ = _write_and_read(client, 'order id 92026-11-289 was filled')
    assert ed is None, f"glued digits matched: {ed!r}"
