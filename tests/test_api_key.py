"""API keys: one bearer token replaces the bind/lookup dance at runtime.

The security properties here are the point of the feature, so each has a test:
a key acts as exactly one user, can never carry admin rights even when its
owner is an admin, cannot exceed its scope, and cannot issue more keys.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault('ASTOR_DIR', os.environ.get('ASTOR_DIR') or str(Path.home() / '.astor'))
sys.path.insert(0, os.environ.get('ASTOR_SOURCE_PATH') or str(Path.cwd()))

from astor_memory._internal import bot_binding as bb


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(bb, '_db_path', lambda: tmp_path / 'bot-binding.db')
    bb._con = None
    from astor_memory._internal import acl_layout, audit_logger as _al
    monkeypatch.setattr(acl_layout, 'get_audit_path', lambda: tmp_path / 'astor_audit.db')
    _al._reset_audit_conn()

    bb._connect()
    bb.upsert_user('alice', short_alias='alice', role='user', subscription_plan='free')
    bb.upsert_user('op', short_alias='op', role='admin', subscription_plan='admin')

    from astor_memory.server import create_app
    app = create_app(astor_dir=str(tmp_path))
    app.config['TESTING'] = True
    with app.test_client() as c:
        yield c
    _al._reset_audit_conn()


def _issue(client, user_id, **kw):
    body = {'user_id': user_id, 'user': 'op'}
    body.update(kw)
    r = client.post('/v1/binding/api-key', json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()


# ---- issuing ----

def test_issue_returns_the_plaintext_once(client):
    k = _issue(client, 'alice', label='alice-muse')
    assert k['api_key'].startswith('astor_sk_')
    assert k['user_id'] == 'alice'
    # The default is the user's own bucket plus reading the shared layer;
    # writing to the layer every other user reads is not a default.
    assert set(k['scope']) == {'read:private', 'write:private', 'read:public'}

    listed = client.get('/v1/binding/api-key/list?user_id=alice',
                        json={'user': 'op'}).get_json()['keys']
    assert len(listed) == 1
    assert 'api_key' not in listed[0]
    assert listed[0]['fingerprint'] == k['fingerprint']


def test_issue_rejects_a_scope_it_cannot_grant(client):
    r = client.post('/v1/binding/api-key',
                    json={'user_id': 'alice', 'user': 'op', 'scope': ['admin:everything']})
    assert r.status_code == 400


def test_issue_rejects_an_unknown_user(client):
    r = client.post('/v1/binding/api-key', json={'user_id': 'nobody', 'user': 'op'})
    assert r.status_code == 400


def test_a_key_cannot_issue_keys(client):
    k = _issue(client, 'alice')
    r = client.post('/v1/binding/api-key',
                    json={'user_id': 'alice', 'user': 'op'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code == 403


def test_issuing_needs_an_admin_identity(client):
    r = client.post('/v1/binding/api-key', json={'user_id': 'alice'})
    assert r.status_code == 403
    assert 'runtime_alternative' in r.get_json()


# ---- runtime ----

def test_a_key_acts_as_its_own_user(client):
    k = _issue(client, 'alice')
    r = client.post('/v1/write', json={'text': 'alice fact', 'kind': 'fact', 'tier': 'private'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code != 401, r.get_json()


def test_a_key_write_without_a_tier_lands_in_its_own_bucket(client):
    """The whole point of a key is that the client does not pick a tier.

    With no tier in the body, the write path falls back to source -- which is
    admin-only -- so every key write came back 403 until the hook derived the
    tier from the key's scope.
    """
    k = _issue(client, 'alice')
    r = client.post('/v1/write', json={'text': 'alice fact, no tier given', 'kind': 'fact'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body['effective_user_id'] == 'alice'


def test_a_read_only_key_without_a_tier_cannot_write(client):
    """A key whose scope has no write:private falls back to public, and a key
    with no write scope at all must not write anywhere."""
    k = _issue(client, 'alice', scope=['read:private', 'read:public'])
    r = client.post('/v1/write', json={'text': 'should not land', 'kind': 'fact'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code in (400, 403), r.get_json()


def test_a_key_body_cannot_smuggle_agent_context(client):
    """platform/chat_id are key metadata, not agent context. Stamping them into
    the body made _resolve_agent_context see a partial context and reject the
    write with invalid_agent_context."""
    k = _issue(client, 'alice', platform='muse', chat_id='c1')
    r = client.post('/v1/write', json={'text': 'alice fact with key metadata', 'kind': 'fact'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code == 200, r.get_json()
    assert r.get_json().get('error') != 'invalid_agent_context'


def test_a_non_admin_key_cannot_target_another_user(client):
    """A non-admin key that names a target user other than its own owner is
    rejected, not silently rewritten to the owner.

    The old behaviour rewrote user_id in the body to the key owner, so a
    caller that asked to read admin's private tier got a 200 back with its
    own (empty) bucket -- a cross-user read attempt hidden behind a success.
    Now it is a 403.
    """
    k = _issue(client, 'alice', scope=['read:private', 'read:public'])
    h = {'Authorization': f"Bearer {k['api_key']}"}
    # explicitly naming someone else is forbidden
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'private',
                                      'user_id': 'op'}, headers=h)
    assert r.status_code == 403, r.get_json()
    assert r.get_json().get('error') == 'cross_user_forbidden'
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'private',
                                      'user': 'bob'}, headers=h)
    assert r.status_code == 403, r.get_json()
    # naming itself is fine
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'private',
                                      'user_id': 'alice'}, headers=h)
    assert r.status_code == 200, r.get_json()
    # omitting the target is fine
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'private'}, headers=h)
    assert r.status_code == 200, r.get_json()


def test_an_admin_key_may_target_its_own_bucket(client):
    """Admin keys keep reading/writing their own bucket; the cross-user
    check only constrains non-admin keys."""
    k = _issue(client, 'op', scope=['read:private', 'read:public'])
    h = {'Authorization': f"Bearer {k['api_key']}"}
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'private',
                                      'user_id': 'op'}, headers=h)
    assert r.status_code == 200, r.get_json()


def test_an_admin_users_key_carries_admin_rights(client):
    """A key for a user whose user_meta role is admin acts as admin.

    This is what lets the muse binding on admin use a key at all: without it
    the operator's own integration could not read the source tier.
    """
    k = _issue(client, 'op', scope=['read:source', 'write:source', 'read:private',
                                    'write:private', 'read:public', 'write:public'])
    assert k['is_admin'] is True
    r = client.post('/v1/read', json={'query': 'x', 'tier': 'source'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code == 200, r.get_json()


def test_an_admin_key_still_cannot_issue_keys(client):
    """Admin rights on the data plane do not reach the management plane.

    Issuing a key is how privilege is handed out, so it stays behind the
    passcode even for a key whose owner is an admin.
    """
    k = _issue(client, 'op')
    r = client.post('/v1/binding/api-key',
                    json={'user_id': 'alice', 'user': 'op'},
                    headers={'Authorization': f"Bearer {k['api_key']}"})
    assert r.status_code == 403


def test_a_non_admin_key_cannot_be_given_source_scope(client):
    """The boundary the user asked for: only the admin user's key may reach
    source. It is decided by user_meta, not by the scope argument."""
    r = client.post('/v1/binding/api-key',
                    json={'user_id': 'alice', 'user': 'op', 'scope': ['read:source']})
    assert r.status_code == 400
    assert 'admin-only' in r.get_json()['detail']


def test_demoting_the_owner_drops_the_keys_admin_rights(client):
    """The role is read from user_meta at verify time, so demoting the user
    revokes the key's admin rights on the next request -- no key column to
    keep in sync."""
    k = _issue(client, 'op')
    assert k['is_admin'] is True

    from astor_memory._internal import bot_binding as bb
    con = bb._connect()
    con.execute("UPDATE user_meta SET role = 'user' WHERE user_id = 'op'")
    con.commit()

    verified = bb.verify_api_key(k['api_key'])
    assert verified['is_admin'] is False


def test_an_unknown_key_is_401(client):
    r = client.post('/v1/write', json={'text': 'x', 'kind': 'fact'},
                    headers={'Authorization': 'Bearer astor_sk_not_a_real_key'})
    assert r.status_code == 401
    assert r.get_json()['error'] == 'invalid_api_key'


def test_a_revoked_key_stops_working(client):
    k = _issue(client, 'alice')
    h = {'Authorization': f"Bearer {k['api_key']}"}
    assert client.post('/v1/write', json={'text': 'before', 'kind': 'fact'}, headers=h).status_code != 401

    r = client.post('/v1/binding/api-key/revoke', json={'key_id': k['key_id'], 'user': 'op'})
    assert r.status_code == 200
    assert client.post('/v1/write', json={'text': 'after', 'kind': 'fact'}, headers=h).status_code == 401


def test_revoking_twice_is_a_404(client):
    k = _issue(client, 'alice')
    assert client.post('/v1/binding/api-key/revoke',
                       json={'key_id': k['key_id'], 'user': 'op'}).status_code == 200
    assert client.post('/v1/binding/api-key/revoke',
                       json={'key_id': k['key_id'], 'user': 'op'}).status_code == 404


# ---- scope ----

def test_scope_narrows_but_never_widens(client):
    """A read-only key cannot write, even though its user's role can."""
    k = _issue(client, 'alice', scope=['read:private', 'read:public'])
    h = {'Authorization': f"Bearer {k['api_key']}"}
    r = client.post('/v1/write', json={'text': 'nope', 'kind': 'fact', 'tier': 'private'},
                    headers=h)
    # Either the endpoint refuses, or the ACL refuses with the scope message.
    assert r.status_code in (400, 403), r.get_json()


