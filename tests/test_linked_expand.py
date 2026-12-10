"""v1.17.109: linked-fact expansion (_linked_expand).

Unit-tested directly rather than through /v1/read/multi: the helper's whole
job is the cosine band + dead-parent filter, and driving it through retrieval
would make the assertions depend on the ranker instead.

Each test is an anti-proof for the others: expansion fires when a link is in
band, never resurrects a tombstoned parent, and ignores out-of-band links.
"""
from __future__ import annotations

import sqlite3

import numpy as np
import pytest

from astor_memory._internal.acl import astor_init_acl
from astor_memory._internal.acl_layout import get_db_path, Tier
from astor_memory.bus.schema import astor_init_schema
from astor_memory.bus.store import astor_bus
from astor_memory.nest import astor_nest


def _unit(*pairs):
    v = np.zeros(1024, dtype=np.float32)
    for i, val in pairs:
        v[i] = val
    n = np.linalg.norm(v)
    return v / n if n else v


def _at_cosine(c):
    """Unit vector whose cosine with _unit((0, 1.0)) is exactly c."""
    return _unit((0, c), (1, float(np.sqrt(1 - c ** 2))))


@pytest.fixture
def scope(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTOR_DIR", str(tmp_path / "astor_linked"))
    p = get_db_path(Tier.PUBLIC.value, "bus", None)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=5)
    astor_init_schema(conn)
    conn.close()
    astor_init_acl(actor='admin:admin', role='admin', tier='public')
    return astor_bus(tier=Tier.PUBLIC.value, user_id=None), astor_nest(tier='public', user_id=None)


def _seed(bus, nest, content, cosine):
    eid = bus.append_event(namespace='/t', agent_id='pytest', source='rest',
                           action='write', content=content, metadata={})
    cid = bus.insert_candidate(event_id=eid, namespace='/t', content=content,
                               kind='fact', confidence=0.9, importance=0.7)
    fid = bus.promote_candidate(candidate_id=cid, promoted_by='pytest', user_id=None,
                                tier='public', visibility='commons', scope_type='long_term')
    nest.conn.execute("DELETE FROM embeddings WHERE fact_id = ?", (int(fid),))
    nest.conn.execute(
        "INSERT INTO embeddings (fact_id, embedding, model_name, dim) VALUES (?, ?, 'test', 1024)",
        (int(fid), _at_cosine(cosine).tobytes()))
    nest.conn.commit()
    return fid


def _link(bus, child, parents):
    bus.conn.execute("UPDATE memory_canonical SET parent_fact_ids = ? WHERE id = ?",
                     (str(list(parents)), int(child)))
    bus.conn.commit()


def _tombstone(bus, fid):
    bus.conn.execute("UPDATE memory_canonical SET tombstoned = 1 WHERE id = ?", (int(fid),))
    bus.conn.commit()


def _expand(ranked):
    from astor_memory.server import _linked_expand
    return [k[2] for k, _ in _linked_expand(ranked)]


def test_in_band_link_is_expanded(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    twin = _seed(bus, nest, 'same fact, other wording', 0.96)
    _link(bus, anchor, [twin])
    assert twin in _expand([(('public', None, anchor), 1.0)])


def test_tombstoned_parent_is_never_resurrected(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    dead = _seed(bus, nest, 'retired fact', 0.96)
    _link(bus, anchor, [dead])
    _tombstone(bus, dead)
    assert dead not in _expand([(('public', None, anchor), 1.0)])


def test_below_band_link_is_ignored(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    noise = _seed(bus, nest, 'same topic, different fact', 0.88)
    _link(bus, anchor, [noise])
    assert noise not in _expand([(('public', None, anchor), 1.0)])


def test_near_duplicate_above_band_is_ignored(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    dup = _seed(bus, nest, 'near identical restatement', 0.99)
    _link(bus, anchor, [dup])
    assert dup not in _expand([(('public', None, anchor), 1.0)])


def test_expansion_is_capped(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    twins = [_seed(bus, nest, f'variant {i}', 0.96) for i in range(5)]
    _link(bus, anchor, twins)
    out = _expand([(('public', None, anchor), 1.0)])
    added = [x for x in out if x != anchor]
    assert len(added) <= 2, f"cap of 2 exceeded: {added}"


def test_unlinked_fact_expands_to_nothing(scope):
    bus, nest = scope
    anchor = _seed(bus, nest, 'lonely fact', 1.0)
    assert _expand([(('public', None, anchor), 1.0)]) == [anchor]


def test_personal_row_in_public_tier_is_not_expanded(scope):
    """A personal row in the public tier must not ride in on a link.

    The live public bus holds only commons rows today, so this is defence in
    depth: enrich already filters, but the helper must not depend on that.
    """
    bus, nest = scope
    anchor = _seed(bus, nest, 'anchor fact', 1.0)
    personal = _seed(bus, nest, 'personal note in public tier', 0.96)
    _link(bus, anchor, [personal])
    bus.conn.execute("UPDATE memory_canonical SET visibility = 'personal' WHERE id = ?",
                     (int(personal),))
    bus.conn.commit()
    assert personal not in _expand([(('public', None, anchor), 1.0)])
