"""An embedding failure must record where it came from.

`embedding_failed` audit rows used to carry only `str(e)`. On the live
host 62 of the 103 rows say the same thing -- "'NoneType' object has
no attribute 'execute'" -- and because no stack was stored, the cause
of the largest single class of embedding failure is unrecoverable: the
rows are permanent, and the error string names no file, no line and no
function.

The audit row now carries the tail of the traceback, so the next
failure of this kind can be traced to a line.

2026-11-28.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from astor_memory.bus.store import AstorBus  # noqa: E402


def _bus(tmp: Path) -> AstorBus:
    # AstorBus applies the schema itself when it opens the file.
    return AstorBus(tmp / "bus.db")


def test_an_embedding_failure_records_its_traceback(monkeypatch, tmp_path):
    """Make the embedding step fail, then read the audit row back."""
    import astor_memory.nest as nest_mod

    class _BrokenNest:
        def store(self, fact_id, content):
            raise RuntimeError("embedding backend is down")

    monkeypatch.setattr(nest_mod, "astor_nest", lambda *a, **k: _BrokenNest())

    bus = _bus(tmp_path)
    eid = bus.append_event(namespace="test", agent_id="tester", source="test",
                            action="say", content="a turn that produced a fact")
    cid = bus.insert_candidate(event_id=eid, namespace="test",
                               content="a fact that will not embed", kind="fact")
    bus.promote_candidate(cid, promoted_by="test", tier="public",
                           visibility="commons")

    con = sqlite3.connect(str(tmp_path / "bus.db"))
    rows = con.execute(
        "SELECT metadata FROM audit_log WHERE event='embedding_failed'"
    ).fetchall()
    con.close()

    assert rows, "the embedding failure was not audited at all"
    meta = json.loads(rows[0][0])
    assert meta.get("error"), "the error string is missing"
    assert "traceback" in meta, (
        "the audit row carries no traceback -- a failure would again be "
        "untraceable to a file and a line"
    )
    tb = meta["traceback"]
    assert "RuntimeError" in tb, "the traceback does not name the exception"
    assert "store.py" in tb or "test_embedding" in tb, (
        "the traceback has no file in it -- it is not a stack"
    )
    assert len(tb) <= 800, "the traceback is not bounded"


def test_the_traceback_does_not_leak_the_whole_store(monkeypatch):
    """The tail is bounded: a deep stack must not bloat the audit row."""
    import astor_memory.nest as nest_mod

    def _deep(n):
        if n == 0:
            raise RuntimeError("deep failure")
        return _deep(n - 1)

    class _BrokenNest:
        def store(self, fact_id, content):
            _deep(40)

    monkeypatch.setattr(nest_mod, "astor_nest", lambda *a, **k: _BrokenNest())

    d = Path(_tmpdir())
    bus = _bus(d)
    eid = bus.append_event(namespace="test", agent_id="tester", source="test",
                            action="say", content="another turn")
    cid = bus.insert_candidate(event_id=eid, namespace="test",
                               content="another unembeddable fact", kind="fact")
    bus.promote_candidate(cid, promoted_by="test", tier="public",
                           visibility="commons")

    con = sqlite3.connect(str(d / "bus.db"))
    meta = json.loads(con.execute(
        "SELECT metadata FROM audit_log WHERE event='embedding_failed'"
    ).fetchone()[0])
    con.close()
    assert len(meta["traceback"]) <= 800


def _tmpdir() -> str:
    import tempfile
    d = tempfile.mkdtemp(prefix="astor_tb_")
    return d


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
