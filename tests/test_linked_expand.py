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


# --- v1.17.112: the 0.90-0.95 second band -------------------------------

def test_second_band_expands_when_numbers_and_length_agree(scope):
    """0.90-0.95 + same numbers + similar length = restatement, expand it."""
    bus, nest = scope
    anchor = _seed(bus, nest, 'alpha build 12 failed at step 2048, batch 100 dropped', 1.0)
    twin = _seed(bus, nest, 'alpha build 12 stopped at step 2048, batch 100 was dropped', 0.93)
    _link(bus, anchor, [twin])
    assert twin in _expand([(('public', None, anchor), 1.0)])


def test_second_band_rejects_different_numbers(scope):
    """Same topic, different numbers = different fact. Must not expand.

    The live bus has pairs like this with opposite conclusions; expanding
    them would put a contradicting fact next to its anchor.
    """
    bus, nest = scope
    anchor = _seed(bus, nest, 'widget run 335 cycles 1701 seconds 50665 rows total 110403', 1.0)
    other = _seed(bus, nest, 'gadget run 43 cycles 268 seconds 6696 rows total 14658', 0.93)
    _link(bus, anchor, [other])
    assert other not in _expand([(('public', None, anchor), 1.0)])


def test_second_band_rejects_wildly_shorter_candidate(scope):
    """A much shorter candidate is a summary of something else, not a restatement."""
    bus, nest = scope
    anchor = _seed(bus, nest, 'widget layout: 3 tiers x 3 stores, each node keeps bus+nest+forge, '
                               'shared tier is visible, owned tier is isolated, raw tier keeps evidence', 1.0)
    short = _seed(bus, nest, 'widget is 9 DBs', 0.93)
    _link(bus, anchor, [short])
    assert short not in _expand([(('public', None, anchor), 1.0)])


def test_second_band_allows_text_without_numbers(scope):
    """No numbers on either side is not evidence against; fall through to length."""
    bus, nest = scope
    anchor = _seed(bus, nest, 'the operator writes in French, reply in French', 1.0)
    twin = _seed(bus, nest, 'the operator talks to the agent in French and wants French back', 0.93)
    _link(bus, anchor, [twin])
    assert twin in _expand([(('public', None, anchor), 1.0)])