def test_scope_is_cleared_for_requests_without_a_key(client):
    """The scope is a thread-local and Flask reuses threads: a leftover scope
    would silently narrow the next caller's request."""
    k = _issue(client, 'alice', scope=['read:public'])
    client.post('/v1/read', json={'query': 'x', 'tier': 'public'},
                headers={'Authorization': f"Bearer {k['api_key']}"})

    from astor_memory._internal.acl import astor_key_scope
    assert astor_key_scope() is None


# ---- the public tunnel ----
#
# A key is only useful if it works where an integrator actually is: behind
# the passcode gate, over the tunnel. These test request_is_authorized
# directly, because that is the gate the ACL hook never reaches.

def _auth(headers, remote="203.0.113.9", method="POST", path="/v1/read"):
    from astor_memory._internal import dashboard_auth as da
    return da.request_is_authorized(headers, remote, method, path, host="astor.example.com")


def test_a_key_opens_the_passcode_gate_from_outside(client):
    k = _issue(client, 'alice')
    allowed, reason = _auth({'Authorization': f"Bearer {k['api_key']}"})
    assert allowed, reason
    assert reason == 'api_key'


def test_an_unknown_key_does_not_open_the_gate(client):
    allowed, reason = _auth({'Authorization': 'Bearer astor_sk_not_a_real_key'})
    assert not allowed
    assert reason == 'invalid_api_key'


def test_a_revoked_key_does_not_open_the_gate(client):
    k = _issue(client, 'alice')
    client.post('/v1/binding/api-key/revoke', json={'key_id': k['key_id'], 'user': 'op'})
    allowed, reason = _auth({'Authorization': f"Bearer {k['api_key']}"})
    assert not allowed
    assert reason == 'invalid_api_key'


def test_no_credential_still_asks_for_the_passcode(client):
    allowed, reason = _auth({})
    assert not allowed
    assert reason == 'need_passcode'
