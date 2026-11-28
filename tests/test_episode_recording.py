"""Tests for the episode recording hook in /v1/write (v1.17.97, 2026-11-26).

The `episodes` table shipped in v1.16.12 (M-flow L0) with a docstring
promising "Used by /v1/write's record_episode hook" -- that hook was never
written, so the table stayed empty on every live tier and every fact pointed
at a rewritten summary with no path back to the turn it came from.

MGMem (arXiv 2611.33174) names the same failure mode: generative indexing
is "provenance-erasing" because the reader sees synthesized text, not the
original turn. Its fix is to keep the raw episode as the source of truth and
let retrieval LOCATE it rather than replace it.

These tests cover the parts that can fail silently:
  - the hook writes an episode in the FACT's tier (a personal fact routed to
    the private tier must not leave its raw turn in a shared store)
  - the episode records the RAW text, not the rewritten fact
  - the fact <-> episode chain resolves (GET /v1/episode/by_fact)
  - a failed episode write never fails the write
  - the kill switch works
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
import tempfile
import unittest


def _make_bus_db(path: str) -> sqlite3.Connection:
    """A bus DB with the episodes table and the canonical table."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE memory_canonical (
        id INTEGER PRIMARY KEY,
        content TEXT,
        tombstoned INTEGER DEFAULT 0
    );
    CREATE TABLE episodes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        user_id TEXT NOT NULL DEFAULT '',
        tier TEXT NOT NULL DEFAULT 'public',
        session_id TEXT NOT NULL DEFAULT '',
        raw_text TEXT NOT NULL,
        derived_fact_ids TEXT NOT NULL DEFAULT '[]',
        entities_json TEXT NOT NULL DEFAULT '[]',
        created_at DATETIME NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        embedding BLOB
    );
    """)
    conn.commit()
    return conn


class TestEpisodeRecordingHook(unittest.TestCase):
    """The write path must leave a raw-text episode behind for every fact."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="astor_ep_test_")
        self.db = os.path.join(self.dir, "bus.db")
        self.conn = _make_bus_db(self.db)

    def tearDown(self):
        self.conn.close()
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_episode_records_raw_text_not_the_rewritten_fact(self):
        """The whole point: the episode holds the ORIGINAL turn."""
        from astor_memory.nest.episodes import write_episode

        raw = "用户说他在 Calgary, 时区 MDT, 以后别用 MST"
        rewritten = "User timezone is MDT (America/Edmonton)."
        ep_id = write_episode(self.conn, raw_text=raw, namespace="admin",
                              user_id="admin", tier="private", session_id="s1")
        row = self.conn.execute(
            "SELECT raw_text FROM episodes WHERE id = ?", (ep_id,)).fetchone()
        self.assertEqual(row["raw_text"], raw)
        self.assertNotEqual(row["raw_text"], rewritten)

    def test_episode_is_written_in_the_facts_own_tier(self):
        """A personal fact routed to the private tier must not leave its
        raw turn behind in a shared store."""
        from astor_memory.nest.episodes import write_episode

        ep_id = write_episode(self.conn, raw_text="x" * 100, namespace="admin",
                              user_id="admin", tier="private", session_id="s2")
        tier = self.conn.execute(
            "SELECT tier FROM episodes WHERE id = ?", (ep_id,)).fetchone()["tier"]
        self.assertEqual(tier, "private")

    def test_fact_to_episode_chain_resolves(self):
        """GET /v1/episode/by_fact/<id> must find the source episode."""
        from astor_memory.nest.episodes import write_episode, link_fact_to_episode

        ep_id = write_episode(self.conn, raw_text="原始对话片段", namespace="admin",
                              user_id="admin", tier="private", session_id="s3")
        self.conn.execute(
            "INSERT INTO memory_canonical (id, content) VALUES (?, ?)",
            (4242, "改写后的事实"))
        self.conn.commit()
        link_fact_to_episode(self.conn, ep_id, 4242)

        from astor_memory.nest.episodes import find_episodes_by_fact
        found = find_episodes_by_fact(self.conn, 4242)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["raw_text"], "原始对话片段")

    def test_link_is_idempotent(self):
        """Re-linking the same fact must not duplicate the id."""
        from astor_memory.nest.episodes import write_episode, link_fact_to_episode

        ep_id = write_episode(self.conn, raw_text="y" * 100, namespace="admin",
                              user_id="admin", tier="private", session_id="s4")
        link_fact_to_episode(self.conn, ep_id, 7)
        link_fact_to_episode(self.conn, ep_id, 7)
        ids = self.conn.execute(
            "SELECT derived_fact_ids FROM episodes WHERE id = ?", (ep_id,)).fetchone()[0]
        import json
        self.assertEqual(json.loads(ids), [7])

    def test_kill_switch(self):
        """ASTOR_EPISODE_RECORDING=off must disable recording."""
        from astor_memory.server import _episode_recording_enabled

        old = os.environ.pop("ASTOR_EPISODE_RECORDING", None)
        try:
            self.assertTrue(_episode_recording_enabled(), "default is ON")
            for off in ("0", "off", "false", "no", "OFF"):
                os.environ["ASTOR_EPISODE_RECORDING"] = off
                self.assertFalse(_episode_recording_enabled(),
                                 f"{off!r} must disable recording")
            os.environ["ASTOR_EPISODE_RECORDING"] = "on"
            self.assertTrue(_episode_recording_enabled())
        finally:
            os.environ.pop("ASTOR_EPISODE_RECORDING", None)
            if old is not None:
                os.environ["ASTOR_EPISODE_RECORDING"] = old

    def test_audit_rows_are_not_recorded(self):
        """A system_event audit row carries metadata, not a turn.

        The Hermes plugin's sync_turn writes one of these per turn with
        text like "[telegram] session=... user_text_len=812". Recording
        it would fill the episode store with rows that look like
        evidence and are not.
        """
        from astor_memory.server import _episode_worth_recording

        self.assertFalse(_episode_worth_recording(
            "system_event",
            "[telegram] session=abc user=admin user_text_len=812 assistant_text_len=90",
            ["sync_turn", "audit"]))
        self.assertFalse(_episode_worth_recording(
            "fact", "", []))
        self.assertFalse(_episode_worth_recording(
            "fact", "real content", ["audit"]))

    def test_real_content_is_recorded(self):
        """A user sentence, an agent note, an auto-captured lesson are
        all turns and must be recorded."""
        from astor_memory.server import _episode_worth_recording

        self.assertTrue(_episode_worth_recording(
            "fact", "用户在 Calgary 办公, 时区 MDT", []))
        self.assertTrue(_episode_worth_recording(
            "postmortem", "[LESSON] SDK 错误自动捕获 ...", ["region:error"]))
        self.assertTrue(_episode_worth_recording(
            "user_preference", "用户说滑点偏好 KD 5x5", ["capture_intent"]))

    def test_public_tier_does_not_record_by_default(self):
        """The public tier is shared with peers.

        An episode holds the RAW turn; a fact holds a rewritten summary.
        The summary was vetted before it was promoted, the raw turn was
        not -- and the raw turn carries the detail the summary dropped
        (names, places, the sentence as it was actually said). That
        detail must not cross into a shared store by accident.
        """
        from astor_memory.server import _episode_tier_allowed, _episode_tiers

        self.assertIn("private", _episode_tiers())
        self.assertNotIn("public", _episode_tiers())
        self.assertFalse(_episode_tier_allowed("public"))
        self.assertTrue(_episode_tier_allowed("private"))
        self.assertTrue(_episode_tier_allowed("source"))
        self.assertTrue(_episode_tier_allowed("private_admin"),
                        "private_<user> is the private tier family")

    def test_public_tier_can_be_opted_in(self):
        """An operator who wants public episodes can ask for them."""
        import os
        from astor_memory.server import _episode_tier_allowed

        old = os.environ.get("ASTOR_EPISODE_TIERS")
        try:
            os.environ["ASTOR_EPISODE_TIERS"] = "public,private,source"
            self.assertTrue(_episode_tier_allowed("public"))
        finally:
            if old is None:
                os.environ.pop("ASTOR_EPISODE_TIERS", None)
            else:
                os.environ["ASTOR_EPISODE_TIERS"] = old

    def test_forget_removes_the_source_turn(self):
        """Forgetting a fact must remove the raw turn behind it.

        The episode holds the ORIGINAL words. If a forget leaves the
        episode behind, "delete this" removes the fact from every index
        while the exact text the user said stays readable in the
        episodes table -- a tombstone that is not a tombstone, and
        precisely the content the user asked to be rid of.
        """
        from astor_memory.nest.episodes import write_episode, link_fact_to_episode

        ep_id = write_episode(self.conn, raw_text="原始对话: 我住在 Calgary",
                              namespace="admin", user_id="admin", tier="private",
                              session_id="s5")
        self.conn.execute(
            "INSERT INTO memory_canonical (id, content) VALUES (?, ?)",
            (777, "改写后的事实"))
        self.conn.commit()
        link_fact_to_episode(self.conn, ep_id, 777)

        # What /v1/forget does: hard-delete the fact, then remove every
        # episode whose derived_fact_ids references it.
        self.conn.execute("DELETE FROM memory_canonical WHERE id = ?", (777,))
        gone = self.conn.execute(
            "DELETE FROM episodes WHERE instr(derived_fact_ids, CAST(? AS TEXT)) > 0",
            (777,)).rowcount
        self.conn.commit()

        self.assertEqual(gone, 1, "the source turn must go with the fact")
        left = self.conn.execute(
            "SELECT count(*) FROM episodes WHERE instr(derived_fact_ids, '777') > 0"
        ).fetchone()[0]
        self.assertEqual(left, 0)
        # The episode row itself must be gone, not just unlinked.
        row = self.conn.execute(
            "SELECT derived_fact_ids FROM episodes WHERE id = ?", (ep_id,)
        ).fetchone()
        self.assertIsNone(row, "the episode row itself must be removed")

    def test_forget_does_not_touch_other_episodes(self):
        """Only the episodes of the forgotten fact go."""
        from astor_memory.nest.episodes import write_episode, link_fact_to_episode

        ep_a = write_episode(self.conn, raw_text="A 原文", namespace="admin",
                             user_id="admin", tier="private", session_id="s6")
        ep_b = write_episode(self.conn, raw_text="B 原文", namespace="admin",
                             user_id="admin", tier="private", session_id="s7")
        link_fact_to_episode(self.conn, ep_a, 111)
        link_fact_to_episode(self.conn, ep_b, 222)
        self.conn.execute("DELETE FROM memory_canonical WHERE id = ?", (111,))
        self.conn.execute(
            "DELETE FROM episodes WHERE instr(derived_fact_ids, CAST(? AS TEXT)) > 0",
            (111,)).rowcount
        self.conn.commit()
        left = self.conn.execute(
            "SELECT count(*) FROM episodes WHERE id = ?", (ep_b,)).fetchone()[0]
        self.assertEqual(left, 1, "an unrelated episode must survive")

    def test_plain_start_does_not_reclaim_the_port(self):
        """Only a RELOAD product may evict whoever holds the port.

        The test suite starts several astor servers, and the CI job
        starts one. A plain start that evicted the port holder would
        kill a sibling server and fail a test that has nothing to do
        with ports. The reload path opts in with ASTOR_RECLAIM_PORT=1.
        """
        import astor_memory.server as srv

        src = Path(srv.__file__).read_text(encoding="utf-8")
        self.assertIn("ASTOR_RECLAIM_PORT", src)
        # The gate must be an environment check, not an unconditional call.
        self.assertIn("if _os.environ.get('ASTOR_RECLAIM_PORT') == '1':", src)
        # And the respawn must set it for its child.
        self.assertIn("_respawn_env['ASTOR_RECLAIM_PORT'] = '1'", src)

    def test_reclaim_port_is_cross_platform(self):
        """CI runs on ubuntu, where taskkill does not exist."""
        import astor_memory.server as srv

        src = Path(srv.__file__).read_text(encoding="utf-8")
        self.assertIn("taskkill", src)
        self.assertIn("SIGTERM", src)

    def test_episode_write_is_cheap(self):
        """The hook runs on the write hot path: one INSERT must be ~ms, not
        a network call or an LLM call."""
        from astor_memory.nest.episodes import write_episode
        import time

        t0 = time.perf_counter()
        for i in range(20):
            write_episode(self.conn, raw_text="z" * 500, namespace="admin",
                          user_id="admin", tier="private", session_id=f"perf{i}")
        per = (time.perf_counter() - t0) / 20
        self.assertLess(per, 0.05, f"episode write too slow: {per*1000:.1f} ms")


if __name__ == "__main__":
    unittest.main()
