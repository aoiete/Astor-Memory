"""A fact routed to the private tier must keep its episode with it.

The write path chooses the tier BEFORE the facts are extracted. A fact
whose content the visibility classifier calls `personal` is then
written into the CALLER'S OWN PRIVATE BUCKET, not the tier the caller
asked for -- `_private_target()` opens a different database.

The episode and the fact<->episode link have to follow the FACT, not
the request. The episode is written through `_f_bus.conn` (the fact's
own bus), but the link was originally written through `bus.conn` (the
caller's requested tier). When those differ -- a `tier=public` write
whose content turns out to be personal -- the link landed in a
database that does not hold the episode, so `link_fact_to_episode`
found nothing to update and the fact silently lost its trail back to
the turn it came from.

This test writes personal content through `tier=public` and asserts
all three land together in the private bucket, with the link made.

Skipped when there is no live server to write to.

2026-11-28.
"""

from __future__ import annotations

import json
import os
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

SERVER = os.environ.get("ASTOR_SERVER", "")

# Personal without hard PII: a block policy rejects phone/email/address
# strings outright, and those never reach the visibility classifier.
PERSONAL_TEXT = ("ROUTING-PROBE-TEST: 我家的地址在 Calgary 的 Main Street, "
                  "我女儿 Freya 的学校在这附近")


def _post(path: str, body: dict, timeout: int = 45):
    req = urllib.request.Request(
        f"{SERVER}{path}",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode()
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:300]
    except Exception as e:
        return 0, str(e)[:200]


def test_a_routed_fact_keeps_its_episode_and_link():
    import pytest

    if not SERVER:
        pytest.skip("ASTOR_SERVER not set -- no live server to write to")

    st, d = _post("/v1/write", {
        "text": PERSONAL_TEXT, "kind": "fact", "tier": "public",
        "user": "admin", "user_id": "admin", "importance": 0.5,
    })
    if st != 200 or not isinstance(d, dict) or not d.get("fact_ids"):
        pytest.skip(f"the write did not land ({st}: {str(d)[:120]})")

    fid = d["fact_ids"][0]
    try:
        # The fact was classified personal, so it went to the private
        # bucket. Read it back from there.
        st2, r2 = _post("/v1/read", {
            "query": "ROUTING-PROBE-TEST Calgary Freya 学校",
            "tier": "private", "user": "admin",
            "include_episodes": True, "top_k": 10,
        })
        assert st2 == 200, f"read failed: {st2}"
        hits = [x for x in (r2.get("results") or []) if x.get("fact_id") == fid]
        assert hits, (
            f"the routed fact {fid} is not readable from the private tier "
            "-- if this content no longer counts as personal, the premise "
            "of the test changed"
        )
        ep = hits[0].get("source_episode")
        assert ep, (
            f"fact {fid} came back without a source_episode -- the "
            "fact<->episode link was written through the wrong bus, so "
            "the fact lost its trail back to the turn"
        )
        assert ep.get("raw_text"), "the episode carries no raw_text"
        assert PERSONAL_TEXT[:20] in ep["raw_text"], (
            "the episode's raw_text is not the text that was written"
        )
    finally:
        _post("/v1/forget", {"fact_id": fid, "tier": "private", "user_id": "admin"})


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
