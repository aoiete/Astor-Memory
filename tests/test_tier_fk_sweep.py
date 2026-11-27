"""Tests for the tier-wide foreign-key sweep (v1.17.80, 2026-11-26).

/v1/health/diagnose used to open exactly ONE bus DB
(users/<user>/memory/astor_bus_<user>.db). On a real host the source tier
held 6275 of 6617 FK violations -- 95% of them in a database no health check
ever opened, so 133 live defects there could not raise ship_c_warn.

The sweep applies the same four-way split (legacy / sentinel / defect) to
every tier and reports which DB each bucket came from.

These tests build a temp 9-db layout and assert the split, so a regression
that collapses the buckets (the v1.17.37 bug: subtracting violation LINES
from row counts) fails here instead of silently re-arming a permanent warn.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from astor_memory.server import _astor_fk_tier_sweep  # noqa: E402


BUS_SCHEMA = """
CREATE TABLE memory_canonical (
    id INTEGER PRIMARY KEY,
    candidate_id INTEGER,
    event_id INTEGER,
    tombstoned INTEGER DEFAULT 0,
    content TEXT,
    FOREIGN KEY (candidate_id) REFERENCES memory_candidates(id),
    FOREIGN KEY (event_id) REFERENCES events(id)
);
CREATE TABLE memory_candidates (
    id INTEGER PRIMARY KEY,
    event_id INTEGER,
    content TEXT,
    FOREIGN KEY (event_id) REFERENCES events(id)
);
CREATE TABLE events (
    id INTEGER PRIMARY KEY,
    content TEXT
);
"""


def _make_bus(path: str, rows: list[tuple], parents: list[tuple] | None = None) -> None:
    """Create a bus DB with the given (id, candidate_id, event_id, tombstoned).

    ``parents`` seeds the parent tables: (candidate_id, event_id) pairs create a
    memory_candidates row, and (event_id,) pairs create an events row.
    """
    conn = sqlite3.connect(path)
    conn.executescript(BUS_SCHEMA)
    conn.executemany(
        "INSERT INTO memory_canonical (id, candidate_id, event_id, tombstoned, content) "
        "VALUES (?, ?, ?, ?, 'x')",
        rows,
    )
    for p in parents or []:
        if len(p) == 2:
            conn.execute("INSERT OR IGNORE INTO memory_candidates (id, event_id, content) "
                         "VALUES (?, ?, 'x')", p)
        else:
            conn.execute("INSERT OR IGNORE INTO events (id, content) VALUES (?, 'x')", (p[0],))
    conn.commit()
    conn.close()


class TestTierFkSweep(unittest.TestCase):
    """The sweep must find defects in tiers the single-DB path never opens."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="astor_fk_sweep_")

    def tearDown(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def _write(self, tier: str, name: str, rows: list[tuple],
               parents: list[tuple] | None = None) -> None:
        """parents: [(candidate_id, event_id), ...] and [(event_id,), ...] to seed
        the parent tables so a row can be genuinely clean."""
        d = os.path.join(self.root, tier, "memory")
        os.makedirs(d, exist_ok=True)
        _make_bus(os.path.join(d, name), rows, parents or [])

    def test_defect_in_untouched_tier_is_found(self):
        """The regression this sweep exists for: a defect in the SOURCE tier,
        which the per-user diagnose path never opened."""
        # admin tier: clean -- its parents exist.
        self._write("users/admin", "astor_bus_admin.db", [(1, 1, 1, 0)],
                    parents=[(1, 1), (1,)])
        # source tier: one live row whose parents are absent -> a real defect.
        self._write("source", "astor_bus_source.db", [(10, 999, 888, 0)])

        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 1,
                         "a live defect in the source tier must be counted")
        self.assertIn("source", r["by_database"])
        self.assertEqual(r["by_database"]["source"]["defect"], 1)
        # A clean database has no entry in by_database (that map only lists
        # databases WITH violations); the full list of scanned DBs is in
        # "databases".
        self.assertNotIn("admin", r["by_database"])
        self.assertIn("admin", r["databases"])

    def test_tombstoned_row_is_legacy_not_defect(self):
        """A tombstoned row can never be recalled -> historical residue."""
        self._write("source", "astor_bus_source.db", [(10, 999, 888, 1)])
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 0)
        self.assertEqual(r["legacy_rows"], 1)

    def test_text_sentinel_fk_is_sentinel_not_defect(self):
        """'from_public:1198' is a cross-tier promotion marker, not a missing
        parent (v1.17.37)."""
        self._write("users/admin", "astor_bus_admin.db",
                    [(1, "from_public:1198", "migrated:public:_:long_term:abc", 0)])
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 0)
        self.assertEqual(r["sentinel_rows"], 1)

    def test_buckets_count_rows_not_violation_lines(self):
        """One canonical row can trip TWO FK constraints (candidate_id AND
        event_id), so violation LINES (2) != unique rows (1). The buckets must
        count rows -- this was the v1.17.37 bug that reported a non-zero
        defect count."""
        self._write("source", "astor_bus_source.db", [(10, 999, 888, 0)])
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["violation_lines"], 2, "two FK constraints violated")
        self.assertEqual(r["rows"], 1, "but only ONE canonical row")
        self.assertEqual(r["live_defect_total"], 1)

    def test_backup_copies_are_not_scanned(self):
        """A backup is a snapshot, not live state."""
        d = os.path.join(self.root, "source", "memory")
        os.makedirs(d, exist_ok=True)
        _make_bus(os.path.join(d, "astor_bus_source.db"), [(10, 999, 888, 0)])
        bd = os.path.join(self.root, "backup", "pre-x", "memory")
        os.makedirs(bd, exist_ok=True)
        _make_bus(os.path.join(bd, "astor_bus_source.db"), [(20, 111, 222, 0)])
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 1,
                         "only the live DB counts, not the backup copy")

    def test_empty_layout_is_not_an_error(self):
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 0)
        self.assertEqual(r["databases_checked"], 0)

    def test_public_tier_is_covered(self):
        self._write("public", "astor_bus_public.db", [(5, 77, 88, 0)])
        r = _astor_fk_tier_sweep(self.root, "admin")
        self.assertEqual(r["live_defect_total"], 1)
        self.assertEqual(r["by_database"]["public"]["defect"], 1)


if __name__ == "__main__":
    unittest.main()
