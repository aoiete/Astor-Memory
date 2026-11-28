"""The embedding health number must be the LIVE one.

`embedding_failed.total` counts every failure ever recorded in
audit_log. Those rows are never deleted, so the count never falls: on
the live host it read 103 while nothing at all was broken, and the
dashboard warned about it forever.

What can answer "is anything broken now?" is:

  cascade_pending          rows in cascade_state still waiting for a
                           replay
  facts_missing_embedding  live facts with no vector in the nest store,
                           i.e. content the semantic index cannot reach

These tests pin that the live numbers are present, that they are
computed rather than copied from the cumulative count, and that the
dashboard judges health by them.

2026-11-28.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from astor_memory.dashboard_data import (  # noqa: E402
    _active_embedding_state,
    _summarize_embedding_failures,
)


def _bus_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path))
    con.executescript("""
    CREATE TABLE audit_log (
        id INTEGER PRIMARY KEY,
        ts TEXT,
        event TEXT,
        actor TEXT,
        target_type TEXT,
        target_id INTEGER,
        old_state TEXT,
        new_state TEXT,
        reason TEXT,
        metadata TEXT,
        severity TEXT
    );
    CREATE TABLE cascade_state (
        id INTEGER PRIMARY KEY,
        status TEXT,
        fact_id INTEGER,
        tier TEXT
    );
    CREATE TABLE memory_canonical (
        id INTEGER PRIMARY KEY,
        content TEXT,
        tombstoned INTEGER DEFAULT 0
    );
    """)
    return con


def test_the_live_numbers_are_present_and_small():
    """A clean store reports zero live breakage, whatever the audit says."""
    with tempfile.TemporaryDirectory() as td:
        con = _bus_db(Path(td) / "bus.db")
        cu = con.cursor()
        # Three old failures, all already replayed.
        for i in range(3):
            cu.execute(
                "INSERT INTO audit_log (ts, event, metadata, severity) VALUES (?,?,?,?)",
                (f"2026-01-0{i+1}T00:00:00Z", "embedding_failed",
                 '{"error": "old failure", "queued_for_replay": true}', "info"),
            )
        con.commit()

        s = _summarize_embedding_failures(cu)
        assert s["total"] == 3, "the cumulative count should still see all three"
        assert s["total_is_cumulative"] is True
        assert s["active"]["cascade_pending"] == 0
        assert s["active"]["facts_missing_embedding"] == 0
        assert s["last_failure"] == "2026-01-03"
        assert s["active"]["last_failure"] == "2026-01-03"
        con.close()


def test_a_pending_replay_row_is_reported():
    """A row still waiting for a replay is live breakage."""
    with tempfile.TemporaryDirectory() as td:
        con = _bus_db(Path(td) / "bus.db")
        cu = con.cursor()
        cu.execute("INSERT INTO cascade_state (status, fact_id, tier) VALUES ('pending', 5, 'private')")
        cu.execute("INSERT INTO cascade_state (status, fact_id, tier) VALUES ('succeeded', 6, 'private')")
        con.commit()

        act = _active_embedding_state(cu)
        assert act["cascade_pending"] == 1
        assert act["facts_missing_embedding"] == 0
        con.close()


def test_live_facts_without_a_vector_are_counted():
    """A live fact with no embedding is content the index cannot reach."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        bus = root / "users" / "u1" / "memory" / "astor_bus_u1.db"
        nest = root / "users" / "u1" / "memory" / "astor_nest_u1.db"
        bus.parent.mkdir(parents=True, exist_ok=True)
        con = _bus_db(bus)
        cu = con.cursor()
        cu.execute("INSERT INTO memory_canonical (id, content, tombstoned) VALUES (1, 'has a vector', 0)")
        cu.execute("INSERT INTO memory_canonical (id, content, tombstoned) VALUES (2, 'no vector', 0)")
        cu.execute("INSERT INTO memory_canonical (id, content, tombstoned) VALUES (3, 'dead', 1)")
        con.commit()

        nc = sqlite3.connect(str(nest))
        nc.execute("CREATE TABLE embeddings (fact_id INTEGER, embedding BLOB)")
        nc.execute("INSERT INTO embeddings (fact_id) VALUES (1)")
        nc.commit()
        nc.close()

        act = _active_embedding_state(cu, root, "u1")
        assert act["nest_db_found"] is True
        assert act["live_facts"] == 2, "the tombstoned row is not live"
        assert act["facts_missing_embedding"] == 1, (
            "exactly one live fact has no vector"
        )
        con.close()


def test_the_dashboard_judges_health_by_the_live_numbers():
    """The dashboard must not colour the panel by the cumulative count."""
    app_js = (REPO / "astor_memory" / "dashboard" / "app.js").read_text(encoding="utf-8")
    assert "emb.total > 0" not in app_js, (
        "the dashboard still judges embedding health by the cumulative "
        "count, which never falls -- it warns forever about failures "
        "that were replayed and fixed"
    )
    assert "cascade_pending" in app_js and "facts_missing_embedding" in app_js, (
        "the dashboard does not read the live embedding numbers"
    )


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
