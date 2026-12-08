"""Tests for the /v1/binding HTTP endpoints' contract with integrators.

A bot that is not an admin never calls bind or lookup at runtime, but it does
read the lookup response and the 403 body when it tries. Both are part of the
integration contract, so they are tested here.
"""
from __future__ import annotations

import os
import sqlite3
import sys
from pathlib import Path

import pytest

os.environ.setdefault('ASTOR_DIR', os.environ.get('ASTOR_DIR') or str(Path.home() / '.astor'))
sys.path.insert(0, os.environ.get('ASTOR_SOURCE_PATH') or str(Path.cwd()))

from astor_memory._internal import bot_binding as bb


@pytest.fixture
def client(monkeypatch, tmp_path):
    """A Flask test client over a temp bot-binding.db with one bound user."""
    monkeypatch.setattr(bb, '_db_path', lambda: tmp_path / 'bot-binding.db')
    bb._con = None
    from astor_memory._internal import acl_layout, audit_logger as _al
    monkeypatch.setattr(acl_layout, 'get_audit_path', lambda: tmp_path / 'astor_audit.db')
    _al._reset_audit_conn()

    bb._connect()
    pid = bb.upsert_platform('muse', 'bot_alpha', account_token='t', base_url='')
    bb.upsert_user('alice', short_alias='alice', role='user',
                   subscription_plan='free')
    bb.upsert_binding(pid, 'chat_1', 'alice', scope='dm')

    from astor_memory.server import create_app
    app = create_app(astor_dir=str(tmp_path))
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c
    _al._reset_audit_conn()


def test_lookup_accepts_both_platform_names(client):
    """bind takes platform_id; lookup used to take only platform.

    An integrator reading both endpoints has to guess. Both names must work.
    """
    for name in ('platform_id', 'platform'):
        r = client.get(f'/v1/binding/lookup?{name}=muse:bot_alpha&chat_id=chat_1')
        assert r.status_code == 200, f'{name} was rejected'
        assert r.get_json()['user_id'] == 'alice'


def test_lookup_400_names_the_field_it_wants(client):
    """The 400 has to say which field is missing, not just 'required'."""
    r = client.get('/v1/binding/lookup?chat_id=chat_1')
    assert r.status_code == 400
    body = r.get_json()
    assert 'platform_id' in body['error']
    assert 'platform_id=' in body['usage']


def test_lookup_reports_a_usable_storage_tier(client):
    """default_tier='admin' means the operator's private bucket.

    A client that routes on the raw value has no way to know that, so the
    response carries storage_tier already resolved.
    """
    r = client.get('/v1/binding/lookup?platform_id=muse:bot_alpha&chat_id=chat_1')
    assert r.status_code == 200
    body = r.get_json()
    assert body['storage_tier'] == body['default_tier'] == 'public'


def test_admin_default_tier_resolves_to_private(client):
    """The one value that needs translating: admin -> private."""
    con = sqlite3.connect(str(bb._db_path()))
    con.execute("UPDATE user_meta SET default_tier = 'admin' WHERE user_id = 'alice'")
    con.commit()
    con.close()

    r = client.get('/v1/binding/lookup?platform_id=muse:bot_alpha&chat_id=chat_1')
    body = r.get_json()
    assert body['default_tier'] == 'admin'
    assert body['storage_tier'] == 'private'


def test_binding_write_403_tells_a_bot_what_to_do_instead(client):
    """A non-admin bot hitting bind must learn the runtime path, not just 403."""
    r = client.post('/v1/binding/bind', json={
        'platform_id': 'muse:bot_alpha', 'chat_id': 'chat_2', 'user_id': 'alice',
    })
    assert r.status_code == 403
    body = r.get_json()
    assert body['error'] == 'permission_denied'
    # The way out has to be in the response: these endpoints provision
    # identities, so runtime traffic should not call them at all.
    assert 'user_id' in body['runtime_alternative']
    assert '/v1/read' in body['runtime_alternative']
    assert 'admin' in body['why']
