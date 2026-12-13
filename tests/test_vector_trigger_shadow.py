"""v1.17.115: vector-trigger SHADOW mode on /v1/read.

Fires ONLY when all three lexical channels (trigger-aware, patterns,
lessons) returned nothing — the only case the rolled-back vector
trigger could add value. Records top-1 similarity to
<ASTOR_DIR>/logs/vector_trigger_shadow.jsonl. Zero behavior change:
nothing is injected into the read response.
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
        yield c, tmp_path
    _al._reset_audit_conn()


def test_shadow_log_written_on_lexical_gap_and_no_injection(client):
    # A lexical-disjoint query against an empty test DB: every channel
    # misses -> shadow gap case -> one JSONL line.
    r, tmp = client
    r = r.post("/v1/read", json={
        "query": "光子对源不稳定怎么办",
        "user": "alice", "tier": "public", "top_k": 5,
    })
    assert r.status_code == 200, r.get_json()
    log = tmp / "logs" / "vector_trigger_shadow.jsonl"
    assert log.exists(), "shadow log not written"
    import json
    lines = [json.loads(l) for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["q"] == "光子对源不稳定怎么办"
    assert rec["user"] == "alice"
    assert 0.0 <= rec["top1"] <= 1.0
    assert isinstance(rec["would_fire_085"], bool)
    assert isinstance(rec["would_fire_088"], bool)
    # No vector injection: the read response must not have grown a
    # shadow/vector field; results stay whatever lexical/hybrid returned.
    body = r.get_json()
    assert "related_lessons" not in body  # write-only field
    assert "vector_injected" not in body


def test_shadow_log_dedup_within_30_min(client):
    r, tmp = client
    for _ in range(3):
        rr = r.post("/v1/read", json={
            "query": "同一查询去重探针",
            "user": "alice", "tier": "public", "top_k": 5,
        })
        assert rr.status_code == 200
    log = tmp / "logs" / "vector_trigger_shadow.jsonl"
    import json
    lines = [l for l in log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(lines) == 1, f"dedup broken: {len(lines)} lines"


def test_shadow_log_never_breaks_read_when_vectors_down(client, monkeypatch):
    import astor_memory.nest.embeddings as _emb_mod

    def _down(*a, **k):
        raise RuntimeError("vector stack down")

    monkeypatch.setattr(_emb_mod, "astor_get_embedding_model", _down)
    r, tmp = client
    rr = r.post("/v1/read", json={
        "query": "向量挂掉读路径照常",
        "user": "alice", "tier": "public", "top_k": 5,
    })
    assert rr.status_code == 200, rr.get_json()
    log = tmp / "logs" / "vector_trigger_shadow.jsonl"
    # Shadow swallows the failure — no line, but the read succeeded.
    if log.exists():
        import json
        lines = [l for l in log.read_text(encoding="utf-8").splitlines()
                 if l.strip() and "向量挂掉读路径照常" in l]
        assert lines == []
