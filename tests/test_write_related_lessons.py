"""v1.17.115: /v1/write response carries related_lessons.

The 2 closest active lesson/failure_pattern rows to the written text
(surface "have I hit this failure before" at write time). Seeded via a
raw canonical INSERT + nest.store, asserted on the write response.
"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.environ.get("ASTOR_SOURCE_PATH") or str(Path.cwd()))


@pytest.fixture
def client(tmp_path):
    from astor_memory._internal import acl_layout, audit_logger as _al
    from astor_memory._internal import bot_binding as bb

    bb._db_path = lambda: tmp_path / "bot-binding.db"
    bb._con = None
    acl_layout.get_audit_path = lambda: tmp_path / "astor_audit.db"
    _al._reset_audit_conn()

    bb._connect()
    bb.upsert_user("alice", short_alias="alice", role="user", subscription_plan="free")

    from astor_memory.server import create_app
    app = create_app(astor_dir=str(tmp_path))
    app.config["TESTING"] = True
    with app.test_client() as c:
        yield c
    _al._reset_audit_conn()


def _seed(kind: str, content: str) -> int:
    from astor_memory.bus import astor_bus
    from astor_memory.nest import astor_nest

    bus = astor_bus(tier="public", user_id=None)
    ev = bus.conn.execute(
        "INSERT INTO events (namespace, agent_id, source, action, content) "
        "VALUES ('_test', 'test', 'test', 'test', '_seed event')")
    eid = ev.lastrowid
    cd = bus.conn.execute(
        "INSERT INTO memory_candidates (event_id, namespace, content) "
        "VALUES (?, '_test', ?)", (eid, content))
    cid = cd.lastrowid
    cur = bus.conn.execute(
        "INSERT INTO memory_canonical "
        "(candidate_id, event_id, namespace, content, kind, importance, created_at) "
        "VALUES (?, ?, '_test', ?, ?, 0.9, datetime('now'))",
        (cid, eid, content, kind),
    )
    bus.conn.commit()
    fid = cur.lastrowid
    astor_nest(tier="public", user_id=None).store(fid, content)
    return fid


def test_write_response_surfaces_a_close_failure_pattern(client):
    fid = _seed("failure_pattern",
                "部署新版本上线前必须先跑完整回归测试 否则线上会挂")
    # NOTE: write text must NOT contain module.func tokens — the
    # before_write_hook REUSE-pattern guard blocks such writes early
    # (count=0 path), which bypasses the related_lessons field entirely.
    r = client.post("/v1/write", json={
        "text": "准备部署新版本上线 上线前还要注意什么",
        "user": "alice", "kind": "fact", "tier": "public",
    })
    assert r.status_code == 200, r.get_json()
    rel = r.get_json().get("related_lessons")
    assert isinstance(rel, list), "related_lessons field missing"
    assert any(row["fact_id"] == fid for row in rel), (
        f"seeded failure_pattern not surfaced: {rel}"
    )


def test_write_response_related_lessons_shape(client):
    fid = _seed("lesson", "下单前必须 recall 一遍同币种的历史失败")
    r = client.post("/v1/write", json={
        "text": "写一个全新不相关的内容 例如 今天中午吃什么面",
        "user": "alice", "kind": "fact", "tier": "public",
    })
    assert r.status_code == 200
    rel = r.get_json().get("related_lessons", [])
    for row in rel:
        assert row["kind"] in ("lesson", "failure_pattern")
        assert 0.0 <= row["similarity"] <= 1.0
        assert "fact_id" in row and "content" in row and "tier" in row


def test_related_lessons_never_fails_the_write(client, monkeypatch):
    """A broken vector stack degrades to [] — the write itself succeeds.
    Patch the embedding factory (not astor_nest): the write path's own
    embedding is async+non-fatal, so only the related_lessons block,
    which imports the model eagerly, is affected."""
    import astor_memory.nest.embeddings as _emb_mod

    def _down(*a, **k):
        raise RuntimeError("vector stack down")

    monkeypatch.setattr(_emb_mod, "astor_get_embedding_model", _down)
    r = client.post("/v1/write", json={
        "text": "向量栈挂掉也不能让写路径出错",
        "user": "alice", "kind": "fact", "tier": "public",
    })
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["related_lessons"] == []
