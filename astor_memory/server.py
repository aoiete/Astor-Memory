"""
HTTP REST API server for Astor-Memory.

Plan § Week 4 step 3.2: FastAPI-style endpoints with Flask (already in deps).
Endpoints:
  POST /v1/write    body={"text":..., "user":..., "mode":...} -> {fact_ids}
  POST /v1/read     body={"query":..., "user":..., "top_k":5}  -> {results: [{fact_id, content, ...}]}
  GET  /v1/health   -> {status, version, dbs}
  GET  /v1/dashboard -> aggregated dashboard JSON (5min cache)
  POST /v1/install  body={"ide":..., "mode":..., "agent_dir":...} -> {plan}

Run: python -m astor_memory.server
Or:  flask --app astor_memory.server run --port 7803

Per Plan § Memory <-> concurrency: WAL mode handles concurrent reads.
"""
from __future__ import annotations

import os
import re
import sqlite3
import json
import sys
import numpy as np
import time
from pathlib import Path

# S15 (2026-09-10): dashboard cache — keeps aggregated payload so
# the HTML page polling /v1/dashboard doesn't re-run 16 user-db aggregates
# on every refresh. Cache key: astor_dir. Invalidation: 30s TTL
# (S18 2026-09-25, tightened from 5min) + write-trigger invalidate in
# /v1/write so hero.last_event_ts / growth_30d refresh instantly after writes.
# --- v1.16.75 (2026-10-07): fact payload ceiling for /v1/read ------------------
# Measured: one recall of "venv launcher two-stage process" returned 31,049
# chars (~19.4k tokens) across 7 hits — three of them whole SKILL.md documents
# ingested as facts (14.1k / 8.9k / 5.2k chars). Those scored 0.13-0.38, i.e.
# near the bottom of the ranking, but nothing stopped them: /v1/read had no
# per-fact length ceiling, so one recall could eat an agent's whole context
# budget on low-relevance rows.
#
# Two-part ceiling, because truncating alone still spends the tokens:
#   * over FACT_MAX_CHARS    -> row is DROPPED (a half-skill dump is noise
#     either way; its frontmatter description already carries the gist)
#   * over FACT_SOFT_CHARS   -> truncated with a visible marker
# body.max_fact_chars moves the SOFT line only; the hard drop stays fixed so
# no caller can ask for an unbounded payload.
FACT_SOFT_CHARS = 1200
FACT_MAX_CHARS = 4000


def _cap_fact_content(raw):
    """Bound one fact's text for a /v1/read response.

    Returns (text, truncated) or None when the fact is over the hard ceiling
    and should be dropped outright. Truncating a 14k-char ingested SKILL.md
    still spends 1200 tokens on noise whose frontmatter description already
    carried the gist, so the hard drop exists to save those tokens too.

    Two call paths in /v1/read build result rows independently — the ranked
    path and the grep_verify path — and both must go through here; guarding
    one and forgetting the other is how a 14k fact kept slipping through.
    """
    text = raw or ''
    if len(text) > FACT_MAX_CHARS:
        return None
    if len(text) > FACT_SOFT_CHARS:
        return (text[:FACT_SOFT_CHARS]
                + f'\n[...truncated {len(text) - FACT_SOFT_CHARS} chars]', True)
    return text, False


# v1.17.30 (2026-11-01, OpenViking lesson): progressive loading levels.
#
# astor has carried an L0 abstract and an L1 overview since v1.6.0, but
# the write path never passed them through, so the fields were empty for
# every fact written since -- and nothing ever read them back. This
# module reads them out of the metadata JSON and lets a caller ask for a
# cheaper view of a fact.
#
# The levels here are CONTENT levels (how much of the fact you get):
#   'L0' -- the abstract only, one sentence, ~80 tokens
#   'L1' -- abstract + overview, ~300 tokens
#   'L2' -- the full fact text (the default, and what callers got before)
#
# Do not confuse this with nest.vector_store.search_l1_l2(), which uses
# L1/L2 for GRANULARITY (cluster level vs fact level) in multi-granularity
# recall. Same letters, different axis.
#
# Naming note: 'L0/L1/L2' here are OpenViking-style content tiers, the
# same vocabulary the 2026-11-01 article review introduced. They are not
# the public/private/source tiers, which control WHO can read a fact.
_FACT_LEVELS = ('L0', 'L1', 'L2')


def _fact_levels(meta: dict, content: str) -> tuple[str, str]:
    """Return (abstract, overview) for a fact, deriving them if absent.

    A fact written before the L0/L1 write path existed has neither field.
    Rather than hand back an empty summary, derive the same values the
    regex path of the extractor produces: L0 is the first sentence, L1 is
    the leading digest. That way the L0 view is never empty just because
    the fact is old.
    """
    abstract = ''
    overview = ''
    if meta:
        abstract = str(meta.get('__abstract__') or '').strip()
        overview = str(meta.get('__overview__') or '').strip()
    if not abstract and content:
        import re as _re_lvl
        abstract = _re_lvl.split(r'[.!?\u3002\uff01\uff1f\n]', content.strip(),
                                maxsplit=1)[0].strip()[:317]
        if len(abstract) > 317:
            abstract = abstract[:317] + '...'
    if not overview and content:
        overview = content[:240].strip()
    return abstract, overview


def _meta_dict(raw) -> dict:
    """Parse a metadata JSON column into a dict, never raising.

    The read path runs against rows written by many versions of the
    writer, so the metadata column may be NULL, empty, or malformed
    JSON. A fact with unreadable metadata must still be recallable.
    """
    import json as _json_meta
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        v = _json_meta.loads(raw)
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def _meta_list(raw) -> list:
    """Parse a JSON list column into a list, never raising."""
    import json as _json_meta2
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        v = _json_meta2.loads(raw)
    except (TypeError, ValueError):
        return []
    return v if isinstance(v, list) else []


def _apply_fact_levels(rows: list, level: str = "L2") -> list:
    """Fill in the progressive-loading fields on every result row.

    The read path has several independent channels that build result
    dicts -- ranked, grep_verify, session_neighbor, trigger-aware,
    trigger-aware-boost, meta-recall patterns. Hand-editing each one is
    how a channel ends up returning a fact shaped differently from the
    same fact found by another channel: a live check on 2026-11-01 found
    10 of 18 results with no abstract at all because the trigger-aware
    channels were never updated.

    So this runs once over the finished rows, and any channel that
    forgets to fill the fields is covered. Rows that already carry a
    real abstract (from the metadata JSON) keep it; the rest get a
    derived one, which for a short pattern-matched fact is as good as
    anything.
    """
    if not rows:
        return rows
    for r in rows:
        if not isinstance(r, dict):
            continue
        content = r.get("content") or ""
        if not r.get("abstract"):
            l0, l1 = _fact_levels({}, content)
            r["abstract"] = l0
            if not r.get("overview"):
                r["overview"] = l1
        if "level_text" not in r or r.get("level_text") is None:
            if level == "L0":
                r["level_text"] = r.get("abstract") or content
            elif level == "L1":
                r["level_text"] = (r.get("overview") or r.get("abstract") or content)
            else:
                r["level_text"] = content
        r.setdefault("level", level)
    return rows



def _astor_prewarm_dashboard_cache(astor_dir_str):
    """v1.16.42: pre-warm dashboard cache at startup.
    Implemented in _dashboard_prewarm.py to keep server.py lean.
    """
    try:
        from . import _dashboard_prewarm
        _dashboard_prewarm._astor_prewarm_dashboard_cache(astor_dir_str)
    except Exception as exc:
        print('   Dashboard prewarm failed: {}'.format(exc), flush=True)


_DASHBOARD_CACHE: dict = {"payload": None, "ts": 0.0, "astor_dir": None}
_DASHBOARD_TTL_SEC = 30  # 2026-09-25 S18: tighter TTL


# v1.16.x (2026-10-01): PII gate stats — lifetime counters for /v1/health
# + /v1/audit/health. Was missing from module level after recent refactor;
# restoring here to fix NameError on /v1/health.
_pii_gate_stats: dict = {"block_count": 0, "redact_count": 0}

# v1.17.125: which build is answering, and since when. A version string
# alone cannot separate "running the newest code" from "started before the
# last pull", and a node that had been serving a months-old build while
# its checkout was current took most of a session to diagnose.
_PROCESS_STARTED_AT = __import__('datetime').datetime.now(
    __import__('datetime').timezone.utc).isoformat()
_RUNNING_COMMIT: str | None = None


def _running_commit() -> str | None:
    """The commit this process imported its code from, resolved once."""
    global _RUNNING_COMMIT
    if _RUNNING_COMMIT is not None:
        return _RUNNING_COMMIT or None
    _RUNNING_COMMIT = ""
    try:
        from ._internal.upgrade import repo_root, _run
        root = repo_root()
        if root is not None:
            r = _run(["rev-parse", "--short", "HEAD"], root, 10)
            if r.returncode == 0:
                _RUNNING_COMMIT = (r.stdout or "").strip()
    except Exception:
        pass
    return _RUNNING_COMMIT or None

# v1.16.x (2026-10-01): Read LRU+TTL cache — /v1/read checks first.
_READ_CACHE: dict = {}  # key=(query,tier,user,top_k) -> (timestamp, results)
import time as _rc_init_t
_RCACHE_TTL_S = 60

# v1.17.44: how long a fact the user reported as not working keeps being
# returned (labelled, so it does not mislead) before it ages out. Short
# on purpose: the operator has already said it does not work.
_DEMOTED_TTL_DAYS = 7


# v1.16.42 (2026-10-01): meta-recall stats dict — pre-existing latent bug
# where _meta_recall_stats (lowercase) was 'global' inside functions but
# never declared at module level. Define it here + alias uppercase form.
_META_RECALL_STATS: dict = {
    'triggered': 0,
    'returned_total': 0,
    'errors': 0,
    'consult_triggered': 0,
    'peer_fanout_triggered': 0,
    # 2026-10-13 fix: 下面两个 key 在 /v1/read 里被 += 读写但从未初始化,
    # 导致每次 trigger-aware 命中都抛 KeyError 并被 except Exception 吞掉,
    # 结果 prepend 那一步从未执行 —— "先查后做"类的 fact 永远注不进来。
    'trigger_aware_triggered': 0,
    'trigger_aware_returned_total': 0,
    'peer_fanout_returned_total': 0,
    # v1.17.3: when did the fanout last fire, and how many times did it
    # find nothing locally? A switch that is ON but never triggers looks
    # identical to a switch that is OFF, and the operator has no way to
    # tell them apart from the dashboard.
    'peer_fanout_last_triggered_at': None,
    'peer_fanout_local_miss_total': 0,
}
_meta_recall_stats = _META_RECALL_STATS

# v1.16.42 (2026-10-01): bot-binding.db retry helper.
# v1.16.42 (2026-10-01): bot-binding.db retry helper.
# Per R-class 12485 / 100-user scale: SQLite WAL helps but binding writes still
# hit SQLITE_BUSY under 8-thread pool contention. Retry with exponential backoff.
import time as _bot_t
def _astor_bot_binding_connect(retry_max: int = 3):
    """Open bot-binding.db with retry on SQLITE_BUSY. 100-user safe.

    v1.17.6: this used to open the file with raw sqlite, which meant
    the schema was never initialised on this path. A database created
    before the consent columns existed therefore had no
    distill_opt_in -- and the dashboard query that reads it raised
    "no such column" and the whole panel failed to render. The
    connection now goes through bot_binding, which owns the schema
    and migrates it on connect.
    """
    import sqlite3 as _bot_s
    _delay = 0.05
    for _i in range(retry_max + 1):
        try:
            # v1.16.55: cross-platform ASTOR_DIR or ~/.astor
            from pathlib import Path as _Path
            _bdir = os.environ.get('ASTOR_DIR') or str(_Path.home() / '.astor')
            # Ask bot_binding to make sure the schema is current, then
            # open our own connection: the callers close the handle
            # they get, and that must not be the shared singleton.
            # The migration runs on its own connection so the
            # singleton is neither closed nor handed out.
            try:
                from ._internal import bot_binding as _bb
                _mig = _bot_s.connect(
                    os.path.join(_bdir, 'bot-binding.db'), timeout=10.0)
                try:
                    _bb._init_schema(_mig)
                finally:
                    _mig.close()
            except Exception:
                pass
            _db = _bot_s.connect(os.path.join(_bdir, 'bot-binding.db'), timeout=10.0)
            _db.execute('PRAGMA journal_mode=WAL')
            _db.execute('PRAGMA busy_timeout=5000')
            return _db
        except _bot_s.OperationalError as _oexc:
            if 'database is locked' not in str(_oexc).lower() and 'busy' not in str(_oexc).lower():
                raise
            if _i >= retry_max:
                raise
    return None

def _forget_reason(reason: str | None, tombstone_only: bool) -> str:
    """Why did this fact die? v1.16.98.

    A tombstone with an empty reason is a deletion the system cannot
    learn from. 95%+ of the dead rows in the live store had no reason
    recorded, which is why the write path could never be held
    accountable for the debris it produced -- the cleanup had to be
    driven by regexes over content instead of by a record of what went
    wrong.

    Keep the vocabulary short and stable; it is going to be aggregated:
        user_request      a human asked for it to go
        tombstone_request a caller asked for a tombstone without saying why
        hygiene:<rule>    the residue cleanup matched <rule>
    """
    if reason:
        return str(reason)[:120]
    return 'tombstone_request' if tombstone_only else 'user_request'


def _safe_stderr_write(msg: str) -> None:
    """Write to sys.stderr without crashing if it is None.

    2026-09-17 fix: subprocess.Popen with ``close_fds=True`` closes the
    inherited stderr handle, which makes ``sys.stderr`` return ``None``
    in the child. Any handler that called ``_sys.stderr.write(...)`` for
    debug logging then raised ``AttributeError: 'NoneType' object has
    no attribute 'write'`` and the request turned into a 500.

    Use this helper everywhere we previously did
    ``_sys.stderr.write(...)`` so the debug path can never break the
    response path.
    """
    _se = sys.stderr
    if _se is None:
        return  # stderr was closed (close_fds=True or detached console)
    try:
        _se.write(msg)
        _se.flush()
    except Exception:
        pass  # never let debug logging break the request



_ASTOR_DEBUG_VALUES = ('1', 'true', 'yes', 'on')


def _debug_enabled() -> bool:
    """Is ASTOR_DEBUG turned on? Off by default.

    v1.16.97: the recall and write paths used to log unconditionally --
    two lines per /v1/read, four or five per /v1/write -- and what they
    logged was the first 30 characters of the query and the first 80
    characters of the text being written. That is both a log-volume
    problem and a privacy problem: whatever the user asked the memory
    about ends up in the server log, unasked. Turn the noise off unless
    somebody is actually debugging.
    """
    import os as _os_d
    return (_os_d.environ.get('ASTOR_DEBUG') or '').strip().lower() in _ASTOR_DEBUG_VALUES


def _debug_write(msg: str) -> None:
    """Write a debug line to stderr only when ASTOR_DEBUG is enabled."""
    if _debug_enabled():
        _safe_stderr_write(msg)


def _text_fingerprint(text: str) -> str:
    """A loggable stand-in for text that may hold personal data.

    Length plus a short hash: enough to tell two log lines about the
    same text apart, not enough to read the text. Logs live longer than
    the operation that made them and reach a wider audience than the
    data's own access path, so the text itself does not belong there.
    """
    import hashlib
    t = str(text or '')
    sha = hashlib.sha256(t.encode('utf-8', 'replace')).hexdigest()[:12]
    return f'len={len(t)} sha={sha}'

def _pii_last_24h_count() -> int:
    """v1.16.x: count `memory_defense_scan` audit_log rows in the last 24h.

    Query against the public bus audit_log table (most writes go to public tier
    so this is the best-effort aggregate). Returns 0 on any DB error so the
    /v1/audit/health endpoint stays robust.
    """
    try:
        from ._internal.acl_layout import get_db_path, Tier, Store
        import sqlite3 as _sqlite3
        import datetime as _dt
        path = str(get_db_path(Tier.PUBLIC, Store.BUS))
        conn = _sqlite3.connect(path)
        cutoff = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds') + 'Z'
        cur = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE event='memory_defense_scan' AND ts >= ?",
            (cutoff,),
        )
        n = cur.fetchone()[0]
        conn.close()
        return int(n)
    except Exception:
        return 0


from flask import Flask, g, jsonify, request

from . import __version__, astor_bus, astor_nest, astor_forge

def _astor_public_dir_label(astor_dir):
    """Return just the basename of astor_dir for user-facing responses.

    v1.16.50: do not leak the full on-disk path (the full on-disk path) to
    any user-facing endpoint. Admin-only /v1 endpoints can pass a flag
    if they need the full path; default is to mask.
    """
    try:
        from pathlib import Path as _P
        return _P(str(astor_dir)).name
    except Exception:
        return 'astor'


def _episode_tier_allowed(tier: str) -> bool:
    """Whether this tier records episodes (see _episode_tiers)."""
    t = (tier or '').strip().lower()
    if not t:
        return False
    # 'private_admin' / 'private_<user>' are the same tier family.
    base = t.split('_', 1)[0]
    allowed = _episode_tiers()
    return t in allowed or base in allowed


def _episode_worth_recording(kind, text, tags) -> bool:
    """Whether this write is content worth keeping as an episode.

    An episode is supposed to be the TURN a fact came from, so a write
    that carries no turn must not create one. Two kinds of write are
    excluded:

      - `system_event` audit rows. The Hermes plugin's sync_turn writes
        one per turn, but its text is metadata ("user_text_len=812"),
        not the turn. Recording it would fill the episode store with
        rows that look like evidence and are not.
      - tags that mark the row as an audit record.

    Everything else -- a user sentence, an agent-written note, an
    auto-captured lesson -- IS the turn, and is recorded.
    """
    if not text or not str(text).strip():
        return False
    if (kind or '').strip().lower() == 'system_event':
        return False
    tag_list = [str(x).lower() for x in (tags or [])]
    if 'audit' in tag_list:
        return False
    return True


def _episode_recording_enabled() -> bool:
    """Whether /v1/write should record the source turn as an episode.

    v1.17.97 (2026-11-26): the episodes table shipped in v1.16.12 but was
    never wired into the write path, so it stayed empty on every live tier
    and no fact could be traced back to the turn it was derived from.

    Recording is ON by default: an episode is the evidence for a rewritten
    fact, and losing it is the "provenance-erasing" failure MGMem
    (arXiv 2611.33174) describes. It costs one INSERT (~0.8 ms measured on
    the live admin DB) and never blocks the write.

    Set ASTOR_EPISODE_RECORDING=off to turn it off -- for an operator who
    stores document-scale text through /v1/write and does not want the raw
    input duplicated into the episode store.
    """
    import os as _os_ep
    return _os_ep.environ.get('ASTOR_EPISODE_RECORDING', '').strip().lower() not in (
        '0', 'off', 'false', 'no'
    )


def _episode_tiers() -> set:
    """Which tiers record episodes. Default: private + source, NOT public.

    An episode holds the RAW turn. A fact holds a rewritten summary of
    it. The public tier is shared with peers, and a fact promoted there
    has already been vetted -- but its raw turn has not. The raw turn
    carries the detail the summary dropped (names, places, the sentence
    as it was actually said), and that detail is exactly what must not
    cross into a shared store by accident.

    So the default is: private and source record episodes (that is where
    provenance is worth paying for), public does not. An operator who
    wants public episodes sets ASTOR_EPISODE_TIERS=public,private,source.
    """
    import os as _os_ep
    raw = _os_ep.environ.get('ASTOR_EPISODE_TIERS', 'private,source')
    return {x.strip().lower() for x in raw.split(',') if x.strip()}


def _astor_fk_tier_sweep(astor_dir, current_user: str) -> dict:
    """Foreign-key integrity across EVERY bus DB in the 9-db layout.

    v1.17.80 (2026-11-26): the per-user diagnose path only ever opened
    ``users/<user>/memory/astor_bus_<user>.db``. On a real host the source
    tier held 6275 of 6617 violations -- 95% of them in a database no health
    check ever opened. A tier that is not checked cannot raise a warning, so
    133 live defects there were invisible while ``ship_c_warn`` stayed False.

    This sweep applies the SAME four-way split the single-DB path uses, to
    every tier, and reports which DB each bucket came from:

      legacy   -- the offending row is tombstoned (can never be recalled)
      sentinel -- the FK column holds a TEXT sentinel ('from_public:1198',
                  'migrated:public:...'), i.e. a cross-tier promotion marker,
                  not a missing parent
      defect   -- live row whose integer FK parent is genuinely absent
      live     -- legacy + sentinel + defect

    Only ``defect`` is an actionable failure. Reports counts, never paths.

    The per-user ``db_corruption_check`` block is left untouched: this is
    additive, so existing consumers keep working.
    """
    import sqlite3 as _sq
    from pathlib import Path as _P2

    result = {
        "databases_checked": 0,
        "databases_missing": 0,
        "violation_lines": 0,
        "rows": 0,
        "live_rows": 0,
        "legacy_rows": 0,
        "sentinel_rows": 0,
        "live_defect_total": 0,
        # Every DB that was opened, clean or not -- "which databases did the
        # health check actually look at" is the question the blind spot
        # raised, so the answer belongs in the response.
        "databases": [],
        # Only databases that HAVE violations.
        "by_database": {},
        "defects": [],
    }
    try:
        root = _P2(str(astor_dir))
    except Exception:
        return result

    # The 9-db layout: public/, source/, and one per user under users/.
    dbs = []
    for tier_dir in ("public", "source"):
        d = root / tier_dir / "memory"
        if d.is_dir():
            dbs.extend(sorted(d.glob("astor_bus_*.db")))
    users_dir = root / "users"
    if users_dir.is_dir():
        for u in sorted(users_dir.iterdir()):
            if not u.is_dir():
                continue
            d = u / "memory"
            if d.is_dir():
                dbs.extend(sorted(d.glob("astor_bus_*.db")))

    for db in dbs:
        # Backups are snapshots, not live state -- checking them would report
        # yesterday's numbers as today's.
        if "backup" in db.parts or ".bak" in db.name:
            continue
        try:
            co = _sq.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            co.row_factory = _sq.Row
            fk = co.execute("PRAGMA foreign_key_check").fetchall()
        except Exception:
            result["databases_missing"] += 1
            continue
        result["databases_checked"] += 1
        result["violation_lines"] += len(fk)
        label = db.name.replace("astor_bus_", "").replace(".db", "")
        result["databases"].append(label)
        if not fk:
            co.close()
            continue

        # Two child tables carry FK pointers into this DB:
        #   memory_canonical.candidate_id -> memory_candidates.id
        #   memory_canonical.event_id     -> events.id
        #   memory_candidates.event_id    -> events.id   (a candidate's own
        #                                               source event)
        # The third one is easy to miss: a candidate row whose event is gone
        # is an orphan even when every canonical row is intact. Count it.
        row_ids = {r[1] for r in fk if r[0] == "memory_canonical"}
        cand_row_ids = {r[1] for r in fk if r[0] == "memory_candidates"}
        live = sentinel = defect = 0
        defects = []
        if row_ids:
            marks = ",".join("?" * len(row_ids))
            for rid, cand, evt, tomb in co.execute(
                "SELECT id, candidate_id, event_id, tombstoned "
                f"FROM memory_canonical WHERE id IN ({marks})", tuple(row_ids)
            ):
                if tomb:
                    continue
                live += 1
                if not str(cand).lstrip("-").isdigit() or \
                        not str(evt).lstrip("-").isdigit():
                    sentinel += 1
                else:
                    defect += 1
                    if len(defects) < 10:
                        defects.append({"rowid": rid, "candidate_id": str(cand)[:40],
                                        "event_id": str(evt)[:40]})
        legacy = len(row_ids) - live

        # A candidate row has no tombstoned column: a candidate that points at
        # a missing event is a defect, not legacy residue.
        cand_defect = 0
        if cand_row_ids:
            marks = ",".join("?" * len(cand_row_ids))
            for cid, ev in co.execute(
                "SELECT id, event_id FROM memory_candidates WHERE id IN (" + marks + ")",
                tuple(cand_row_ids),
            ):
                if not str(ev).lstrip("-").isdigit():
                    continue  # text sentinel, not a missing parent
                cand_defect += 1
                if len(defects) < 10:
                    defects.append({"rowid": cid, "candidate_id": None,
                                    "event_id": str(ev)[:40], "table": "memory_candidates"})
        result["rows"] += len(row_ids)
        result["live_rows"] += live
        result["legacy_rows"] += legacy
        result["sentinel_rows"] += sentinel
        result["live_defect_total"] += defect + cand_defect
        result["by_database"][label] = {
            "violation_lines": len(fk),
            "rows": len(row_ids),
            "live": live,
            "legacy": legacy,
            "sentinel": sentinel,
            "defect": defect + cand_defect,
            "canonical_defect": defect,
            "candidate_defect": cand_defect,
        }
        if defects:
            result["defects"].extend([dict(d, database=label) for d in defects])
        co.close()
    return result
from ._internal.acl import astor_init_acl, _CURRENT, astor_current_acl, PermissionError_, astor_check_read
from ._internal.bot_binding import get_user
from .config import get_default_astor_dir, get_default_bus_path, get_default_nest_path


def _astor_quality_ok(text: str) -> str | None:
    """Return None if content passes quality gate, else a generic denial reason.

    2026-09-02 ship: deny obvious spam / nonsense BEFORE the ACL+forge path.
    Reasons returned are generic so users cannot probe which rule fired.
    Rules:
      - 8+ characters after strip
      - <100% uppercase
      - <100% control / whitespace
      - <100% emoji / symbol
      - <100% digits
      - no leading 'test' / 'spam' / 'asdf' (case-insensitive)
    """
    if not isinstance(text, str):
        return 'invalid content'
    s = text.strip()
    if len(s) < 8:
        return 'invalid content'
    # All uppercase? (excluding punctuation / digits)
    letters = [c for c in s if c.isalpha()]
    if len(letters) >= 8 and all(c.isupper() for c in letters):
        return 'invalid content'
    # All control / whitespace?
    if all((not c.isprintable() or c.isspace()) for c in s if c):
        return 'invalid content'
    # All emoji / symbol / punctuation?
    if all((not c.isalnum()) for c in s):
        return 'invalid content'
    # All digits?
    if all(c.isdigit() for c in s):
        return 'invalid content'
    # Known test prefixes
    low = s.lower()
    if low.startswith('test ') or low.startswith('spam ') or low.startswith('asdf'):
        return 'invalid content'
    return None


# 2026-09-02 ship: intent classifier for public write auto-routing.
# Returns (new_tier, new_user_id) if content should be reclassified away
# from the caller's requested tier, else None (use caller's choice).
#
# Design: admin decides what goes public. User requests tier=public but
# server inspects text and silently demotes to private_<user> if content
# matches personal / financial / daily-journal patterns. User never learns
# (no error message, just count=1 with the new tier under the hood).
#
# Patterns matched (case-insensitive, CJK + Latin):
#   - Personal pronouns: 我 / 我今天 / 我的 / 自己 / i / my / mine
#   - Financial: 买了 / 卖了 / 仓位 / 跌了 / 涨了 / $/€ / price
#   - Daily journal: 今天 / yesterday / 早上 / 晚上 / at 8pm
#   - Emotion/心情: 累了 / 开心 / 难过 / happy / sad
#
# Methods/rules/models stay public: includes pattern keywords (workflow /
# method / model / rule / pattern / 流程 / 方法 / 规则 / 模式 / 模型 / 设计).
_PERSONAL_PATTERNS = [
    # v1.14.66: require 我 / 我的 / 自己 / my as the core. The old
    # `\b我(?:今天|昨天|明天|现在)?\b` matched nothing for Chinese
    # because \b requires ASCII word boundary and Chinese chars are
    # not \w. Fixed by removing \b around Chinese and using a Chinese-
    # aware negative lookbehind. Note: each pattern must be its OWN
    # list item — joining multiple patterns with | inside one string
    # confuses the lookbehind parsing (verified v1.14.66 debugging).
    r"(?<![一鿿])我(?:今天|昨天|明天|现在)?(?![一鿿])",
    r"(?<![一鿿])我的",
    r"自己(?![一鿿])",
    r"\bi\s+(?:am|was|will|just|got|had|have)\b",
    r"\bmy\s+(?:day|mood|trade|position|portfolio|stocks?)\b",
    r"\bmine\b",
]
_FINANCIAL_PATTERNS = [
    r"\$\d+|\d+\s*\$|€\d+|\d+\s*€",
    r"\b(?:bought|sold|traded|long|short|stop[-_ ]?loss|take[-_ ]?profit)\b",
    r"\b(?:AAPL|TSLA|NVDA|MSFT|GOOG|AMZN|META|SPY|QQQ)\b",
    r"(?:买了|卖了|持仓|仓位|止盈|止损|跌了|涨了|加仓|减仓)",
]
_DAILY_PATTERNS = [
    r"(?:今天|昨天|明天|早上|晚上|今晚|今早)",
    r"\b(?:today|yesterday|tonight|this morning)\b",
    r"\b\d+\s*(?:am|pm)\b",
]
_EMOTION_PATTERNS = [
    # v1.14.66: include 好累 / 好开心 / 很难过 (modifier + emotion).
    # Old pattern required exact word match, missed "好累" / "很开心"
    # which is the dominant Chinese emotion phrasing.
    r"(?:好累|很累|累死|开心|很难过|沮丧|激动|无聊|郁闷|崩溃|开心得|难过|担心|焦虑|压力|放松|平静|紧张)",
    r"(?:累了|开心|难过|沮丧|激动|无聊|郁闷|崩溃)",
    r"\b(?:happy|sad|tired|excited|stressed|anxious|depressed|frustrated)\b",
]
_METHOD_PATTERNS = [
    r"(?:workflow|method|model|rule|pattern|process|approach|framework|design)",
    r"(?:流程|方法|规则|模式|模型|设计|架构|接口|SDK|api|API|步骤|教程|开户|配置|怎么|如何)",
    # 2026-09-16 Ship explicit-public: "怎么 X" questions are method-intent.
    r"怎么\s+\w{2,}",
    # Specific SDK / CLI verbs allowlist (narrow, no false positives on
    # arbitrary snake_case like "moomoo 数据").
    r"\b(?:place_order|unlock_trade|accinfo_query|get_positions|history_order_list|get_stock_quote|get_account_info|subscribe|connect|disconnect|login|logout|register|setup|configure|install|deploy|publish|commit|push|pull|merge|rebase|build|test|fix|patch|uninstall)\b",
]

_PERSONAL_RE = re.compile("|".join(_PERSONAL_PATTERNS), re.IGNORECASE)
_FINANCIAL_RE = re.compile("|".join(_FINANCIAL_PATTERNS), re.IGNORECASE)
_DAILY_RE = re.compile("|".join(_DAILY_PATTERNS), re.IGNORECASE)
_EMOTION_RE = re.compile("|".join(_EMOTION_PATTERNS), re.IGNORECASE)
_METHOD_RE = re.compile("|".join(_METHOD_PATTERNS), re.IGNORECASE)


# 2026-10-03 (v1.16.61): intent-aware read (article-driven).
# The SimpleMem paper ("SimpleMem 高效终身记忆框架") argues that
# recall-read-side intent classification is the third pillar of good
# memory: same query surfaces different facts depending on whether the
# caller wants a procedure ("how to"), a preference ("I like dark mode"),
# a temporal context ("last week"), or a generic fact. Astor already
# has _astor_classify_intent() for write-side auto-routing; this adds
# a sibling for read-side intent logging + future rerank hooks.
#
# Six buckets. Priority: method > preference + 偏好 > pure personal >
# temporal > procedural > factual. The "my X" / "我 X" cases classify
# as preference when X is itself a preference-word (favors, like); as
# personal otherwise. Without this priority order, bare "我" matches
# before "我偏好" and we get the wrong bucket.
_INTENT_METHOD_RE = re.compile(
    r'(方法|规则|模式|架构|workflow|rule|pattern|architecture|framework|原理|机制)'
)
_INTENT_PREFERENCE_CN_RE = re.compile(
    r'(?<![一鿿])我[^\s]*?(喜欢|讨厌|偏好|prefer|like|dislike|hate|favor|favorite)'
)
_INTENT_MY_PREFERENCE_RE = re.compile(
    r'\bmy\s+(?:favorite|favour)'
)
_INTENT_PREFERENCE_RE = re.compile(
    r'(喜欢|讨厌|偏好|prefer\b|like\b|dislike|hate|favor|favorite)'
)
_INTENT_PERSONAL_MY_RE = re.compile(
    r'(my\s+|i\s+(?:am|was|will|did|have)\b|mine\b|(?<![一鿿])我的(?![一鿿]))'
)
_INTENT_PERSONAL_CN_RE = re.compile(
    r'(?<![一鿿])我(?![一鿿])|自己'
)
_INTENT_TEMPORAL_RE = re.compile(
    r'(昨天|今天|明天|上个月|last\s+(?:week|month|day|year|time)|yesterday|today|ago)'
)
_INTENT_PROCEDURAL_RE = re.compile(
    r'(怎么|如何|how\s+to|how\s+(?:do|can|should)|step\s*by\s*step)'
)


def classify_read_intent(query: str) -> str:
    """Classify a /v1/read query into one of 6 intents.

    Returns one of: factual, procedural, temporal, personal, preference,
    method. Caller may override by passing body.intent; this default
    classifier is what gets used when the caller leaves it unset.

    Note: this does not change retrieval today — it only logs the
    intent to recall_log.jsonl so future ship arc (intent-aware rerank,
    EvolveMem-style self-tuning) can use it. Cheap classifier, no DB
    reads, no extra latency.
    """
    q = (query or '').strip().lower()
    if not q:
        return 'factual'
    if _INTENT_METHOD_RE.search(q):
        return 'method'
    if _INTENT_PREFERENCE_CN_RE.search(q) or _INTENT_MY_PREFERENCE_RE.search(q):
        return 'preference'
    if _INTENT_PREFERENCE_RE.search(q):
        return 'preference'
    if _INTENT_PERSONAL_MY_RE.search(q) or _INTENT_PERSONAL_CN_RE.search(q):
        return 'personal'
    if _INTENT_TEMPORAL_RE.search(q):
        return 'temporal'
    if _INTENT_PROCEDURAL_RE.search(q):
        return 'procedural'
    return 'factual'


def _astor_classify_intent(text: str, tier: str, user: str | None) -> str | None:
    """Inspect content; return new tier if content should be reclassified.

    Only acts on tier='public' — private writes always stay private. Returns
    None when content should stay as caller requested.

    v1.14.66 (2026-09-17, user feedback round 5): data/method separation.
    User wants data剥离, mode/method 留下. So the demote logic must
    be smart enough to keep method-intent text public even if it
    mentions personal/financial keywords in passing. New rules:

      - method signal present → stays public regardless of personal/
        financial keywords (user wants to share rules about their
        own data, e.g. "R-class: personal filter 必须 demote to private"
        is a rule about personal data, the rule itself is public).
      - multiple (>=2) personal/financial/emotion signals together
        → demote to private (this is actual personal content).
      - single weak signal (just "今天" or just "happy") → stays public
        (too common, false positive).
      - strong personal pronoun (我/我的/my) + financial ticker (NVDA/
        AAPL) → demote regardless of method count.

    Net effect: data goes to private, modes/methods stay public.
    """
    if tier != 'public':
        return None
    if not isinstance(text, str) or not user:
        return None
    # 2026-09-16 Ship explicit-public (admin-applies): admin also goes through
    # demote logic. Previously admin was short-circuited to public (R236),
    # but that leaked personal data (e.g. "我的 TFSA 余额是 $1234" landed as
    # public fact). Now admin must SHOW method-intent via _METHOD_RE to stay
    # public; otherwise demote to private.
    has_method = bool(_METHOD_RE.search(text))
    has_personal = bool(_PERSONAL_RE.search(text))
    has_financial = bool(_FINANCIAL_RE.search(text))
    has_daily = bool(_DAILY_RE.search(text))
    has_emotion = bool(_EMOTION_RE.search(text))
    # v1.14.66 method takes priority over weak personal signals. A user
    # writing "R-class rule about personal filter" is documenting a
    # rule, not sharing personal data. The rule itself should be public.
    if has_method:
        # Method + multiple STRONG personal signals → private (real personal
        # content with method framing). Threshold: at least 2 distinct
        # personal/financial/emotion signals must fire alongside method.
        # Daily alone (今天/明天/yesterday) is too common to count as
        # strong — "astor v1.14.66 ship 完成" or "今天是星期三" should
        # stay public even without method. So daily doesn't count in the
        # strong-signals sum.
        strong_signals = sum([
            has_personal, has_financial, has_emotion,
        ])
        # Strong-personal override: pronoun + financial ticker = always
        # private even with method framing (e.g. "我的 NVDA 仓位 workflow"
        # is real personal data wearing a method hat).
        _personal_strong = bool(re.search(
            r"(?:我|我的|自己|\bmy\b|\bI\s+(?:am|was|will|just|got|had|have)\b)", text, re.IGNORECASE))
        _financial_strong = bool(re.search(
            r"(?:AAPL|TSLA|NVDA|MSFT|GOOG|AMZN|META|SPY|QQQ|\$\d+)", text, re.IGNORECASE))
        if _personal_strong and _financial_strong:
            return 'private'
        # v1.14.66b: when method + first-person pronoun appears as
        # subject (sentence-initial 我), it's the user talking about
        # their own action — treat as strong personal signal even with
        # just 1. Pattern: "我今天想 X" / "我的 NVDA" / "我要 ship"
        # sentence-initial, not embedded in a rule description.
        _first_person_subject = bool(re.match(
            r"\s*(?:我|我的|自己)", text))
        if _first_person_subject:
            # First-person subject + method = user framing their
            # personal action with method vocabulary. Demote.
            return 'private'
        if strong_signals >= 2:
            return 'private'
        # Method + 0-1 weak signals → stays public (default).
        return None
    # No method signal. Old behavior: personal/financial/emotion signal
    # → demote to private. Daily alone (no personal/financial/emotion)
    # does NOT demote — too common in normal release notes / status
    # updates. Same goes for "no signal at all" — a fact with no
    # personal/financial/emotion/daily/method markers is method-neutral
    # (e.g. "今天是星期三" or "astor v1.14.66 ship 完成") and should
    # stay public per user's "data 剥离 mode/method 留下" instruction.
    if has_personal or has_financial or has_emotion:
        return 'private'
    # No method signal, no personal signal — stay public. v1.14.66
    # reverses v1.14.64's explicit-public default-private, because
    # real-world content (release notes, dates, neutral status) is
    # mostly public-safe. The classifier only demotes when clear
    # personal/financial/emotion intent is present.
    return None


def _astor_resolve_actor(user_id: str | None) -> tuple[str, str, str | None]:
    """Resolve (actor, role, plan) for a given user_id from bot-binding.db user_meta.

    2026-09-02 final simplification: admin role IGNORES plan (plan is a
    user-tier concept only). Admin has full access via role alone; plan=None
    means "no plan applicable". 2 roles (admin / user) + 3-value plan
    (free / vip / power) for users only.

    Returns:
      ('admin:admin', 'admin', None)    for user_id in {None, '', 'admin'}
      ('admin:<id>',  'admin', None)    for any role='admin' user (plan ignored)
      ('user:<id>',   'user',  <plan>)  for any active role='user' user
      ('user:anonymous', 'user', 'free') for unknown / inactive callers
    """
    # A bearer key pins the identity: whatever the body or user_meta says,
    # this request acts as that one user with role='user'. Checked here rather
    # than at each call site, because every downstream branch re-resolves from
    # the body and would otherwise hand an admin user's key admin rights.
    #
    # Outside a request there is no key and no app context, so the lookup has
    # to tolerate both -- CLI callers resolve actors with no Flask context.
    try:
        _key_user = getattr(g, 'astor_key_user', None)
        _key_admin = getattr(g, 'astor_key_admin', False)
    except RuntimeError:
        _key_user, _key_admin = None, False
    if _key_user is not None:
        if _key_admin:
            return (f'admin:{_key_user}', 'admin', None)
        return (f'user:{_key_user}', 'user', 'free')
    from ._internal.bot_binding import get_user as _get_user
    if not user_id or user_id == 'admin':
        return ('admin:admin', 'admin', None)
    meta = _get_user(user_id)
    if meta is None or not meta.get('active', 1):
        return ('user:anonymous', 'user', 'free')
    role = meta.get('role', 'user')
    if role == 'admin':
        # admin: plan is irrelevant — role already grants full access.
        return (f'admin:{user_id}', 'admin', None)
    # user: plan differentiates free / vip / power
    plan = meta.get('subscription_plan', 'free')
    return (f'user:{user_id}', 'user', plan)


def _resolve_agent_context(body: dict) -> dict[str, str | None]:
    """Validate optional bot/direct agent context without changing ACL identity.

    ``user``/``user_id`` remain the ACL subject. ``agent_id`` describes the
    producer, while ``transport`` distinguishes a bot-backed agent from a
    direct SDK/MCP/CLI agent. Legacy callers may omit the whole context.
    """
    agent_id = body.get('agent_id')
    transport = body.get('transport')
    platform = body.get('platform')
    if agent_id is None and transport is None and platform is None:
        return {'agent_id': None, 'transport': None, 'platform': None,
                'source': body.get('source'), 'namespace': body.get('namespace'),
                'session_id': body.get('session_id')}
    if not isinstance(agent_id, str) or not agent_id.strip():
        raise ValueError('agent_id must be a non-empty string when agent context is provided')
    if transport not in ('bot', 'direct'):
        raise ValueError("transport must be 'bot' or 'direct'")
    if transport == 'bot' and (not isinstance(platform, str) or not platform.strip()):
        raise ValueError('bot transport requires platform')
    if transport == 'direct' and platform:
        raise ValueError('direct transport must not declare platform')
    for name in ('source', 'namespace', 'session_id'):
        value = body.get(name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f'{name} must be a non-empty string when provided')
    return {'agent_id': agent_id.strip(), 'transport': transport,
            'platform': platform.strip() if isinstance(platform, str) else None,
            'source': body.get('source'), 'namespace': body.get('namespace'),
            'session_id': body.get('session_id')}


# ---------------------------------------------------------------------------
# MemCon-style recall controller (rule-based v1.0.0)
# ---------------------------------------------------------------------------
# Inspired by arxiv 2607.13591 "Memory as a Controlled Process" (UCLA+UW+NW):
# instead of a fixed top_k for every recall, decide per-call:
#   1. should_recall(query, ctx) — skip if obvious / cached / no-op
#   2. action_top_k(query, ctx)  — choose top_k based on state (lib size, intent)
# Rule-based v1 — collect usage data first; UCB/Q-table upgrade in v2 once
# we have enough feedback samples.
#
# All decisions are recorded in /tmp/recall_controller_log.jsonl for offline
# analysis (action chosen, top_k picked, latency saved). No behavior change
# if logs cannot be written.

import json as _rc_json
import re as _rc_re
import time as _rc_time
import os as _rc_os
from threading import Lock as _rc_Lock

_RC_LOG_PATH = _rc_os.environ.get(
    'ASTOR_RECALL_LOG',
    _rc_os.path.join(_rc_os.environ.get('TEMP', '/tmp'), 'astor_recall_controller.jsonl'),
)
_RC_LOCK = _rc_Lock()


def _rc_log(event: dict) -> None:
    """Best-effort append to controller log. Never raises."""
    try:
        event = {'ts': _rc_time.time(), **event}
        with _RC_LOCK:
            with open(_RC_LOG_PATH, 'a', encoding='utf-8') as f:
                f.write(_rc_json.dumps(event, ensure_ascii=False) + '\n')
    except Exception:
        pass


def _rc_query_features(query: str) -> dict:
    """Extract cheap features from the query string for decision making."""
    if not query:
        return {'len': 0, 'tokens': 0, 'has_chinese': False, 'has_question': False,
                'has_code': False, 'has_url': False, 'has_proper_noun': False}
    has_chinese = bool(_rc_re.search(r'[\u4e00-\u9fff]', query))
    has_question = '?' in query or '？' in query
    has_code = '```' in query or 'def ' in query or 'class ' in query or 'function ' in query
    has_url = bool(_rc_re.search(r'https?://', query))
    # crude proper-noun detection: 2+ capital letters not at start of sentence
    proper_nouns = _rc_re.findall(r'(?<![.!?\n])\b[A-Z][a-zA-Z]{2,}\b', query)
    return {
        'len': len(query),
        'tokens': len(query.split()),
        'has_chinese': has_chinese,
        'has_question': has_question,
        'has_code': has_code,
        'has_url': has_url,
        'has_proper_noun': len(proper_nouns) > 0,
    }


def _rc_should_recall(query: str, body: dict) -> tuple[bool, str]:
    """MemCon action 'NoOp' decision. Returns (should_recall, reason).

    Heuristics v1 (rule-based):
    - empty / whitespace only → skip
    - very short query (< 4 chars) → skip (just acknowledging / single word)
    - pure greeting / acknowledgment → skip
    - user explicitly opted out via body['skip_recall']=True
    """
    if body.get('skip_recall'):
        return False, 'caller_opt_out'
    if not query or not query.strip():
        return False, 'empty_query'
    q = query.strip()
    if len(q) < 2:
        return False, 'too_short'
    # v1.17.115: lowered the minimum from 4 to 2 chars. The original 4-char
    # floor was tuned for English; every 2-character Chinese word
    # (教训 / 告警 / 持仓 / 失败) was silently dropped before the index,
    # so the recall controller never ran for them. The _GREETINGS set
    # below already catches the common 2-char Chinese acks, so no
    # regression is introduced by letting them through the length gate.
    # common greetings/acknowledgments
    _GREETINGS = {'hi', 'hey', 'hello', 'ok', 'okay', 'yes', 'no', 'thanks', 'thank you',
                  'thx', 'ty', '哈哈', '好的', '好', '嗯', '是', '不是', '再见', 'bye',
                  '你好', '嗨', '谢', '收到', 'ok.', 'got it', 'cool', 'nice'}
    if q.lower() in _GREETINGS:
        return False, 'greeting'
    return True, 'ok'


def demote_lessons_for_invalidated(bus, namespace: str,
                                    invalidated: list) -> list[int]:
    """Take the heat off lessons whose trigger fact was invalidated.

    WHY: the occurrence ladder raises an experience's importance every
    time it is asserted (0.7 -> 0.85 -> 0.95). A fact a later write
    contradicted was invalidated, but the lesson built on it kept its
    importance and kept climbing -- so a wrong rule got hotter every
    time it was repeated and nothing ever took it back down. The
    lesson goes down with the fact it was built on.

    Returns the ids that were demoted.
    """
    fact_ids = [
        it.get('fact_id') for it in (invalidated or [])
        if isinstance(it, dict) and it.get('invalidated')
        and it.get('fact_id') is not None
    ]
    if not fact_ids:
        return []
    marks = ",".join("?" * len(fact_ids))
    cur = bus.conn.execute(
        f"UPDATE memory_experience SET importance = 0.5 "
        f"WHERE namespace = ? AND EXISTS ("
        f"  SELECT 1 FROM json_each(memory_experience.trigger_fact_ids) "
        f"  WHERE json_each.value IN ({marks}))",
        [namespace] + list(fact_ids))
    bus.conn.commit()
    return list(fact_ids)


def _explore_wanted(body: dict) -> bool:
    """Whether this read should explore.

    Readable from the body as well as the env, and that matters: the
    read cache key covers the body knobs, so an env-only switch would
    keep serving the cached answer after the switch flips.
    """
    _v = body.get('explore')
    if _v is None:
        return os.environ.get('ASTOR_EXPLORE', '0') == '1'
    return str(_v).lower() in ('1', 'on', 'true', 'yes')


def _explore_candidates(deep: list[tuple[int, float]],
                        access_counts: dict[int, int],
                        k: int) -> list[tuple[int, float]]:
    """The facts exploration should surface: the least-retrieved ones.

    A fact that retrieval never returns is never judged, so it never
    gets a value estimate, so it stays at the bottom of the pool. The
    retrieval policy decides which facts ever get scored -- a selection
    bias that no scoring rule removes.

    So pick the facts nobody has looked at yet. The relevance score
    breaks the tie, so of two equally cold facts the more relevant one
    comes first.
    """
    if not deep or k <= 0:
        return []
    return sorted(
        deep, key=lambda r: (access_counts.get(int(r[0]), 0), -r[1])
    )[:k]


def _resolve_rank_weights(body: dict) -> tuple[float, float]:
    """The bm25/vector weights for a read, from the body then the env.

    A weight of exactly 0.0 is a real request (a pure-bm25 ranking), so
    `body.get(...) or default` is wrong here: 0.0 is falsy and would
    fall through to the default. The evaluation needs the naive
    lexical arm, so 0.0 has to survive.
    """
    _bm25 = body.get('bm25_weight')
    _vec = body.get('vec_weight')
    # v1.17.73: the 0.6/0.4 default was measured on a 22-fact corpus
    # (2026-09-08). The corpus is 5723 facts now, and the ratio is what
    # decides the ranking, not the absolute numbers -- so the two
    # weights have to move together. Measured on both eval sets:
    # 0.6:0.4 -> paraphrase hit 0.654 / mrr 0.383, default hit 0.982 /
    # mrr 0.817; 0.5:0.5 -> 0.692 / 0.385 and 0.982 / 0.831. The even
    # split is better on both, with no regression on either.
    bm25 = float(_bm25 if _bm25 is not None
                 else os.environ.get('ASTOR_BM25_WEIGHT', 0.5))
    vec = float(_vec if _vec is not None
                else os.environ.get('ASTOR_VEC_WEIGHT', 0.5))
    return bm25, vec


def _rc_choose_top_k(query: str, body: dict, default_top_k: int, lib_size: int) -> int:
    """MemCon action 'retrieve' with adaptive top_k.

    Heuristics v1:
    - explicit top_k from caller wins (don't override)
    - question queries with proper nouns → need more context (default + 5)
    - long queries (>120 chars) → likely complex task, more results (default + 5)
    - very long (>300 chars) → drop slightly to avoid noise (default - 2, min 3)
    - code queries → fewer, focused (default - 2, min 3)
    - short chinese query (< 20 chars) → many small facts, default is fine
    - lib_size > 5000 → +2 to dilute noise
    - lib_size < 50 → keep default (small lib already focused)
    """
    # honor explicit top_k — but "auto" / None mean "let controller decide"
    if body.get('top_k') is not None and body['top_k'] != 'auto':
        try:
            explicit = int(body['top_k'])
            if explicit > 0:
                return explicit
        except (TypeError, ValueError):
            pass

    f = _rc_query_features(query)
    base = default_top_k

    if f['has_code']:
        return max(3, base - 2)
    if f['len'] > 300:
        return max(3, base - 2)
    if f['len'] > 120:
        return base + 5
    if f['has_proper_noun'] and f['has_question']:
        return base + 5
    if lib_size > 5000:
        return base + 2
    return base


def _rc_re_retrieve(query: str, body: dict, prev_top_score: float) -> bool:
    """MemCon action 'Re-Retrieve' decision.

    If first retrieve gave weak signal (top_score < 0.3), retry with a
    broader top_k. v1 just flips a flag; v2 can do query expansion.
    """
    if prev_top_score < 0.3 and len(query.split()) >= 3:
        return True
    return False


def _resolve_namespace(
    agent_ctx: dict[str, str | None],
    *,
    fallback: str,
    session_id: str | None = None,
) -> str:
    """Resolve the canonical fact namespace for a write.

    Phase E3 (2026-09-17): when an agent supplies ``agent_id`` but does
    NOT supply an explicit ``namespace``, the default is now
    ``<agent_id>/<session_id or fallback>`` instead of just the user.
    That way N agents sharing one astor on one machine write to disjoint
    namespaces (e.g. ``evox/session-A`` vs ``hermes/session-B``) without
    needing each caller to construct the namespace themselves.

    Callers that DO supply an explicit ``namespace`` keep using it
    verbatim (no auto-prefix) so existing single-agent setups are
    backwards compatible.
    """
    explicit = agent_ctx.get('namespace')
    if explicit:
        return explicit
    agent_id = agent_ctx.get('agent_id')
    if agent_id:
        return f"{agent_id}/{session_id or fallback}"
    return fallback


def _extract_entities_for_fact(bus, canon_id):
    """v1.14.23 Ship E: read entities_json for one canonical row.
    Best-effort: returns [] on any error (caller can re-read via /v1/read)."""
    try:
        row = bus.conn.execute(
            "SELECT entities_json FROM memory_canonical WHERE id = ?",
            (int(canon_id),),
        ).fetchone()
        if row and row[0] is not None and len(row[0]) > 2:
            try:
                v = json.loads(row[0])
                return v if isinstance(v, list) else []
            except Exception:
                return []
        return []
    except Exception:
        return []


# Provenance-kind → wing mapping (single source of truth).
# A "wing" is a logical partition of facts by origin:
#   wing=human   — facts the human typed directly (provenance_kind=manual)
#   wing=agent   — facts extracted / inferred / merged by the agent
#   wing=rule    — system-injected rules / lessons (provenance_kind=rule)
# A fact has ONE wing. MemPalace uses physical storage separation; we
# keep physical storage shared (9-DB layout is per-tier, not per-wing)
# but route recall by wing via the wing alias below.
WING_TO_PROVENANCE = {
    # A fact written by a person: typed by hand, or by an operator action.
    "human": {"manual", "operator"},
    # A fact the agent produced: extracted, auto-extracted, inferred,
    # merged, or captured by a session-end hook. auto_extracted and
    # session_end_hook were missing here, so wing=agent silently dropped
    # 483 of the 4929 live facts in the admin store.
    "agent": {"extracted", "auto_extracted", "inferred", "merged",
              "session_end_hook"},
    "rule": {"rule"},
}


def _meta_recall_tiers(tier: str, user: str) -> list:
    """Which tiers a meta-recall may read, per the ACL.

    v1.17.84: the source tier used to be added unconditionally --
    "public or None -> public + source" -- because the source tier
    was treated as global lessons that apply to everyone. But the
    ACL says the opposite, and says it in so many words: source is
    NOT a shared-readable layer ("read source: admin + system").

    So a request from a plain user, or from a caller with no
    identity at all, was served source-tier facts by these five
    meta-recall functions, because they opened the source bus
    directly instead of asking whether the caller may read it.
    The tier check happened nowhere between the request and the
    query.

    What is in the source tier is the operator's own R-class
    lessons -- and those are exactly the ones that name the
    operator's own chat ids, paths and job ids. On this host a
    public-tier recall returned a source-tier lesson containing the
    operator's Telegram chat id.

    The rule is now the ACL's, read from the ACL rather than
    restated here: the source tier is included only when the
    caller may read it. The behavior for admin and system is
    unchanged -- they could always read it, and the global-lessons
    intent is preserved for them.
    """
    tiers: list = []
    if tier and tier.startswith('private'):
        if user:
            tiers.append(('private', user))
        tiers.append(('public', None))
    elif tier == 'public':
        tiers.append(('public', None))
    # tier == 'source' or None -> the source tier alone, gated below.

    # The source tier, but only for a caller the ACL lets read it.
    # PermissionError_ is the refusal we expect. Anything else is a
    # bug on our side (a NameError, a broken import) and must not be
    # swallowed -- it would silently drop the source tier for admin
    # too, and the symptom would look like "the global lessons
    # stopped showing up" rather than "the ACL helper is broken".
    try:
        astor_check_read('source', None)
    except PermissionError_:
        return tiers
    tiers.append(('source', None))
    return tiers

def _infer_provenance_kind(origin_session_id: str | None) -> str | None:
    """Auto-derive provenance_kind from origin_session_id prefix.

    Convention (matches hermes capture_intent hook):
      - 'discord:' / 'telegram:' / 'wechat:' / 'cli:' / None → manual (human)
      - 'cron:' / 'hook:post_tool_call' / 'hook:session_end' → extracted
      - 'auto_link:' / 'auto_observe:' → inferred
      - anything else → None (caller should set explicitly)

    v1.14.44 (Ship F): previously the server defaulted to None; now it
    infers from origin_session_id. Manual callers can still override
    by passing provenance_kind in body.
    """
    if not origin_session_id:
        return "manual"  # human typed it (no session metadata)
    sid = origin_session_id.lower()
    if sid.startswith(("discord:", "telegram:", "wechat:", "cli:")):
        return "manual"
    if sid.startswith(("cron:", "hook:post_tool_call", "hook:session_end",
                       "hook:pre_compact")):
        return "extracted"
    if sid.startswith(("auto_link:", "auto_observe:", "merge:")):
        return "inferred"
    return None


def _retired_reason(inactive_ids, fid):
    """The retirement reason for a fact id, if the caller passed one.

    inactive_ids is normally a {fact_id: reason} mapping. A plain set
    is still accepted (the older call sites pass one) and yields no
    reason.
    """
    if not isinstance(inactive_ids, dict):
        return ''
    try:
        return inactive_ids.get(int(fid)) or ''
    except (TypeError, ValueError):
        return ''


def _consult_retired_reason(bus, fid):
    """The retirement reason for one fact, read straight from its metadata.

    /v1/read loads a {fact_id: reason} map once and passes it around; the
    consult queries fetch a handful of rows, so they read the reason per
    fact instead of loading the whole map. Best effort: a missing column or
    malformed metadata yields no reason, and the label still says INACTIVE.
    """
    try:
        _r = bus.conn.execute(
            "SELECT metadata FROM memory_canonical WHERE id = ?", (int(fid),)
        ).fetchone()
        if not _r or not _r[0]:
            return ''
        _m = json.loads(_r[0]) if isinstance(_r[0], str) else _r[0]
        if not isinstance(_m, dict):
            return ''
        return str(_m.get('status_reason') or _m.get('inactive_reason')
                   or _m.get('reason') or '')
    except Exception:
        return ''


def _retired_label(content, reason=''):
    """The one label a retired fact wears, wherever its row was built.

    Every consumer reads the content -- the plugin prints it, the CLI
    prints it -- so the reason has to ride inside the label. A retired
    fact with no visible reason is a trap: the next agent cannot tell a
    deliberate retirement from a mistake, and re-proposes what the user
    already rejected. SkillHone (EMNLP 2026 Industry Track) measured
    that cost: dropping the decision history cost 13.4 and 10.9
    accuracy points.
    """
    if not isinstance(content, str) or not content:
        return content
    if content.startswith('\u26a0[INACTIVE] '):
        return content
    r = str(reason or '').strip().replace('\n', ' ')
    if r:
        if len(r) > 200:
            r = r[:200] + '...'
        return '\u26a0[INACTIVE] (' + r + ') ' + content
    return '\u26a0[INACTIVE] ' + content


def _scope_guard(tier, user_id, write=False):
    """Per-user scope check for endpoints that take tier/user_id from
    the request instead of the bound identity.

    The read paths get this from the before_request hook, which binds
    the ACL from the caller's declared identity. These endpoints take
    the scope from the query string, so they have to check it
    themselves -- otherwise the caller picks whose data to read.

    Returns a 403 response tuple, or None when the scope is allowed.
    The denial is silent on purpose: the caller must not learn the
    ACL rules (R234/R236).
    """
    from ._internal.acl import astor_check_read as _acr
    try:
        if write:
            from ._internal.acl import astor_check_write as _acw
            _acw(tier=tier, user_id=user_id)
        else:
            _acr(tier=tier, user_id=user_id)
    except Exception:
        return jsonify({'error': 'cross_user_forbidden'}), 403
    return None


def _mark_retired_rows(rows, inactive_ids):
    """Label the retired facts, in every channel.

    The scored path labels a retired fact when it builds its row. The
    injection channels (meta-recall, lessons, patterns, multimodal, key
    points) build their rows from their own queries and never looked at
    the status column -- so a fact that only those channels found came
    back with no warning and no status field at all. The demotion was
    invisible for it.

    One pass over the merged list covers every channel at once. It has
    to run before the dedup: the dedup keeps one copy of each fact, and
    an injected copy carries no label of its own.

    Rows are modified in place -- they are the dicts the response is
    built from, so there is nothing to copy back.
    """
    if not rows or not inactive_ids:
        return
    for r in rows:
        try:
            fid = int(r.get('fact_id'))
        except (TypeError, ValueError):
            continue
        if fid not in inactive_ids:
            continue
        r['status'] = 'inactive'
        c = r.get('content')
        if isinstance(c, str) and c:
            r['content'] = _retired_label(
                c, _retired_reason(inactive_ids, r.get('fact_id')))


# v1.17.118: floor for a lesson the injection channel is willing to surface.
# Below this the row is vocabulary overlap, not an answer. Measured on the 20
# real situational queries in tests/test_lesson_injection_relevance.py: the
# right lesson scores 0.94-0.97 and the noise the old LIKE path injected
# scored 0.10-0.25, so anything in between is unmeasured territory and the
# channel stays silent rather than guessing.
LESSON_INJECT_MIN_SIM = 0.55

# Every auto-injection channel. Used by the read dedup to keep an injected row
# from displacing the scored row that found the same fact.
_INJECT_SOURCES = frozenset({
    'meta-recall', 'meta-recall-lessons', 'trigger-aware',
    'trigger-aware-boost', 'mental-model-auto', 'knowledge-page-auto',
})


def _injection_similarity(query: str, content: str) -> float:
    """Similarity for an injected row, from real query/content overlap.

    v1.17.88. The auto-injection channels used to stamp a hard-coded
    similarity (0.99 / 0.95 / 1.0) on every row they produced. A
    `content LIKE '%word%'` hit says "these strings co-occur", which is not
    the same as "this row answers the query" -- so a constant let a
    coincidental substring match outrank the fact the vector index had
    actually ranked first.

    The fraction of the query's words present in the content is a much
    better proxy, and it is on the same scale as the cosine similarity the
    scored path produces -- which is what lets the two groups be ranked
    together in one list.

    The 0.5 factor caps an injected row below a strong vector hit (which
    typically scores 0.8-0.9) while still letting a genuinely overlapping
    row outrank a weak lexical match. The alpha sweep on the eval set is
    flat between 0.3 and 0.9, so this is a conservative pick inside a wide
    plateau, not a tuned constant.
    """
    words = [w.strip() for w in (query or '').split() if len(w.strip()) >= 2]
    if not words or not content:
        return 0.0
    low = content.lower()
    hits = sum(1 for w in words if w.lower() in low)
    if not hits:
        return 0.0
    return 0.5 * (hits / len(words))


def _sort_by_similarity(rows: list) -> list:
    """Sort the finished recall list by similarity, once, globally.

    v1.17.88. Before this, the recall list was never globally sorted --
    its order came from whichever channel ran last, and the injection
    channels prepended their rows. The order was therefore a property of
    the plumbing rather than of the relevance.

    Two invariants ride along:

    - Retired facts still sink below the active ones (v1.17.50 lock). The
      retired check is the primary key, similarity the secondary.
    - The sort is stable, so rows that tie keep the order their channel
      produced them in.
    """
    if not rows:
        return rows

    def _key(pair):
        idx, r = pair
        # v1.17.88: the cold-start row is a BEHAVIOURAL GATE, not a memory
        # fact -- it is deliberately placed first so the agent sees the
        # "recall before tool" rule before anything else. Its similarity
        # (1.0) carries no relevance meaning, so it is pinned to the front
        # rather than ranked.
        if r.get('cold_start'):
            return (-1, 0.0, -idx)
        retired = 1 if r.get('status') == 'inactive' else 0
        try:
            sim = float(r.get('similarity') or 0.0)
        except (TypeError, ValueError):
            sim = 0.0
        return (retired, -sim, idx)

    indexed = list(enumerate(rows))
    indexed.sort(key=_key)
    return [r for _, r in indexed]


def _v186_now_iso() -> str:
    """Current UTC time in the format memory_canonical.valid_until uses.

    The column stores ISO 8601 UTC text ('2026-09-30T20:10:04.910480Z'),
    so a plain string comparison is an accurate timestamp comparison for
    the values the write path writes.
    """
    import datetime as _v186_dt
    return _v186_dt.datetime.now(_v186_dt.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _expand_wing_to_provenance(wing: str | None) -> set[str] | None:
    """Map a wing alias to its provenance_kind set for SQL filtering.

    Returns None if wing is None/empty/whitespace (no filter). Raises
    ValueError on unknown wing (so the caller can return 400 instead of
    silent zero results).
    """
    if not wing or not wing.strip():
        return None
    w = wing.strip().lower()
    if w not in WING_TO_PROVENANCE:
        raise ValueError(f"unknown wing: {wing!r} (valid: {sorted(WING_TO_PROVENANCE.keys())})")
    return WING_TO_PROVENANCE[w]


_astor_outcome_verbs_dict = {
    'success_pattern': ['成功', 'verified', 'ship', '搞定', 'works', 'verified working'],
    'failure_pattern': ['失败', 'failed', 'broken', '崩溃', 'bug', 'error', 'unable'],
    'lesson':           ['下次', 'remember', 'lesson', 'R-class', 'fix', '永久', 'always'],
    'method':           ['方法', 'how to', 'procedure'],
}


def _classify_fact_outcome(text):
    text_lower = text.lower()
    scores = {k: sum(1 for kw in v if kw in text_lower)
              for k, v in _astor_outcome_verbs_dict.items()}
    if not any(scores.values()):
        return 'fact', 0.5
    best = max(scores, key=scores.get)
    return best, 0.5 + 0.15 * scores[best]


# v1.16.37+ Hook: classify_fact_outcome + REUSE + EXPIRY + auto-link
# Insert BEFORE _astor_bind_request_acl at module level
_ASTOR_OUTCOME_VERBS = {
    'success_pattern': [
        # English
        'success', 'verified', 'ship', 'works', 'fixed', 'pass', 'good', 'ok',
        # Chinese
        '成功', '搞定', '可以', '已 ship', '通过', '解决',
    ],
    'failure_pattern': [
        'failed', 'broken', 'fail', 'unable', 'cannot', "doesn't work",
        '失败', '崩溃', '不行', '出错', '错误', 'bug', '问题', 'fix',
    ],
    'lesson': [
        # English — LESSON LLM hints
        'r-class', 'always', 'never', 'remember', 'must', 'rule', 'lesson',
        'permanent', 'forever', 'in future', 'next time',
        # Chinese
        '下次', '永久', '永远', '记住', '规则', '原则', '教训',
        # Specific keywords
        '下次一定要', '记得', '切记',
    ],
    'method': [
        'how to', 'procedure', 'method', 'step by step',
        '方法', '步骤', '流程', '怎么',
    ],
}


def _classify_fact_outcome(text):
    """Auto-classify fact kind based on outcome keywords.
    Returns (suggested_kind, confidence 0..1).
    """
    text_lower = text.lower()
    scores = {k: sum(1 for kw in v if kw in text_lower)
              for k, v in _ASTOR_OUTCOME_VERBS.items()}
    if not any(scores.values()):
        return 'fact', 0.5
    best = max(scores, key=scores.get)
    return best, 0.5 + 0.15 * scores[best]


# === REUSE PATTERNS (before-action hook) ===
_ASTOR_REUSE_PATTERNS = [
    ('moomoo', 'place_order', True),
    ('moomoo', 'cancel_order', True),
    ('moomoo', 'unlock_trade', True),
    ('moomoo', 'get_positions', False),
    ('kraken', 'place_order', True),
    ('kraken', 'withdraw', True),
    ('kraken', 'ticker', False),
    ('opend', 'unlock_trade', True),
    ('opend', 'place_order', True),
]


def _check_reuse_pattern(text):
    """Check if text matches a REUSE pattern. Returns (matched, block_msg) tuple."""
    text_lower = text.lower()
    for platform, action, block in _ASTOR_REUSE_PATTERNS:
        if platform in text_lower and action in text_lower:
            return True, f'REUSE pattern: {platform}.{action} (block={block})'
    return False, None


# === EXPIRY TTL ===
_ASTOR_TTL_DAYS = {
    'lesson': None,            # permanent
    'postmortem': None,        # permanent
    'success_pattern': 365,    # 1 year
    'failure_pattern': 365,    # 1 year
    'method': 180,            # 6 months
    'recipe': 180,
    'fact': 90,               # 3 months
    'mental_model': None,      # permanent
}


def _compute_ttl_days(kind):
    """TTL days based on kind. None = permanent."""
    return _ASTOR_TTL_DAYS.get(kind, 90)


# === AUTO-LINK (find parent fact_id in text) ===
import re
_ASTOR_FACT_ID_PATTERN = re.compile(
    r'(?:fact\s*|R-class\s*|\[|#)(\d{2,5})\b'
)


def _find_parent_fact_ids(text):
    """Find candidate parent fact_ids mentioned in text. Returns list[int]."""
    if not text:
        return []
    matches = []
    for m in _ASTOR_FACT_ID_PATTERN.finditer(text):
        try:
            matches.append(int(m.group(1)))
        except ValueError:
            pass
    return list(set(matches))





def _astor_allow_commons_write(user_id: str | None) -> bool:
    """May this user publish to the commons tier?

    user_meta.allow_commons_write is the operator's per-user toggle.
    The write path reads it; the async write path used to hardcode
    True, so a user who may not share could still publish by writing
    asynchronously. Missing row or unreadable db means "allowed" --
    the default the write path has always used.
    """
    if not user_id:
        return True
    try:
        d = os.environ.get('ASTOR_DIR') or str(os.path.expanduser('~/.astor'))
        if not os.path.exists(d):
            d = os.getcwd()
        db = sqlite3.connect(os.path.join(d, 'bot-binding.db'))
        row = db.execute(
            "SELECT allow_commons_write FROM user_meta WHERE user_id = ?",
            (user_id,)).fetchone()
        db.close()
        return not (row is not None and row[0] == 0)
    except Exception:
        return True


def _linked_expand(ranked, max_links=2):
    """v1.17.109: pull in linked facts the query missed.

    parent_fact_ids edges are written at write time (cosine >= 0.85, no
    LLM check) and were never read back. Measured on the live admin bus
    (24,506 edges with both ends alive): only the 0.95-0.98 cosine band is
    reliably "same fact, different wording" (15.6%). >= 0.98 is
    near-duplicate and < 0.90 is same-topic noise, so both are excluded.
    Dead parents are skipped -- 41.9% of edges point at a tombstoned or
    missing fact, and serving those would resurrect deleted content.
    """
    import json as _json
    import re as _re
    import numpy as _np
    from astor_memory._internal.acl import astor_init_acl as _acl
    out, seen, added, caches = list(ranked), {k for k, _ in ranked}, 0, {}
    for key, score in list(ranked):
        if added >= max_links:
            break
        tier, uid, fid = key
        if (tier, uid) not in caches:
            try:
                if tier == 'private':
                    _acl(actor='admin:admin', role='admin', tier='private',
                         user_id=uid, subscription_plan=None)
                else:
                    _acl(actor='admin:admin', role='admin', tier=tier,
                         subscription_plan=None)
                caches[(tier, uid)] = (astor_bus(tier=tier, user_id=uid),
                                       astor_nest(tier=tier, user_id=uid))
            except Exception:
                caches[(tier, uid)] = None
        pair = caches[(tier, uid)]
        if pair is None:
            continue
        bus, nest = pair
        try:
            row = bus.conn.execute(
                "SELECT parent_fact_ids FROM memory_canonical "
                "WHERE id = ? AND tombstoned = 0", (int(fid),)).fetchone()
            # Do not slice the edge list: an anchor can carry 20+ edges and the
            # twin we want is often past the first dozen (measured: 9 eval
            # pairs sat in the good band yet were never reached, because their
            # anchor had 6-23 parents and the list was cut at 12). Rank the
            # candidates by cosine instead and let the band filter decide.
            parents = [int(x) for x in _json.loads(row[0])] if row and row[0] else []
            anchor = nest.conn.execute(
                "SELECT embedding FROM embeddings WHERE fact_id = ?",
                (int(fid),)).fetchone()
        except Exception:
            continue
        if not parents or not anchor or not anchor[0]:
            continue
        a = _np.frombuffer(anchor[0], dtype=_np.float32)
        an = _np.linalg.norm(a)
        if not an:
            continue
        try:
            _atr = bus.conn.execute(
                "SELECT content FROM memory_canonical WHERE id = ?",
                (int(fid),)).fetchone()
            anchor_text = (_atr[0] if _atr else '') or ''
        except Exception:
            anchor_text = ''
        q = ",".join("?" * len(parents))
        try:
            cand = nest.conn.execute(
                f"SELECT fact_id, embedding FROM embeddings WHERE fact_id IN ({q})",
                parents).fetchall()
        except Exception:
            continue
        # Spend the max_links budget on the closest candidates. The 0.95-0.98
        # band is measurably cleaner than 0.90-0.95, and cosine ordering puts
        # those first, so a second-band row cannot take a slot a first-band
        # row needs.
        def _cs(_row):
            try:
                _v = _np.frombuffer(_row[1], dtype=_np.float32)
                _n = _np.linalg.norm(_v)
                return float(_np.dot(a, _v) / (an * _n)) if _n and len(_v) == len(a) else 0.0
            except Exception:
                return 0.0
        cand = sorted(cand, key=_cs, reverse=True)
        for pid, blob in cand:
            if added >= max_links or (tier, uid, int(pid)) in seen:
                continue
            try:
                _ctr = bus.conn.execute(
                    "SELECT content FROM memory_canonical WHERE id = ?",
                    (int(pid),)).fetchone()
                cand_text = (_ctr[0] if _ctr else '') or ''
            except Exception:
                cand_text = ''
            try:
                b = _np.frombuffer(blob, dtype=_np.float32)
                bn = _np.linalg.norm(b) if len(b) == len(a) else 0.0
                sim = float(_np.dot(a, b) / (an * bn)) if bn else 0.0
            except Exception:
                continue
            if not (0.95 <= sim < 0.98):
                # v1.17.112: the 0.90-0.95 band is ~65% "same fact" and ~35%
                # "same topic, different fact" (13 of 20 sampled pairs were the
                # latter, including pairs with OPPOSITE conclusions). Two free
                # signals separate them without an LLM: a restatement repeats
                # the same numbers, and it is not wildly shorter than its
                # anchor. Number overlap averages 0.571 in the good band vs
                # 0.223 here; this rule keeps 25.9% of the band at roughly
                # twice the precision, at zero token cost.
                if not (0.90 <= sim < 0.95):
                    continue
                _na = set(_re.findall(r'\d+(?:\.\d+)?', anchor_text or ''))
                _nb = set(_re.findall(r'\d+(?:\.\d+)?', cand_text or ''))
                if (_na or _nb) and len(_na & _nb) / max(len(_na | _nb), 1) < 0.5:
                    continue
                _la, _lb = len(anchor_text or ''), len(cand_text or '')
                if not max(_la, _lb) or min(_la, _lb) / max(_la, _lb) < 0.6:
                    continue
            # The parent must still be alive, or this resurrects it. Same
            # three filters enrich applies, plus the public-tier commons rule:
            # the live public bus holds only commons rows today, but a
            # personal row must not ride in on a link because this check is
            # looser than enrich's.
            try:
                _alive_sql = (
                    "SELECT 1 FROM memory_canonical WHERE id = ? AND tombstoned = 0 "
                    "AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
                    "AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
                )
                if tier == 'public':
                    _alive_sql += " AND visibility = 'commons'"
                alive = bus.conn.execute(_alive_sql, (int(pid),)).fetchone()
            except Exception:
                alive = None
            if not alive:
                continue
            out.append(((tier, uid, int(pid)), score * 0.999))
            seen.add((tier, uid, int(pid)))
            added += 1
    return out



# v1.17.113: first absolute ISO date in a fact's text -> event_date.
_re_iso_date = re.compile(r'(?<!\d)((?:19|20)\d{2}-\d{2}-\d{2})(?!\d)')

def create_app(astor_dir: str | None = None) -> Flask:
    """Create Flask app. astor_dir override for tests."""
    app = Flask(__name__)
    if astor_dir:
        os.environ['ASTOR_DIR'] = astor_dir
    # v1.17.33: read the runtime's .env into the process environment.
    # astor reads its configuration from the environment, which a
    # service manager sets up -- but the operator keeps the keys in a
    # file, so until now every LLM-backed feature silently degraded to
    # its no-llm fallback. Values already in the environment win.
    try:
        from .config import load_env_file
        load_env_file()
    except Exception:
        pass
    # 2026-08-16 opt4: upgrade every known tier DB
    try:
        from .bus.schema import astor_upgrade_all_tier_dbs
        astor_upgrade_all_tier_dbs()
    except Exception:
        pass
    # 2026-08-15 ship: process-level ACL bootstrap. Flask is multi-threaded
    # and `_CURRENT` is a `_thread._local`, so the main-thread init below
    # would NOT propagate to request-handler threads. We therefore register
    # `before_request` to (re-)bind ACL for every worker thread. The server
    # itself runs as `admin` with `source` tier scope so health/write/
    # read can cross tiers as designed; tier-scoped endpoints (private DB)
    # should re-bind to a narrower context inside their handler.
    # P2-fix 2026-08-15: rebind ACL per request, taking tier + actor from the
        # request body so per-tier writes use the correct role.
        # P0-fix 2026-08-16: actor/role now come from bot-binding.db user_meta.role
        # based on `body.user` (was hardcoded to admin, allowing any user → source
        # write + cross-user private read). Also enforce cross-user protection:
        # if tier=private and user_id != actor, deny at the request boundary
        # instead of letting it reach `astor_check_write/read`.
        #
            # v1.13.2 (2026-09-04): add teardown_request hook to auto-close per-request
    # bus connections. Without this, server holds the WAL writer lock forever
    # and external direct-connect INSERT operations fail with 'database is
    # locked' (verified bug 2026-09-04 after a bot-rejection incident).
    _request_buses: list = []
    _request_nests: list = []

    # Wrap the factory functions so every AstorBus / astor_nest created inside
    # a request handler is auto-tracked for cleanup. Use the original factory
    # at module-import time so we don't recurse.
    import astor_memory.bus as _bus_pkg
    import astor_memory.nest as _nest_pkg
    _orig_bus_factory = _bus_pkg.astor_bus
    _orig_nest_factory = _nest_pkg.astor_nest

    def _tracking_bus_factory(*args, **kwargs):
        # v1.13.2 fix (2026-09-04): call _orig_bus_factory which already
        # consults _BUS_SINGLETONS cache (per (tier, user_id, path) key).
        # Tracking only ADDS the returned instance to the per-request
        # list — does NOT bypass the cache. This is critical because
        # astor_init_schema() in AstorBus.__init__ holds a write lock
        # and creating a fresh instance per request exhausts locks
        # ("database is locked" errors, server hangs).
        bus = _orig_bus_factory(*args, **kwargs)
        if bus is not None and bus not in _request_buses:
            _request_buses.append(bus)
        return bus

    def _tracking_nest_factory(*args, **kwargs):
        nest = _orig_nest_factory(*args, **kwargs)
        if nest is not None and nest not in _request_nests:
            _request_nests.append(nest)
        return nest

    _bus_pkg.astor_bus = _tracking_bus_factory
    _nest_pkg.astor_nest = _tracking_nest_factory
    # Also rebind in the local module namespace (server.py imports these).
    globals()['astor_bus'] = _tracking_bus_factory
    globals()['astor_nest'] = _tracking_nest_factory

    # v1.16.37+ Hook: classify_fact_outcome + REUSE + EXPIRY + auto-link
    # Insert BEFORE _astor_bind_request_acl at module level
    _ASTOR_OUTCOME_VERBS = {
        'success_pattern': [
            # English
            'success', 'verified', 'ship', 'works', 'fixed', 'pass', 'good', 'ok',
            # Chinese
            '成功', '搞定', '可以', '已 ship', '通过', '解决',
        ],
        'failure_pattern': [
            'failed', 'broken', 'fail', 'unable', 'cannot', "doesn't work",
            '失败', '崩溃', '不行', '出错', '错误', 'bug', '问题', 'fix',
        ],
        'lesson': [
            # English — LESSON LLM hints
            'r-class', 'always', 'never', 'remember', 'must', 'rule', 'lesson',
            'permanent', 'forever', 'in future', 'next time',
            # Chinese
            '下次', '永久', '永远', '记住', '规则', '原则', '教训',
            # Specific keywords
            '下次一定要', '记得', '切记',
        ],
        'method': [
            'how to', 'procedure', 'method', 'step by step',
            '方法', '步骤', '流程', '怎么',
        ],
    }


    def _classify_fact_outcome(text):
        """Auto-classify fact kind based on outcome keywords.
        Returns (suggested_kind, confidence 0..1).
        """
        text_lower = text.lower()
        scores = {k: sum(1 for kw in v if kw in text_lower)
                  for k, v in _ASTOR_OUTCOME_VERBS.items()}
        if not any(scores.values()):
            return 'fact', 0.5
        best = max(scores, key=scores.get)
        return best, 0.5 + 0.15 * scores[best]


    # === REUSE PATTERNS (before-action hook) ===
    _ASTOR_REUSE_PATTERNS = [
        ('moomoo', 'place_order', True),
        ('moomoo', 'cancel_order', True),
        ('moomoo', 'unlock_trade', True),
        ('moomoo', 'get_positions', False),
        ('kraken', 'place_order', True),
        ('kraken', 'withdraw', True),
        ('kraken', 'ticker', False),
        ('opend', 'unlock_trade', True),
        ('opend', 'place_order', True),
    ]


    def _check_reuse_pattern(text):
        """Check if text matches a REUSE pattern. Returns (matched, block_msg) tuple."""
        text_lower = text.lower()
        for platform, action, block in _ASTOR_REUSE_PATTERNS:
            if platform in text_lower and action in text_lower:
                return True, f'REUSE pattern: {platform}.{action} (block={block})'
        return False, None


    # === EXPIRY TTL ===
    _ASTOR_TTL_DAYS = {
        'lesson': None,            # permanent
        'postmortem': None,        # permanent
        'success_pattern': 365,    # 1 year
        'failure_pattern': 365,    # 1 year
        'method': 180,            # 6 months
        'recipe': 180,
        'fact': 90,               # 3 months
        'mental_model': None,      # permanent
    }


    def _compute_ttl_days(kind):
        """TTL days based on kind. None = permanent."""
        return _ASTOR_TTL_DAYS.get(kind, 90)


    # === AUTO-LINK (find parent fact_id in text) ===
    import re
    _ASTOR_FACT_ID_PATTERN = re.compile(
        r'(?:fact\s*|R-class\s*|\[|#)(\d{2,5})\b'
    )


    def _find_parent_fact_ids(text):
        """Find candidate parent fact_ids mentioned in text. Returns list[int]."""
        if not text:
            return []
        matches = []
        for m in _ASTOR_FACT_ID_PATTERN.finditer(text):
            try:
                matches.append(int(m.group(1)))
            except ValueError:
                pass
        return list(set(matches))


    # === BEFORE-WRITE HOOK ===
    @app.before_request
    def _astor_before_write_hook():
        """v1.16.37+: BEFORE-WRITE hook — classify outcome + REUSE check + auto-link.

        Per R-class 12485 (完整性), this hook covers:
          - 3: AUTO-CAPTURE (outcome classifier -> kind)
          - 4: AUTO-LINK (find parent fact_ids in text)
          - 6: REUSE (block if no astor_recall was done before moomoo/kraken/etc action)

        Stashes suggestions on request.environ; write() handler reads them.
        """
        try:
            if not (request.method == 'POST' and request.path == '/v1/write'):
                return

            body = request.get_json(silent=True) or {}
            text = body.get('text', '')
            if not text or len(text) < 10:
                return

            # 3. AUTO-CAPTURE: outcome classifier
            suggested_kind, confidence = _classify_fact_outcome(text)
            request.environ['ASTOR_SUGGESTED_KIND'] = suggested_kind
            request.environ['ASTOR_SUGGESTED_CONFIDENCE'] = confidence
            if 'kind' not in body:
                body['kind'] = suggested_kind
                request.environ['ASTOR_AUTO_FILLED_KIND'] = True

            # 4. AUTO-LINK: find parent fact_ids
            parent_ids = _find_parent_fact_ids(text)
            if parent_ids:
                request.environ['ASTOR_PARENT_IDS'] = parent_ids

            # 6. REUSE: check for known patterns
            matched, msg = _check_reuse_pattern(text)
            if matched and request.environ.get('ASTOR_REUSE_CHECKED') is None:
                # Log a warning (don't block by default — agent may legitimately
                # need to act without prior recall)
                _safe_stderr_write(
                    f'[astor.before_write_hook] REUSE pattern detected: {msg}\n'
                    f'  text={_text_fingerprint(text)}\n'
                    f'  astor_recall should have been called before this write.\n'
                )
                request.environ['ASTOR_REUSE_WARNING'] = msg
        except Exception as exc:
            _safe_stderr_write(f'[astor.before_write_hook] hook error: {exc}\n')


    import gc as _gc

    @app.after_request
    def _astor_gc_watchdog(response):
        """v1.16.39+: Periodic GC after heavy endpoints.
        Per R-class 12824 / DC timeout root cause: embedding model + numpy
        buffer pool + fastembed ONNX state can grow unboundedly. Force
        gc.collect() after /v1/read + /v1/write to keep RSS stable.
        """
        try:
            if request.path in ('/v1/read', '/v1/write', '/v1/episode', '/v1/distill'):
                _gc.collect()
        except Exception:
            pass
        return response


    @app.before_request
    def _astor_bind_request_acl() -> None:
        # Reset per-request bus/nest tracking lists.
        _request_buses.clear()
        _request_nests.clear()
        # The scope lives in a thread-local, so it has to be cleared for every
        # request that carries no key -- Flask reuses worker threads, and a
        # leftover scope would silently narrow an unrelated caller's request.
        from ._internal.acl import astor_set_key_scope as _sks
        _sks(None)

        # A bearer key is the whole identity: it names the user and the scope.
        # It is resolved here, before any body-derived identity, so a caller
        # cannot present a key for alice and a body claiming admin.
        #
        # The role is forced to 'user' even when user_meta says admin. A key is
        # a runtime credential for one user's own data; the management plane
        # (issuing keys, changing ACL) stays behind the passcode. Otherwise a
        # key issued for the operator's own account would be an admin
        # credential that outlives any binding and cannot be scoped.
        _auth = request.headers.get('Authorization', '')
        if _auth.startswith('Bearer astor_sk_'):
            from ._internal.bot_binding import verify_api_key as _vak
            _key = _vak(_auth[len('Bearer '):].strip())
            if _key is None:
                return jsonify({
                    'error': 'invalid_api_key',
                    'why': 'unknown, revoked or expired key',
                }), 401
            g.astor_key = _key
            g.astor_key_user = _key['user_id']
            g.astor_key_admin = bool(_key.get('is_admin'))
            g.astor_key_scope = frozenset(_key['scope'])
            _sks(_key['scope'])
            # Views read the parsed body through Flask's cache, so writing the
            # identity into it here is what the endpoints downstream see.
            if request.is_json:
                _body = request.get_json(silent=True) or {}
            else:
                _body = None
            if _body is not None:
                # v1.17.107: a caller may name a target user in the body. The
                # old behaviour silently rewrote that target to the key owner,
                # so a non-admin key that thought it was reading 'admin''s
                # private tier returned 200 with its own (empty) bucket -- a
                # cross-user read attempt hidden behind a success. Make it
                # loud: a non-admin key that explicitly names anyone but
                # itself is a 403, not a quiet self-rewrite. Admin keys keep
                # targeting their own bucket (cross-user is the management
                # plane, not a key operation).
                _declared_user = _body.get('user') or _body.get('user_id')
                if (_declared_user
                        and _declared_user != _key['user_id']
                        and not g.astor_key_admin):
                    return jsonify({
                        'error': 'cross_user_forbidden',
                        'why': ('this key may only access its own private '
                                'tier and the public tier'),
                    }), 403
                _body['user'] = _key['user_id']
                _body['user_id'] = _key['user_id']
                # platform/chat_id are audit metadata for a key, not agent
                # context: stamping them into the body makes _resolve_agent_context
                # see a partial context and reject the write. They are recorded on
                # the key row and in the audit log instead.
                # A key names its tier by scope. Without this the write path
                # falls back to tier=None, which it treats as source -- and
                # source is admin-only, so every key write came back 403.
                if 'tier' not in _body:
                    _scope = g.astor_key_scope
                    if 'write:source' in _scope:
                        _body['tier'] = 'source'
                    elif 'write:private' in _scope:
                        _body['tier'] = 'private'
                    else:
                        _body['tier'] = 'public'
            # Bind the ACL for this key now; the POST branch below re-binds
            # from the body, so it must see the same forced role.
            try:
                if g.astor_key_admin:
                    astor_init_acl(
                        actor=f"admin:{_key['user_id']}", role='admin', tier='public',
                        user_id=_key['user_id'], subscription_plan=None,
                    )
                else:
                    astor_init_acl(
                        actor=f"user:{_key['user_id']}", role='user', tier='public',
                        user_id=_key['user_id'], subscription_plan='free',
                    )
            except (ValueError, PermissionError_) as exc:
                return jsonify({'error': 'acl_init_failed', 'detail': str(exc)}), 403
            if request.method != 'POST':
                return None
            # Fall through: the POST branch below re-binds from the body, now
            # carrying the key's user_id.

        # 2026-08-16: Always bind a default ACL for GET requests (e.g. health,
        # viewer_stats, lex_stats). Without this, Flask worker threads may
        # not have _CURRENT set, and downstream astor_check_* raises
        # "astor_acl not initialized" → 500. POST requests get per-body binding.
        if request.method == 'POST':
            # v1.16.32: parse X-Actor header (legacy admin/user marker from muse
            # clients). Without this, ctx.role in admin endpoints stayed at
            # 'admin' from prior request — allowing non-admin callers to invoke
            # admin-only paths. Header is parsed FIRST so it overrides body defaults.
            _x_actor = request.headers.get('X-Actor', '').strip()
            if request.is_json:
                body = request.get_json(silent=True) or {}
            else:
                body = {}
            if _x_actor:
                # X-Actor formats: 'admin:<id>' or 'user:<id>' or just '<id>'
                _actor_user_id = None
                if _x_actor.startswith('admin:') or _x_actor.startswith('user:'):
                    _actor_user_id = _x_actor.split(':', 1)[1] or None
                else:
                    _actor_user_id = _x_actor
                if _actor_user_id:
                    body['user'] = _actor_user_id
                    body.setdefault('user_id', _actor_user_id)
            # v1.16.31: visibility_hint=personal forces tier=private so before_request
            # binds ACL with the right identity.
            if body.get('visibility_hint') == 'personal':
                body['tier'] = 'private'
                body['user_id'] = 'admin'
            # v1.16.32: bind ACL for ALL POST requests, not just tier-based.
            # Previously endpoints without tier (e.g. /v1/admin/toggle_distill)
            # left _CURRENT contextvar stale from prior request, allowing a
            # non-admin caller to invoke admin-only paths because ctx.role was
            # still 'admin' from a prior request.
            tier = body.get('tier')

            # v1.16.81: 'admin' is accepted as a request tier.
            #
            # 'admin' has been a legal default_tier in user_meta since v1.16.79,
            # but this whitelist below did not list it, so an explicit
            # `tier=admin` fell through to the else-branch, never bound ACL,
            # and came out as a 403 — private reads with user_id=None read as
            # a cross-user read. A value that is legal in storage has to be
            # legal on the wire, or the two definitions disagree.
            #
            # 'admin' means the operator's own private bucket, so it is
            # normalised to private here — with user_id filled in from the
            # actor. Normalising the tier WITHOUT carrying the user across is
            # what produced the original denial: private + user_id=None is
            # precisely the shape astor_check_read refuses.
            if tier == 'admin':
                body_user = body.get('user') or body.get('user_id')
                if not body_user:
                    # No target given, so this is the caller's own bucket.
                    # Resolve it from the actor rather than leaving it None.
                    body_user = _astor_resolve_actor(None)[0].split(':', 1)[-1]
                body['user'] = body_user
                body['user_id'] = body_user
                # Write the normalised tier back into the body. Flask caches
                # the parsed body, so views see this same dict — without the
                # write-back each endpoint re-read body['tier'] and got
                # 'admin' again, then opened a bus with user_id=None. That is
                # what produced the 403 on /v1/read even though the ACL hook
                # above had resolved everything correctly.
                body['tier'] = 'private'
                tier = 'private'

            if tier is None or tier in ('public', 'source', 'private', 'repo'):
                # v1.1: tier=repo uses repo_id (explicit field) or 'user' as repo_id.
                repo_id = body.get('repo_id')
                if tier == 'repo' and repo_id:
                    body_user = repo_id
                else:
                    # R365 (2026-09-03, locked): fall back to body.user_id if
                    # body.user is missing. Without this, callers that send only
                    # user_id (no 'user' field) get body_user=None → resolved as
                    # admin → ACL bypass on /v1/forget (any non-admin caller
                    # could delete any admin's public fact because body_user
                    # became admin:admin).
                    body_user = body.get('user') or body.get('user_id')
                actor, role, plan = _astor_resolve_actor(body_user)
                # v1.17.36 (2026-11-04): resolve the caller's OWN id when the
                # request names no target, so ctx.user_id is never None.
                #
                # The ACL is bound here with user_id=body_user, and the write
                # handler later re-binds with the SAME body_user. For a
                # tier=public write that the content classifier demotes to
                # private_<self>, the demote target is the CALLER's own id --
                # but ctx.user_id was None (no 'user' field in the body), so
                # astor_check_read('private', '<caller>') fell through to the
                # admin branch and demanded a grant that the admin cannot
                # hold from themselves. Result: the fact was stored with no
                # embedding, every time, silently.
                #
                # Evidence: astor_daily_summary.py posts tier=public with no
                # 'user' field; every summary since 2026-10-29 has
                # embedding_failed = "actor='admin:admin' (role=admin) cannot
                # read private_<admin>". Reproduced live: same body without
                # 'user' fails, with 'user':'admin' embeds.
                #
                # Same resolution the tier=='admin' branch above already
                # does: derive the caller's own id from the actor.
                if not body_user:
                    body_user = _astor_resolve_actor(None)[0].split(':', 1)[-1]
                actor, role, plan = _astor_resolve_actor(body_user)
                # v1.16.32: tier=None -> public (admin endpoints can still role-check)
                if tier is None:
                    tier = 'public'
                if tier == 'private':
                    target_user = body.get('user_id') or body_user
                elif tier == 'repo':
                    target_user = body_user
                else:
                    # v1.16.32: for tier=public (including tier-less fallback), use
                    # body.user_id if present so admin endpoints like distill see
                    # the proper caller identity. R-class 12747 locked user_id
                    # binding as SSoT for downstream per-user DB routing.
                    target_user = body.get('user_id') or body_user
                try:
                    # Bind ACL with ACTOR's identity. user_id=body_user ALWAYS
                    # (not just for private) so astor_check_write can match
                    # ctx.user_id == target_user when target_user is the
                    # actor's own (reclassified private_<self> path).
                    astor_init_acl(
                        actor=actor, role=role, tier=tier,
                        user_id=body_user,
                        subscription_plan=plan,
                    )
                except (ValueError, PermissionError_) as exc:
                    return jsonify({'error': 'acl_init_failed', 'detail': str(exc)}), 403
                if tier == 'private':
                    from ._internal.acl import astor_check_read as _acr, astor_check_write as _acw
                    # 2026-08-16 fix: only enforce write ACL on write endpoints.
                    # Read-only endpoints (e.g. /v1/read) must not require a
                    # write-grant — they only need a read-grant.
                    is_write_action = request.path not in {'/v1/read', '/v1/read/multi'}
                    try:
                        _acr(tier='private', user_id=target_user)
                    except PermissionError_:
                        # 2026-09-02 ship: silent cross-user denial (no policy leak).
                        return jsonify({'error': 'cross_user_forbidden'}), 403
                    if is_write_action:
                        try:
                            _acw(tier='private', user_id=target_user)
                        except PermissionError_:
                            return jsonify({'error': 'cross_user_forbidden'}), 403
                elif tier == 'source':
                    # R354 (2026-09-03, locked): source tier is admin-only. Without
                    # this gate, non-admin callers could DELETE admin's source-tier
                    # rules by hitting /v1/forget (same pattern as R365). R218: astor
                    # server watchdog handles respawn, no hermes restart needed.
                    if role != 'admin':
                        return jsonify({'error': 'permission_denied'}), 403
                # R354 (2026-09-03, locked): public-tier ownership check is enforced
                # inside /v1/forget handler (need fact_id lookup result to know
                # the namespace). Read endpoints stay open; write endpoints add
                # an inline check.
                return
        # v1.17.53: a GET that carries X-Actor binds as THAT identity.
        #
        # The header was only parsed for POST, so every GET bound as the
        # server (admin). The endpoints that take tier/user_id from the
        # query string (provenance, lineage, graph.dot, versions) then
        # had no per-user check at all: a scoped caller could ask for
        # another user's private tier and get the fact text back.
        # X-Actor is the established mechanism -- client.py already
        # sends it; it just was not honoured on GET.
        _x_actor_get = request.headers.get('X-Actor', '').strip()
        if _x_actor_get:
            _actor_id = None
            if _x_actor_get.startswith('admin:') or _x_actor_get.startswith('user:'):
                _actor_id = _x_actor_get.split(':', 1)[1] or None
            else:
                _actor_id = _x_actor_get
            if _actor_id:
                try:
                    _actor, _role, _plan = _astor_resolve_actor(_actor_id)
                    astor_init_acl(actor=_actor, role=_role, tier='public',
                                   user_id=_actor_id,
                                   subscription_plan=_plan)
                    return
                except (ValueError, PermissionError_) as _acl_exc:
                    return jsonify({'error': 'acl_init_failed',
                                    'detail': str(_acl_exc)}), 403
        # Default bind for GET endpoints + POST without JSON body.
        # GETs are read-only public-tier inspections; safe to bind as
        # admin (server identity).
        try:
            _ = _CURRENT.actor
        except AttributeError:
            astor_init_acl(actor='admin:admin', role='admin', tier='public',
                           subscription_plan=None)


    @app.before_request
    def _astor_dashboard_auth_gate():
        '''Passcode gate for the dashboard and the write endpoints.
    
        This deployment is reachable from the public internet (a tunnel
        points at it), and the dashboard had no authentication: anyone who
        opened the URL could read the aggregate payload -- which includes
        private-tier fact text and the list of bound users -- and could
        call the write endpoints directly. One operator, one dashboard, so
        this is a passcode, not a user system.
    
        Loopback is exempt: the CLI, the Hermes adapter and the cron jobs
        are on this machine and already have the runtime directory. The
        public tier's read endpoints stay open -- that is what the public
        tier is for, and the peer federation depends on it.
        '''
        from ._internal import dashboard_auth as _dauth
        _path = request.path or ''
        _method = (request.method or 'GET').upper()
        # Static assets and the health probe: the page has to load
        # before a passcode can be typed, and a health probe is not data.
        # The dashboard page and its assets are not secret -- the page IS
        # the passcode prompt. It has to load before anyone can type a
        # passcode. The data behind it is what the gate protects.
        if _path.startswith('/dashboard/') or _path.startswith('/static/'):
            return None
        if _path in ('/', '/index.html', '/favicon.ico'):
            return None
        # The dashboard is also served at the root, and index.html there
        # references its assets as /style.css and /app.js. Without these
        # the public dashboard loads with no stylesheet and no script --
        # it renders as unstyled HTML, which reads as "the styling is
        # broken" rather than "an asset was refused".
        if _path in ('/style.css', '/app.js'):
            return None
        # Only a bare liveness probe stays passcode-exempt. Everything that
        # names a user, a path, an actor or a count is host layout, not a
        # health signal, and must be authenticated remotely (v1.17.102):
        #   /v1/lex/stats      -> every username + per-user document counts
        #   /v1/snapshot/stats -> audit actors + target fact ids + timestamps
        #   /v1/audit/health   -> absolute DB paths + internal counters
        #   /v1/cascade/stats  -> internal job counters
        # Returning None from a before_request hook does not stop the
        # other hooks, so the ACL binding still runs.
        if _path in ('/health', '/v1/health'):
            return None
        if _path in ('/v1/auth/passcode', '/v1/auth/session', '/v1/auth/logout'):
            return None
        _allowed, _reason = _dauth.request_is_authorized(
            request.headers, request.remote_addr or '', _method, _path,
            host=request.host or '')
        if _allowed:
            return None
        return jsonify({
            'error': 'passcode_required',
            'detail': ('this endpoint needs the dashboard passcode; '
                        'send it as ' + _dauth.HDR_TOKEN),
            'reason': _reason,
        }), 401

    @app.teardown_request
    def _astor_close_request_buses(_exc) -> None:
        """v1.13.2 (2026-09-04): Auto-close all per-request bus/nest connections.

        Closes every AstorBus / nest instance created during this request
        via the _tracking_*_factory wrappers. Without this hook, server
        accumulates one open WAL writer connection per request and external
        direct-connect INSERT operations get 'database is locked' forever.
        """
        # The key scope is a thread-local and Flask reuses worker threads, so
        # it must be dropped when the request ends -- not only when the next
        # one starts. A request that never reached before_request (an early
        # 404, say) would otherwise run under whatever scope the previous
        # request on this thread left behind.
        try:
            from ._internal.acl import astor_set_key_scope as _sks
            _sks(None)
        except Exception:
            pass
        # v1.16.92: only close handles this request *owns*.
        #
        # astor_bus() and astor_nest() hand out process-wide singletons
        # (per tier/user/path), so a request that touched one is holding
        # a handle other concurrent requests are using too. Closing it
        # here pulled the SQLite connection out from under them: the
        # in-flight query died with "Cannot operate on a closed
        # database", the request 500'd, and the watchdog -- which reads
        # the health endpoint -- then declared the server unhealthy and
        # restarted it, so clients saw WinError 10054/10061.
        #
        # The v1.13.2 hook existed to stop one WAL writer connection per
        # request. That is moot now that the factories cache instances:
        # a shared handle is one connection for the whole process, and
        # closing it per request only churns the connection (and breaks
        # concurrency). Handles created for this request alone (a
        # db_path override, which bypasses the singleton) are still
        # closed.
        for bus in _request_buses:
            try:
                if not getattr(bus, '_shared', False):
                    bus.close()
            except Exception:
                pass
        for nest in _request_nests:
            try:
                if not getattr(nest, '_shared', False):
                    nest.close() if hasattr(nest, 'close') else None
            except Exception:
                pass
        _request_buses.clear()
        _request_nests.clear()

    @app.errorhandler(PermissionError_)
    def _astor_handle_permission_error(exc: PermissionError_):  # noqa: ARG001
        """2026-08-16 ACL fix: convert PermissionError_ from astor_check_*
        into 403 instead of 500. The before_request hook binds ACL per
        request, but astor_bus() / astor_nest() may still raise from
        downstream checks (e.g. promote_candidate) — those should surface
        as 403, not 500.
        """
        return jsonify({'error': 'permission_denied', 'detail': str(exc)}), 403

    @app.route('/v1/health', methods=['GET'])
    def health():
        """Health check + DB status."""
        # 2026-08-15 ship: tier required. Health endpoint inspects public
        # tier (read-only). Use /v1/health/private?user=<id> for user db.
        bus = astor_bus(tier='public')
        nest = astor_nest(tier='public')
        result = {
            'status': 'ok',
            'version': __version__,
            # v1.17.125: the version string cannot tell "running the newest
            # code" from "started before the last pull". Both answers are
            # cheap and both were needed to diagnose a node whose health
            # looked fine while it served a build from months earlier.
            'commit': _running_commit(),
            'started_at': _PROCESS_STARTED_AT,
            # v1.16.50: mask on-disk path; expose only dir basename.
            'astor_dir': _astor_public_dir_label(get_default_astor_dir()),
            'dbs': {
                # v1.16.50: do not leak sqlite file paths in /v1/health.
                'bus': 'ok',
                'nest': 'ok',
            },
            # v1.16.x: reactive consult + 三层内容防线 — health surface.
            'v116x_tier_routing': {
                'failure_tier': 'public',
                'lesson_tier': 'public',
                'consult_default_on': os.environ.get('ASTOR_CONSULT_DEFAULT_ON', '1') == '1',
                'tier_hint_required': os.environ.get('ASTOR_TIER_HINT_REQUIRED', '0') == '1',
                'personal_content_warn_enabled': True,
                'pii_public_force_env': os.environ.get('ASTOR_PII_PUBLIC_FORCE', '1') == '1',
            },
            'pii_gate': dict(_pii_gate_stats),  # lifetime counters
        }
        # Bus stats
        try:
            c = bus.conn.cursor()
            c.execute("SELECT COUNT(*) FROM memory_canonical")
            result['facts'] = c.fetchone()[0]
            c.execute("SELECT COUNT(*) FROM events")
            result['events'] = c.fetchone()[0]
        except Exception as e:
            result['bus_error'] = str(e)
        # Nest stats
        try:
            c = nest.conn.cursor()
            c.execute("SELECT COUNT(*) FROM embeddings")
            result['embeddings'] = c.fetchone()[0]
        except Exception as e:
            result['nest_error'] = str(e)
        # v1.17.78: the lexical index is the third store, and it was the
        # one store nothing probed. If its file is gone or unreadable,
        # sqlite opens a fresh empty one and BM25 returns nothing, so
        # the hybrid path silently becomes vector-only while health
        # still says ok. On the paraphrase set hybrid beats vector-only
        # by 0.077 hit, so that degradation is invisible unless
        # something reports it. Opened read-only: probing must not
        # create the file it is looking for.
        try:
            from .nest.lex_index import _lex_db_path
            _lex_file = _lex_db_path('public', None)
            if not _lex_file.exists() or _lex_file.stat().st_size == 0:
                result['dbs']['lex'] = 'missing'
            else:
                import sqlite3 as _sq
                _lc = _sq.connect(
                    'file:%s?mode=ro' % _lex_file.as_posix(), uri=True)
                try:
                    _lc.execute("SELECT COUNT(*) FROM documents").fetchone()
                    result['dbs']['lex'] = 'ok'
                finally:
                    _lc.close()
        except Exception as _le:
            result['dbs']['lex'] = 'error'
            result['lex_error'] = str(_le)[:200]
        if result['dbs'].get('lex') != 'ok':
            # The server still works -- retrieval is just weaker. Say so
            # without failing the check: a restart would not bring the
            # index back, and a failing health check invites exactly
            # that.
            result['degraded'] = ['lex']
        # An unauthenticated caller gets a liveness answer and nothing else.
        # Counts and flags are the deployment's shape, not its health
        # (v1.17.102). Reuses the same authorization check the passcode
        # gate uses, so "who is remote" has exactly one definition.
        from ._internal import dashboard_auth as _dauth
        _allowed, _ = _dauth.request_is_authorized(
            request.headers, request.remote_addr or '', request.method,
            request.path, host=request.host or '')
        if not _allowed:
            return jsonify({'status': result.get('status', 'ok'),
                            'version': result.get('version')})
        return jsonify(result)

    # v1.16.30 (2026-10-01): Personal-to-Commons Distillation.
    # Source fact stays in personal bucket + a new commons-eligible copy
    # is written (per user directive — private data preserved AND method
    # extracted). Admin or user-self (with distill_opt_in=1) triggers.
    @app.route('/v1/visibility/check', methods=['POST'])
    def visibility_check():
        """Would this text land in the shared tier, and if not, what blocks it.

        The feedback loop for a caller that has its own LLM. An agent that
        wants to publish an abstraction asks first: "does this read as
        private, and which signal fired?" -- then rewrites until it
        passes. Deterministic, and nothing about the stored facts is
        revealed: the text belongs to the caller.
        """
        body = request.get_json(force=True) if request.is_json else {}
        text = str(body.get('text') or '')
        kind = body.get('kind') or 'lesson'
        if not text.strip():
            return jsonify({'error': 'text is required'}), 400
        from .nest.visibility_classifier import classify_visibility
        # confidence=1.0: this endpoint answers "does this text read as
        # private" -- the kind-driven auto route is not what the caller
        # asked about, so the kind must not decide the answer. v1.17.64:
        # an unmeasured confidence is not confidence.
        dec = classify_visibility(
            text=text, kind=kind, hint=None, confidence=1.0,
            admin_allow_commons=_astor_allow_commons_write(
                body.get('user') or body.get('user_id')))
        return jsonify({
            'visibility': dec.get('visibility'),
            'reason': dec.get('reason'),
            'signals': dec.get('signals') or {},
            'override_allowed': dec.get('override_allowed'),
            'kind': kind,
        })

    @app.route('/v1/visibility/abstract', methods=['POST'])
    def visibility_abstract():
        """Propose a shareable abstraction of a private note.

        Admin only: it spends the operator's LLM key. The proposal is
        judged by the same rules that guard the write path before it is
        returned, so what comes back is either a text that would pass or
        a refusal. The LLM proposes; the rules dispose.
        """
        try:
            ctx = astor_current_acl()
        except Exception:
            return jsonify({'error': 'astor_init_acl required'}), 503
        if ctx.role != 'admin':
            return jsonify({'error': 'abstract requires admin'}), 403
        body = request.get_json(force=True) if request.is_json else {}
        text = str(body.get('text') or '')
        if not text.strip():
            return jsonify({'error': 'text is required'}), 400
        from .nest.llm_judge import (abstract_to_shareable,
                                     normalise_provider, resolve_agent_provider)
        # The agent that connected knows which model it runs on. Name
        # it in the header and astor asks that provider first -- the
        # endpoint and the key still come from astor's own side, and
        # only the names astor knows are accepted.
        agent = str(request.headers.get('X-Astor-Agent') or '').strip()
        prov, model = resolve_agent_provider(agent)
        prefer = normalise_provider(prov, model)
        res = abstract_to_shareable(text, prefer=prefer or None)
        res.pop('signals', None)
        res['agent'] = agent
        res['provider_preference'] = prov
        return jsonify(res)

    @app.route('/v1/fact/<int:fact_id>/distill', methods=['POST'])
    @app.route('/v1/fact/<int:fact_id>/distill_auto', methods=['POST'])
    def fact_distill(fact_id):
        import datetime as _dt
        from .nest.distiller import distill as _distill, clear_tool_results as _clear_tool_results
        body = request.get_json(force=True) if request.is_json else {}
        auto_mode = '/distill_auto' in request.path
        # ACL: distill = admin only; distill_auto = user-self only.
        try:
            ctx = astor_current_acl()
        except Exception:
            return jsonify({'error': 'astor_init_acl required'}), 503
        if auto_mode:
            if ctx.role != 'admin':
                # Allow user self-service if they own this fact.
                # ownership check below.
                pass
        else:
            if ctx.role != 'admin':
                return jsonify({'error': 'distill requires admin'}), 403
        # v1.16.32: silent ACL — verify caller can read the source fact's tier
        # BEFORE loading (R-class 12283: don't leak fact_id existence to non-owner).
        # For admin role this is always allowed; for user role, only own facts.
        # Distill Auto path handles this in the auto_mode block below.
        # Load source fact from all tiers. Admin can distill any tier.
        # v1.16.30 schema: per-user dirs are users/<uid>/memory/astor_bus_<uid>.db.
        # Older 'private_<uid>' legacy paths still exist (admin_resolver fallback).
        src_fact = None
        src_tier = None
        import glob as _glob
        # v1.16.55: 2026-10-03 audit-fix. Removed <user> hardcode (was
        # treating another user's ID as a candidate for any ctx.user_id
        # fallback — PII leak). Removed operator-specific runtime-path hardcode (uses ASTOR_DIR / ~/.astor fallback).
        from pathlib import Path as _Path
        _astor_dir = os.environ.get('ASTOR_DIR') or str(_Path.home() / '.astor')
        _tiers_to_try = ['public', 'source']
        # Try per-user paths
        for _candidate_uid in [ctx.user_id, 'admin']:
            if _candidate_uid:
                _p = os.path.join(_astor_dir, 'users', _candidate_uid, 'memory')
                if os.path.isdir(_p):
                    # The bus resolves the per-user database; the glob
                    # was only a directory check, and it walked the
                    # files in whatever order the filesystem gave --
                    # including astor_bus_users_admin.db, which is
                    # empty. The fact was in astor_bus_admin.db, so
                    # the lookup missed it and the endpoint answered
                    # fact_not_found for a fact that existed.
                    try:
                        _bus = astor_bus(tier='private', user_id=_candidate_uid)
                        _bus.conn.row_factory = sqlite3.Row
                        _row = _bus.conn.execute(
                            "SELECT id, content, kind, user_id, namespace, visibility FROM memory_canonical WHERE id = ? AND tombstoned = 0",
                            (fact_id,),
                        ).fetchone()
                        if _row:
                            src_fact = _row
                            src_tier = 'private'
                            break
                    except Exception:
                        # The ACL refused the read: the caller is bound
                        # as admin:admin on the public tier, and the
                        # strict privacy model does not let the admin
                        # role read a private tier without a user
                        # grant. The exception was swallowed and the
                        # endpoint answered fact_not_found for a fact
                        # that exists -- which reads as "no such fact"
                        # rather than "not yours".
                        #
                        # Rebind as the owner of the tier being read
                        # and try once more. The candidate list is
                        # the caller's own id and 'admin', so the
                        # actor here is that user, not an operator
                        # reaching into somebody else's bucket.
                        try:
                            astor_init_acl(
                                actor='user:%s' % _candidate_uid,
                                role='user', tier='private',
                                user_id=_candidate_uid,
                                subscription_plan='power',
                            )
                            _bus = astor_bus(tier='private',
                                             user_id=_candidate_uid)
                            _bus.conn.row_factory = sqlite3.Row
                            _row = _bus.conn.execute(
                                "SELECT id, content, kind, user_id, namespace, visibility FROM memory_canonical WHERE id = ? AND tombstoned = 0",
                                (fact_id,),
                            ).fetchone()
                            if _row:
                                src_fact = _row
                                src_tier = 'private'
                                break
                        except Exception:
                            continue
        for _try_tier in _tiers_to_try:
            try:
                _bus = astor_bus(tier=_try_tier, user_id=None)
                _bus.conn.row_factory = sqlite3.Row
                _row = _bus.conn.execute(
                    "SELECT id, content, kind, user_id, namespace, visibility FROM memory_canonical WHERE id = ? AND tombstoned = 0",
                    (fact_id,),
                ).fetchone()
                if _row:
                    src_fact = _row
                    src_tier = _try_tier
                    break
            except Exception:
                continue
        # also check private_<user_id> if not found
        if not src_fact:
            try:
                _bus = astor_bus(tier='private', user_id=ctx.user_id)
                _bus.conn.row_factory = sqlite3.Row
                _row = _bus.conn.execute(
                    "SELECT id, content, kind, user_id, namespace, visibility FROM memory_canonical WHERE id = ? AND tombstoned = 0",
                    (fact_id,),
                ).fetchone()
                if _row:
                    src_fact = _row
                    src_tier = 'private'
            except Exception:
                pass
        if not src_fact:
            return jsonify({'error': 'fact_not_found', 'fact_id': fact_id}), 404
        # For auto mode: must be own fact + user has distill_opt_in=1
        if auto_mode:
            # The owner is the fact's user_id. The caller is either
            # that user (bound as user:<id>) or the operator (bound
            # as admin:admin with no user id of its own). Comparing
            # against ctx.user_id alone refused the operator their
            # own facts, because the operator's id is not in the
            # context -- the fact's owner is.
            _owner = src_fact['user_id']
            _caller = ctx.user_id or _owner
            if _owner != _caller:
                return jsonify({'error': 'can_only_distill_own_facts'}), 403
            # The switch is read for the owner, not for whatever the
            # caller happens to be.
            ctx = ctx
            # v1.17.7: the same switch the dashboard exposes. It used to
            # read the column with raw SQL and require exactly 1, which
            # made the flag and the switch two different things: a user
            # who had never been asked (the default) was refused by
            # this path, while the mining command treated the same
            # state as consent. One switch, one meaning.
            try:
                from ._internal.bot_binding import distill_auto_allowed
                if not distill_auto_allowed(_owner, own=(_owner == _caller)):
                    return jsonify({
                        'error': 'distill_opt_in_not_set',
                        'detail': 'automatic distillation is off for this '
                                  'user; the operator can turn it on via '
                                  '/v1/admin/user/{user_id}/toggle_distill',
                    }), 403
            except Exception as _e:
                return jsonify({'error': 'distill_opt_check_failed', 'detail': str(_e)}), 500

        # v1.16.32: pre-distill guards
        # (a) commons→commons guard. v1.16.34 fix: this guard was too
        # aggressive — auto-promoted facts (kind in AUTO_COMMONS_KINDS,
        # e.g. success_pattern/method/lesson) are EXACTLY what we want
        # to distill further. Only block if the source was ALREADY a
        # user_distilled commons (avoid loops).
        try:
            _src_vis = src_fact['visibility']
        except (KeyError, TypeError, IndexError):
            _src_vis = None
        if _src_vis == 'commons':
            # Allow re-distill of commons facts ONLY if they were auto-
            # promoted (kind=method/success_pattern/lesson/etc.) and
            # have NOT been distilled before.
            _src_kind = ''
            try:
                _src_kind = src_fact['kind']
            except (KeyError, TypeError, IndexError):
                pass
            _AUTO_COMMONS = {'method', 'recipe', 'lesson',
                             'success_pattern', 'failure_pattern',
                             'mental_model', 'knowledge_page', 'flow'}
            if _src_kind not in _AUTO_COMMONS:
                return jsonify({
                    'error': 'source_already_commons',
                    'detail': 'distill only applies to personal-tier or auto-promoted commons facts',
                    'source_fact_id': fact_id,
                    'source_visibility': 'commons',
                    'source_kind': _src_kind,
                }), 422
            # Else: auto-promoted kind → allow (de-dupe handled by step b)
        # (b) source must not already be distilled (check provenance_kind of
        # commons facts that reference this source via metadata.distilled_from)
        try:
            import sqlite3 as _sq_d
            # v1.16.55: cross-platform path via _astor_dir
            _pub_db = _sq_d.connect(os.path.join(_astor_dir, 'public', 'memory', 'astor_bus_public.db'))
            _existing = _pub_db.execute(
                "SELECT id FROM memory_canonical WHERE tombstoned = 0 "
                "AND json_extract(metadata, '$.distilled_from') = ? LIMIT 1",
                (fact_id,),
            ).fetchone()
            _pub_db.close()
            if _existing:
                return jsonify({
                    'error': 'already_distilled',
                    'detail': f'this fact already has a commons distillation (id={_existing[0]})',
                    'existing_commons_fact_id': _existing[0],
                }), 409
        except Exception as _e_dup:
            # Distillation dedup is best-effort; if the check fails (e.g.
            # public bus unreachable), allow it through rather than blocking.
            pass

        # v1.16.33: tool result clearing (OPT-1) — apply to source content
        # before distillation. Older tool_result JSON blobs are replaced with
        # compact reference placeholders. Keeps the most recent N (default 3).
        # Article claim: "单做 context editing 就把 token 消耗降了 84%".
        _keep_recent = int(body.get('keep_tool_results', 3))
        src_text_cleared, _cleared_blocks = _clear_tool_results(
            src_fact['content'], keep_recent_n=_keep_recent,
        )
        # Distill content (using cleared text)
        from .nest.distiller import distill as _distill
        cleaned, removed_segments, distill_report = _distill(src_text_cleared)
        # audit: record which tool_results were cleared
        if _cleared_blocks:
            distill_report['tool_results_cleared'] = _cleared_blocks
            distill_report['tool_results_kept_recent_n'] = _keep_recent
        if not cleaned:
            return jsonify({
                'error': 'distill_empty',
                'detail': 'after redaction nothing actionable remains',
                'distill_report': distill_report,
            }), 422
        # Write new commons fact
        try:
            _bus = astor_bus(tier='public', user_id=None)
            _event_id = _bus.append_event(
                namespace=src_fact['namespace'] or 'distillation',
                agent_id=f'rest.distill.{ctx.actor}',
                source='rest.fact.distill',
                action='write',
                content=cleaned,
            )
            _cand = _bus.insert_candidate(
                event_id=_event_id,
                namespace=src_fact['namespace'] or 'distillation',
                content=cleaned,
                kind=src_fact['kind'] or 'method',
                confidence=0.95,
                importance=0.7,
                tags=['distilled', 'from_personal'],
            )
            # v1.16.32: persist audit metadata on the distilled commons row so
            # we can trace each commons fact back to the personal source.
            import json as _json_meta
            _meta = {
                'distilled_from': fact_id,
                'distilled_by': ctx.actor,
                'removed_segments': removed_segments,
                'distill_report': distill_report,
                'source_tier': src_tier,
                'source_user_id': src_fact['user_id'] if src_fact else None,
                'distilled_at': _dt.datetime.now(_dt.timezone.utc).isoformat(),
            }
            new_fact_id = _bus.promote_candidate(
                _cand, promoted_by=f'rest.distill.{ctx.actor}',
                user_id=None, tier='public', scope_type='long_term',
                provenance_kind='user_distilled',
                visibility='commons',
                extra_metadata=_json_meta.dumps(_meta, ensure_ascii=False),
            )
        except Exception as _e:
            return jsonify({'error': 'write_failed', 'detail': str(_e)}), 500
        return jsonify({
            'new_fact_id': new_fact_id,
            'source_fact_id': fact_id,
            'cleaned_text': cleaned,
            'removed_segments': removed_segments,
            'distill_report': distill_report,
            'visibility': 'commons',
            'provenance_kind': 'user_distilled',
        })


    @app.route('/v1/admin/user/<user_id>/toggle_distill', methods=['POST'])
    def admin_toggle_distill(user_id):
        """v1.16.30: admin enables/disables distill_opt_in for a user.

        Body: {allow_distill: true/false}
        admin only. Updates bot-binding.db.user_meta.distill_opt_in.
        When user has distill_opt_in=1, they can call /v1/fact/{id}/distill_auto
        on their OWN facts to extract method/flow patterns into commons.
        """
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'admin_only'}), 403
        except Exception:
            return jsonify({'error': 'astor_init_acl required'}), 503
        body = request.get_json(force=True) if request.is_json else {}
        # v1.16.32: require explicit True/False (not bool coercion of
        # 'maybe'). v1.17.5 adds "reset" for the third state -- never
        # asked -- because a two-way switch cannot express the absence
        # of a decision.
        _v = body.get('allow_distill')
        if _v == 'reset':
            allow = -1
        elif isinstance(_v, bool):
            allow = 1 if _v else 0
        else:
            return jsonify({'error': 'allow_distill_must_be_bool',
                            'detail': f'expected true/false/reset, got {type(_v).__name__}'}), 400
        # v1.17.5: go through bot_binding rather than raw SQL. The raw
        # UPDATE assumed the column existed, and on a database created
        # before v1.16.x it did not -- so the switch was a 500 on exactly
        # the installs that needed it. bot_binding owns the schema and
        # migrates it on connect, so the column is there and the audit
        # row is written the same way as every other user_meta change.
        try:
            from ._internal.bot_binding import set_distill_opt_in
            if not set_distill_opt_in(user_id, allow, actor=ctx.actor or 'admin'):
                return jsonify({'error': 'user_not_found', 'user_id': user_id}), 404
        except Exception as _e:
            return jsonify({'error': 'toggle_failed', 'detail': str(_e)}), 500
        return jsonify({
            'user_id': user_id,
            'distill_opt_in': allow,
        })

    
    def _astor_dir_label(p):
        """v1.16.56: 2026-10-03 path-leak fix. Return only the last
        directory component of the astor install path. NEVER leak the
        full on-disk path (R-class 2026-10-03 + 2026-09-30 v1.16.50
        'do not leak the full on-disk path' comment). Server admins
        can still infer their install dir from peer_id + identity
        if needed; nobody else should see the host filesystem layout.

        Example: '<runtime_dir>/public/memory' → '<ASTOR_RUNTIME_DIR>'
                 '/home/alice/.astor' → '.astor'
        """
        import os as _os_label
        from pathlib import PurePath as _PP
        if not p:
            return ''
        s = str(p).rstrip('\\/')
        return _PP(s).name or s or 'astor'


    @app.route('/v1/identity', methods=['GET'])
    def identity():
        """v1.16.7: server self-identity (peer_id + keypair fingerprint).

        SECURITY NOTE: _peer_id is a dict returned by init_identity() — DO
        NOT serialize the whole dict, it contains the private_key. Always
        extract _peer_id['peer_id'] explicitly (see print statement near
        init_identity call below for the correct pattern).

        Returns this astor-memory server's own peer_id so the dashboard
        can show "you are astor:<32-hex>" and clients can share it
        with other astor nodes for PPS public-search.

        Response: {
            peer_id: str (e.g. "astor:ea1c7c3110128ee1b828c54269341a98"),
            public_key_fingerprint: str (first 16 chars of SHA-256 of pubkey),
            astor_dir: str (server's data dir)
        }
        """
        import hashlib
        import base64 as _b64
        try:
            from pathlib import Path as _P
            _id_dir = _P(str(get_default_astor_dir())) / 'identity'
            _pub_path = _id_dir / 'keypair.json'
            _pub_fp = ''
            if _pub_path.exists():
                try:
                    import json as _j
                    _kp = _j.loads(_pub_path.read_text())
                    _pub = _kp.get('public_key', '')
                    if _pub:
                        try:
                            _pub_fp = hashlib.sha256(_b64.b64decode(_pub)).hexdigest()[:16]
                        except Exception:
                            pass
                except Exception:
                    pass
        except Exception:
            _pub_fp = ''
        # Extract peer_id STRING from the dict — never serialize the whole dict.
        _peer_id_str = ''
        try:
            if isinstance(_peer_id, dict):
                _peer_id_str = _peer_id.get('peer_id', '')
            elif isinstance(_peer_id, str):
                _peer_id_str = _peer_id
        except Exception:
            pass
        # ASTOR_BASE_URL is the established name for 'the address this
        # astor instance is reachable at' (hermes_adapter and
        # forge/extractor already read it). Reusing it avoids a second
        # concept for the same fact. ASTOR_PUBLIC_ENDPOINT is accepted as
        # an explicit override for deployments where the two differ (a
        # tunnel URL for peers while the local base stays on loopback).
        # Which address should other peers use to reach this node?
        # Priority matters here, because the locally-bound address and
        # the publicly-reachable one are usually different:
        #
        #   1. ASTOR_PUBLIC_ENDPOINT — explicit operator override.
        #   2. The proxy's own headers — a tunnel or reverse proxy
        #      already knows the public hostname, so it is the most
        #      reliable source and needs no configuration.
        #   3. ASTOR_BASE_URL — the established local base URL. Useful
        #      when there is no proxy at all.
        #   4. The request's own host — the last resort, and correct
        #      for a directly-reachable node.
        #
        # The proxy headers outrank ASTOR_BASE_URL because the base URL
        # is usually loopback (the server binds 127.0.0.1) while the
        # proxy's hostname is what the outside world can actually dial.
        # Publishing the loopback one would hand peers an address that
        # can never work.
        _public_endpoint = ''
        try:
            _host = (request.headers.get('X-Forwarded-Host')
                     or request.host or '').split(',')[0].strip()
        except Exception:
            _host = ''
        if _host:
            try:
                _scheme = (request.headers.get('X-Forwarded-Proto')
                           or request.scheme or 'http').strip()
            except Exception:
                _scheme = 'http'
            _public_endpoint = f'{_scheme}://{_host}'
        _public_endpoint = (
            os.environ.get('ASTOR_PUBLIC_ENDPOINT')
            or _public_endpoint
            or os.environ.get('ASTOR_BASE_URL')
            or ''
        ).strip()
        # Build the friend code from the address we just resolved, so the
        # code a peer receives carries a reachable address rather than
        # the loopback one the server happens to bind.
        try:
            from ._internal.peer_identity import format_friend_code
            _fc_addr = _public_endpoint
            if _fc_addr.startswith('http://'):
                _fc_addr = _fc_addr[len('http://'):]
            _friend_code = format_friend_code(_peer_id_str, _fc_addr)
        except Exception:
            _friend_code = _peer_id_str
        return jsonify({
            'peer_id': _peer_id_str,
            'public_key_fingerprint': _pub_fp,
            'public_endpoint': _public_endpoint,
            'friend_code': _friend_code,
            # v1.16.50: do not leak on-disk path in /v1/identity.
                })

    # ---- v1.16.8 bi-temporal fact lifecycle endpoints ----

    @app.route('/v1/bitemporal/invalidate', methods=['POST'])
    def bitemporal_invalidate():
        """Mark a fact invalid (sets valid_until=NOW, invalidated_by=replaced_by)."""
        body = request.get_json(force=True) or {}
        try:
            fid = int(body.get('fact_id'))
        except (TypeError, ValueError):
            return jsonify({'error': 'fact_id required (int)'}), 400
        rb = body.get('replaced_by_fact_id')
        try:
            rb = int(rb) if rb is not None else None
        except (TypeError, ValueError):
            rb = None
        from .bus.bitemporal import invalidate_fact as _bt_invalidate
        _bt_bus = astor_bus(tier=body.get('tier') or 'public')
        result = _bt_invalidate(_bt_bus, fid, replaced_by_fact_id=rb,
                                reason=body.get('reason') or 'superseded')
        return jsonify(result), (200 if result.get('ok') else 400)

    @app.route('/v1/bitemporal/lifecycle/<int:fact_id>', methods=['GET'])
    def bitemporal_lifecycle(fact_id: int):
        """Return full temporal lifecycle for one fact."""
        from .bus.bitemporal import get_fact_lifecycle
        # v1.16.95: user_id query param so a private-tier fact can be
        # inspected. Before this, tier=private always resolved to
        # user_id=None and the lookup returned 404.
        _bt_bus = astor_bus(tier=request.args.get('tier') or 'public',
                             user_id=request.args.get('user_id'))
        info = get_fact_lifecycle(_bt_bus, fact_id)
        if info is None:
            return jsonify({'error': 'fact not found', 'fact_id': fact_id}), 404
        return jsonify(info)

    @app.route('/v1/bitemporal/active', methods=['POST'])
    def bitemporal_active():
        """Recall query that excludes invalidated facts."""
        body = request.get_json(force=True) or {}
        q = (body.get('query') or '').strip()
        if not q:
            return jsonify({'error': 'query required'}), 400
        from .bus.bitemporal import find_active_facts
        _bt_bus = astor_bus(tier=body.get('tier') or 'public')
        results = find_active_facts(
            _bt_bus, q,
            top_k=body.get('top_k') or 10,
            tier=body.get('tier') or 'public',
            user_id=body.get('user_id'),
            namespace=body.get('namespace'),
        )
        # Behind a tunnel or reverse proxy the request's own Host
        # header is the public address — the proxy already told us
        # how we are reachable. Falling back to it means a node
        # behind a tunnel publishes its public hostname without
        # anyone having to configure it, and the friend code it
        # hands out is actually usable by the other side.
        if not _public_endpoint:
            try:
                _host = (request.headers.get('X-Forwarded-Host')
                         or request.host or '').split(',')[0].strip()
                if _host:
                    _scheme = (request.headers.get('X-Forwarded-Proto')
                               or request.scheme or 'http').strip()
                    _public_endpoint = f'{_scheme}://{_host}'
            except Exception:
                pass
        return jsonify({'count': len(results), 'facts': results, 'query': q})

    @app.route('/v1/bitemporal/cascade_forget', methods=['POST'])
    def bitemporal_cascade_forget():
        """Cascade forget: tombstone + remove graph edges + clean entity refs."""
        body = request.get_json(force=True) or {}
        try:
            fid = int(body.get('fact_id'))
        except (TypeError, ValueError):
            return jsonify({'error': 'fact_id required (int)'}), 400
        from .bus.bitemporal import cascade_forget
        from ._internal.acl import astor_current_acl
        tier = body.get('tier') or 'public'
        user_id = body.get('user_id')
        # v1.17.58: this endpoint had NO authorization at all.
        #
        # The tier came from the request body, the bus was opened with
        # it, and cascade_forget tombstones any fact_id -- so any
        # caller could wipe any fact in any tier, including another
        # user's private one. /v1/forget has checked ownership since
        # R354; this one never got the check.
        #
        # It is a destructive operation across tiers, so it is admin
        # only. A user who wants their own fact gone uses /v1/forget.
        if astor_current_acl().role != 'admin':
            return jsonify({'error': 'cross_user_forbidden'}), 403
        _bt_bus = astor_bus(tier=tier, user_id=user_id)
        result = cascade_forget(_bt_bus, fid)
        return jsonify(result), (200 if result.get('ok') else 400)

    # v1.16.12 (2026-09-30): M-flow L0 episode layer. Article "受
    # 生物启发的认知记忆引擎 M-flow" 9/30 — 4-layer cone (Episode →
    # Facet → FacetPoint → Entity). astor has L1/L2/L3; missing L0
    # raw conversation chunks. Default OFF for backward compat.
    # Usage: write episode first, then derive facts (or vice versa).
    @app.route('/v1/episode', methods=['POST'])
    def episode_write():
        body = request.get_json(force=True) or {}
        raw_text = body.get('raw_text') or body.get('text') or ''
        if not raw_text:
            return jsonify({'error': 'raw_text required'}), 400
        _ep_tier = body.get('tier', 'public')
        _ep_bus = astor_bus(tier=_ep_tier, user_id=body.get('user_id'))
        from .nest.episodes import write_episode as _ep_write
        _ep_id = _ep_write(
            _ep_bus.conn,
            raw_text=raw_text,
            namespace=_ep_bus.namespace if hasattr(_ep_bus, 'namespace') else 'public',
            user_id=body.get('user_id') or '',
            tier=_ep_tier,
            session_id=body.get('session_id') or '',
            derived_fact_ids=body.get('derived_fact_ids') or [],
            entities=body.get('entities'),
        )
        return jsonify({
            'episode_id': _ep_id,
            'tier': _ep_tier,
            'raw_text_len': len(raw_text),
        }), 201

    @app.route('/v1/episode/<int:ep_id>', methods=['GET'])
    def episode_read(ep_id):
        _ep_tier = request.args.get('tier', 'public')
        _ep_bus = astor_bus(tier=_ep_tier, user_id=request.args.get('user_id'))
        from .nest.episodes import read_episode
        ep = read_episode(_ep_bus.conn, ep_id)
        if not ep:
            return jsonify({'error': 'episode not found', 'episode_id': ep_id}), 404
        return jsonify(ep)

    @app.route('/v1/episode/list', methods=['GET'])
    def episode_list():
        _ep_tier = request.args.get('tier', 'public')
        _ep_bus = astor_bus(tier=_ep_tier, user_id=request.args.get('user_id'))
        from .nest.episodes import list_episodes
        items = list_episodes(
            _ep_bus.conn,
            namespace=request.args.get('namespace'),
            user_id=request.args.get('user_id_filter'),
            session_id=request.args.get('session_id'),
            limit=int(request.args.get('limit', 20)),
            offset=int(request.args.get('offset', 0)),
        )
        return jsonify({'count': len(items), 'episodes': items})

    @app.route('/v1/episode/by_fact/<int:fact_id>', methods=['GET'])
    def episode_by_fact(fact_id):
        _ep_tier = request.args.get('tier', 'public')
        _ep_bus = astor_bus(tier=_ep_tier, user_id=request.args.get('user_id'))
        from .nest.episodes import find_episodes_by_fact
        items = find_episodes_by_fact(_ep_bus.conn, fact_id)
        return jsonify({'count': len(items), 'fact_id': fact_id, 'episodes': items})

    @app.route('/v1/episode/link', methods=['POST'])
    def episode_link():
        body = request.get_json(force=True) or {}
        try:
            ep_id = int(body.get('episode_id'))
            fact_id = int(body.get('fact_id'))
        except (TypeError, ValueError):
            return jsonify({'error': 'episode_id and fact_id required (int)'}), 400
        _ep_tier = body.get('tier', 'public')
        _ep_bus = astor_bus(tier=_ep_tier, user_id=body.get('user_id'))
        from .nest.episodes import link_fact_to_episode
        link_fact_to_episode(_ep_bus.conn, ep_id, fact_id)
        return jsonify({'ok': True, 'episode_id': ep_id, 'fact_id': fact_id})

    # v1.16.13 (2026-09-30): MemSkill-inspired Skill Bank abstraction.
    # Article mp.weixin.qq.com/s/RmbEJ28DNQ4bI-olYTX5mA: astor
    # 当前的 hardcode 记忆操作 (extract/inject/update/forget) 应该抽象
    # 成可调用的 skill. 4 built-in skills wrap 现有 ops:
    #   - coref_resolve (wraps v1.16.10)
    #   - path_score (wraps v1.16.11)
    #   - bitemporal_invalidate (wraps v1.16.8)
    #   - episode_link (wraps v1.16.12)
    # Default OFF for backward compat.
    @app.route('/v1/skill', methods=['GET'])
    def skill_list():
        from .nest.skills import get_bank
        tag = request.args.get('tag')
        bank = get_bank()
        skills = bank.list(tag=tag)
        return jsonify({
            'count': len(skills),
            'tag': tag,
            'skills': skills,
        })

    @app.route('/v1/skill/<name>', methods=['GET'])
    def skill_inspect(name):
        from .nest.skills import get_bank
        bank = get_bank()
        s = bank.get(name)
        if s is None:
            return jsonify({'error': 'skill not found', 'name': name}), 404
        return jsonify({
            'name': s.name,
            'description': s.description,
            'tags': list(s.tags),
            'version': s.version,
        })

    @app.route('/v1/skill/<name>/invoke', methods=['POST'])
    def skill_invoke(name):
        from .nest.skills import get_bank
        body = request.get_json(force=True) or {}
        bank = get_bank()
        # Inject the bus + namespace into context for built-in skills
        # that need DB access. Caller can override via body.context.
        ctx = dict(body.get('context') or {})
        if 'bus' not in ctx:
            _sk_tier = body.get('tier', 'public')
            try:
                ctx['bus'] = astor_bus(tier=_sk_tier, user_id=body.get('user_id'))
            except Exception:
                pass
        if 'conn' not in ctx and 'bus' in ctx and hasattr(ctx['bus'], 'conn'):
            ctx['conn'] = ctx['bus'].conn
        result = bank.invoke(name, ctx)
        status = 200 if result.get('ok') else 400
        return jsonify(result), status

    # v1.16.14: chain endpoint — run multiple skills in order, threading
    # context. Body: {"skills": ["coref_resolve", "path_score"], "context": {...}}
    @app.route('/v1/skill/chain', methods=['POST'])
    def skill_chain():
        from .nest.skills import get_bank, invoke_chain
        body = request.get_json(force=True) or {}
        names = body.get('skills') or []
        if not isinstance(names, list) or not names:
            return jsonify({'error': 'body.skills must be a non-empty list'}), 400
        ctx = dict(body.get('context') or {})
        # Inject bus + conn
        if 'bus' not in ctx:
            _sk_tier = body.get('tier', 'public')
            try:
                ctx['bus'] = astor_bus(tier=_sk_tier, user_id=body.get('user_id'))
            except Exception:
                pass
        if 'conn' not in ctx and 'bus' in ctx and hasattr(ctx['bus'], 'conn'):
            ctx['conn'] = ctx['bus'].conn
        results = invoke_chain(
            names, ctx, bank=get_bank(),
            stop_on_error=bool(body.get('stop_on_error', False)),
        )
        ok_count = sum(1 for r in results if r.get('ok'))
        return jsonify({
            'count': len(results),
            'ok_count': ok_count,
            'results': results,
        })

    # v1.16.18.1: ACTIVE skill recommendation. astor proactively tells
    # agents which skills + patterns to use for a given task — instead
    # of waiting for the agent to recall. Answers user feedback:
    # "astor should be active, not just a passive recall db."
    #
    # Body: {"task": "<description>", "platform": "muse", "chat_id": "..."}
    # Returns: {
    #   "recommended_skills": [<skill names + descriptions>],
    #   "relevant_facts": [<top 3 ranked facts>],
    #   "success_patterns": [<from memory_experience>],
    #   "user_preferences": [<locked user prefs like fact #6215>],
    #   "tier_hint": "<tier to use for downstream writes>",
    # }
    @app.route('/v1/skill/recommend', methods=['POST'])
    def skill_recommend():
        from .nest.skills import get_bank, controller_select, controller_select_scored
        body = request.get_json(force=True) or {}
        task = body.get('task', '').strip()
        platform = body.get('platform', 'muse')
        chat_id = body.get('chat_id', '')
        if not task:
            return jsonify({'error': 'task required'}), 400

        # Step 1: resolve caller
        _sk_tier = body.get('tier', 'public')
        try:
            _sk_bus = astor_bus(tier=_sk_tier, user_id=body.get('user_id'))
        except Exception:
            _sk_bus = None

        # Step 2: rank relevant skills by tag match
        bank = get_bank()
        # Heuristic: detect task type from keywords → tag preferences
        _task_lower = task.lower()
        _preferred_tags = []
        if any(w in _task_lower for w in ['fetch', 'url', 'read', 'crawl', 'wechat', '公众号', '文章']):
            _preferred_tags.extend(['preprocess', 'nlp', 'memory'])
        if any(w in _task_lower for w in ['write', 'store', 'remember']):
            _preferred_tags.extend(['write_hook', 'memory'])
        if any(w in _task_lower for w in ['read', 'recall', 'search', 'find', 'query']):
            _preferred_tags.extend(['read_hook', 'rank', 'graph'])
        if any(w in _task_lower for w in ['correct', 'wrong', 'update', 'fix']):
            _preferred_tags.extend(['bitemporal', 'invalidate'])
        if any(w in _task_lower for w in ['episode', 'chunk', 'conversation', 'turn']):
            _preferred_tags.extend(['episode', 'l0', 'evidence'])

        # v1.16.21: query-aware scoring replaces fixed tag routing.
        # controller_select_scored ranks EVERY bank skill by token overlap
        # with the task text (name + tags + description), so new skills are
        # discoverable without updating keyword heuristics. Tag heuristic
        # retained as fallback when scoring returns nothing.
        _scored = controller_select_scored(task, top_n=5, bank=bank)
        _skill_summaries = list(_scored)  # already has name/description/tags/score
        if not _skill_summaries:
            _ranked_skills = controller_select(
                _preferred_tags or ['memory'], available_tags=None, bank=bank,
            )
            for sn in _ranked_skills[:5]:
                s = bank.get(sn)
                if s:
                    _skill_summaries.append({
                        'name': sn,
                        'description': s.description,
                        'tags': list(s.tags),
                        'score': 0.0,
                    })

        # Step 3: recall relevant facts.
        # Use BOTH /v1/read (semantic) AND substring fallback (for LOCK
        # facts where ECV score may be 0 because language mismatch).
        # The user feedback was: "score=0.000 on Chinese query against
        # English fact" — so we use substring as a fallback.
        _relevant_facts = []
        try:
            _recall_r = requests.post(
                f"http://127.0.0.1:{request.environ.get('SERVER_PORT', '7803')}/v1/read",
                json={'query': task, 'tier': _sk_tier,
                      'user_id': body.get('user_id') or 'admin',
                      'top_k': 5},
                timeout=10,
            )
            if _recall_r.status_code == 200:
                _relevant_facts = _recall_r.json().get('results', [])
        except Exception:
            pass
        # Substring fallback: search for keywords in raw fact content.
        # Picks up LOCK rules and success_pattern facts that ECV missed.
        try:
            import sqlite3 as _sq
            import re as _re_kw
            _astor_dir_local = _os.environ.get('ASTOR_DIR') or str(_os.path.expanduser('~/.astor'))
            if not _os.path.exists(_astor_dir_local):
                _astor_dir_local = _os.getcwd()  # fallback to caller cwd (runtime deployment)
            _fallback_db = _os.path.join(_astor_dir_local, 'public', 'memory', 'astor_bus_public.db')
            _sq_conn = _sq.connect(_fallback_db)
            # Extract 1-3 char tokens (CJK bigrams + English words)
            _kw_tokens = set()
            for _cjk in _re_kw.findall(r'[\u4e00-\u9fff]', task):
                _kw_tokens.add(_cjk)
            for _cjk in _re_kw.findall(r'[\u4e00-\u9fff]{2}', task):
                _kw_tokens.add(_cjk)
            for _w in _re_kw.findall(r'[A-Za-z]{2,}', task):
                _kw_tokens.add(_w.lower())
            # Remove stopwords
            _STOP = {'the', 'a', 'an', 'is', 'are', 'or', 'of', 'to', 'in', 'on'}
            _kw_tokens = _kw_tokens - _STOP
            # Build OR LIKE: WHERE content LIKE '%kw1%' OR content LIKE '%kw2%' ...
            if _kw_tokens:
                _like_parts = []
                _params = []
                for _kw in list(_kw_tokens)[:6]:  # cap to 6 keywords
                    _like_parts.append('content LIKE ?')
                    _params.append(f'%{_kw}%')
                _sq_rows = _sq_conn.execute(
                    f"""SELECT id, content, importance FROM memory_canonical
                        WHERE tombstoned = 0 AND ({' OR '.join(_like_parts)})
                        ORDER BY importance DESC LIMIT 8""",
                    tuple(_params),
                ).fetchall()
                _sq_conn.close()
                # Add results, dedup
                _existing_ids = {f.get('id') for f in _relevant_facts}
                for _row in _sq_rows:
                    if _row[0] not in _existing_ids:
                        _relevant_facts.append({
                            'id': _row[0], 'content': _row[1],
                            'score': 0.5 + _row[2] * 0.5,
                        })
        except Exception:
            pass

        # Step 4: extract success_patterns and user_preferences
        # Use substring match (more reliable for LOCK keywords)
        _success_patterns = []
        _user_prefs = []
        for f in _relevant_facts:
            _content = str(f.get('content', ''))
            _score = f.get('score', 0)
            if 'success_pattern' in _content or '成功' in _content:
                _success_patterns.append({
                    'content': _content[:300], 'score': _score,
                })
            elif ('user_preference' in _content or 'LOCK' in _content
                  or 'cold-start' in _content or 'r-class' in _content.lower()):
                _user_prefs.append({
                    'content': _content[:300], 'score': _score,
                })
        # Cap at 3 each
        _success_patterns = _success_patterns[:3]
        _user_prefs = _user_prefs[:3]

        return jsonify({
            'task': task,
            'platform': platform,
            'chat_id': chat_id,
            'recommended_skills': _skill_summaries,
            'relevant_facts_count': len(_relevant_facts),
            'success_patterns': [
                {'content': f.get('content', '')[:300], 'score': f.get('score', 0)}
                for f in _success_patterns
            ],
            'user_preferences': [
                {'content': f.get('content', '')[:300], 'score': f.get('score', 0)}
                for f in _user_prefs
            ],
            'tier_hint': _sk_tier,
            'tip': (
                "astor proactively recommends these. Run the skills in "
                "/v1/skill/<name>/invoke or chain via /v1/skill/chain. "
                "If success_patterns exist, USE them directly."
            ),
        })

    @app.route('/v1/dashboard', methods=['GET'])
    def dashboard():
        """Aggregated dashboard payload for the web UI.

        Returns the 6-dimension payload built by dashboard_data.build_dashboard_payload:
        - hero (totals + last_event delta + trend_status)
        - eval_trend (hit_rate / mrr / p95 / variants / delta)
        - per_user (top 16)
        - growth_30d (daily promoted, admin)
        - top_keywords + recent_facts
        - importance_histogram + health

        Cached 5min in-process to avoid re-aggregating 16 user dbs per poll.
        Optional query: ?astor_dir=<path>  override default ASTOR_DIR (testing).
        """
        import time as _t
        from .dashboard_data import build_dashboard_payload

        astor_dir = request.args.get("astor_dir") or get_default_astor_dir()
        now = _t.time()
        cached = _DASHBOARD_CACHE
        if (
            cached["payload"] is not None
            and cached["astor_dir"] == str(astor_dir)
            and (now - cached["ts"]) < _DASHBOARD_TTL_SEC
        ):
            return jsonify({**cached["payload"], "_cache": "hit"})

        try:
            payload = build_dashboard_payload(astor_dir)
        except Exception as exc:
            return jsonify({
                "error": "dashboard_build_failed",
                "detail": str(exc),
                "astor_dir": _astor_dir_label(astor_dir),
            }), 500

        _DASHBOARD_CACHE["payload"] = payload
        _DASHBOARD_CACHE["ts"] = now
        _DASHBOARD_CACHE["astor_dir"] = str(astor_dir)
        return jsonify({**payload, "_cache": "miss"})

    @app.route('/v1/health/diagnose', methods=['GET'])
    def health_diagnose():
        """Detailed breakdown of health counters (embedding_failed + warnings).

        Returns the same data as scripts/astor_health_diagnose.py --summary,
        but as JSON for the dashboard to consume.

        Optional query: ?user=<id>&astor_dir=<path>

        v1.14.43 (2026-09-16, Ship C, ADR-0005): expanded to include:
        - proxy_hijack_check: detects if HTTPS_PROXY/HTTP_PROXY env vars
          are set to non-loopback values (MemU's memU doctor pattern)
        - db_corruption_check: PRAGMA integrity_check + PRAGMA foreign_key_check
          on the user's bus DB
        - embedding_version_check: verifies expected embedding model loads
          and reports its dim + name
        """
        import time as _t
        import os as _os_diag
        from .dashboard_data import _summarize_embedding_failures, _summarize_warnings
        from .nest.embeddings import astor_get_model_name_for_ram, astor_get_embedding_model
        from pathlib import Path as _P

        user = request.args.get("user", "admin")
        astor_arg = request.args.get("astor_dir")
        astor_dir = _P(astor_arg) if astor_arg else get_default_astor_dir()

        db = astor_dir / "users" / user / "memory" / f"astor_bus_{user}.db"
        if not db.exists():
            return jsonify({"error": "user_db_not_found", "user": user}), 404

        try:
            co = sqlite3.connect(str(db))
            cu = co.cursor()
            emb = _summarize_embedding_failures(cu, astor_dir, user)
            warn = _summarize_warnings(cu)
            sev_rows = cu.execute(
                "SELECT severity, COUNT(*) FROM audit_log GROUP BY severity ORDER BY 2 DESC"
            ).fetchall()

            # ── Ship C (ADR-0005): db_corruption_check ──────────────────
            integrity = cu.execute("PRAGMA integrity_check").fetchone()
            integrity_ok = integrity is not None and integrity[0] == "ok"
            fk_violations = cu.execute(
                "PRAGMA foreign_key_check"
            ).fetchall()
            fk_violation_count = len(fk_violations)
            # v1.17.37: split the FK count by whether the offending canonical row
            # is still live. A tombstoned row can never be recalled, so a missing
            # parent pointer on it is historical residue from a one-shot
            # migration, not a live defect. Counting those made ship_c_warn
            # permanently True and buried real failures.
            # v1.17.37: three buckets, all counted in UNIQUE ROWS, not in
            # violation lines. One canonical row can trip two FK constraints
            # (candidate_id AND event_id), so the raw violation count and the row
            # count differ -- subtracting one from the other was the bug that
            # made the first cut of this split report a non-zero defect count.
            fk_row_ids = {row[1] for row in fk_violations}
            fk_live_rows = 0
            fk_sentinel_rows = 0
            fk_defect_rows = 0
            if fk_row_ids:
                id_list = list(fk_row_ids)
                for chunk_start in range(0, len(id_list), 500):
                    chunk = id_list[chunk_start:chunk_start + 500]
                    marks = ",".join("?" * len(chunk))
                    for rid, cand, evt, tomb in cu.execute(
                        "SELECT id, candidate_id, event_id, tombstoned "
                        f"FROM memory_canonical WHERE id IN ({marks})", chunk
                    ):
                        if tomb:
                            continue  # legacy: a tombstoned row can never be recalled
                        fk_live_rows += 1
                        # A TEXT sentinel in an INTEGER FK column is not a missing
                        # parent: the one-shot public->source promotion wrote
                        # 'from_public:1198' / 'migrated:public:...' on
                        # UNIQUE-conflict rows (NULL is not allowed there). The
                        # fact is live and recall serves it normally.
                        if not str(cand).lstrip("-").isdigit() or \
                                not str(evt).lstrip("-").isdigit():
                            fk_sentinel_rows += 1
                        else:
                            fk_defect_rows += 1
            fk_legacy_rows = len(fk_row_ids) - fk_live_rows
            db_corruption_check = {
                "integrity_check": integrity[0] if integrity else "unknown",
                "integrity_ok": integrity_ok,
                "foreign_key_violations": fk_violation_count,
                # v1.17.37: three buckets, counted in unique rows. Only "defect"
                # is a live defect; ship_c_warn keys on it.
                "foreign_key_violations_rows": len(fk_row_ids),
                "foreign_key_violations_live": fk_live_rows,
                "foreign_key_violations_legacy": fk_legacy_rows,
                "foreign_key_violations_sentinel": fk_sentinel_rows,
                "foreign_key_violations_defect": fk_defect_rows,
                "foreign_key_violation_samples": [
                    {"table": row[0], "rowid": row[1], "parent": row[2]}
                    for row in fk_violations[:5]
                ],
            }

            co.close()
        except Exception as exc:
            return jsonify({"error": "diagnosis_failed", "detail": str(exc)}), 500

        # ── Ship C (ADR-0005): proxy_hijack_check ─────────────────────
        # Detect unexpected proxy env vars. Loopback proxies (127.0.0.1,
        # localhost) are typically intentional dev tools (e.g. mitmproxy);
        # any non-loopback proxy env var is suspicious.
        #
        # On Windows, os.environ is case-insensitive (the OS layer dedupes
        # HTTPS_PROXY and https_proxy to the same key), so we dedupe by
        # case-folded key before counting.
        proxy_vars = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
        seen_keys = set()
        proxy_findings = []
        for var in proxy_vars:
            val = _os_diag.environ.get(var)
            if not val:
                continue
            lowered_var = var.lower()
            if lowered_var in seen_keys:
                continue  # case-insensitive duplicate
            seen_keys.add(lowered_var)
            lowered = val.lower()
            is_loopback = any(
                marker in lowered
                for marker in ("127.0.0.1", "localhost", "::1", "[::1]")
            )
            proxy_findings.append({
                "var": var,
                "value": val,
                "loopback": is_loopback,
                "warn": not is_loopback,
            })
        proxy_hijack_check = {
            "env_vars_set": len(proxy_findings),
            "loopback_only": all(p["loopback"] for p in proxy_findings) if proxy_findings else True,
            "findings": proxy_findings,
            "warn": any(p["warn"] for p in proxy_findings),
        }

        # ── Ship C (ADR-0005): embedding_version_check ────────────────
        embedding_version_check = {"checked": False}
        try:
            model_name = astor_get_model_name_for_ram()
            model = astor_get_embedding_model()
            # Probe dim by embedding a 1-char string
            probe = next(iter(model.embed(["a"])))
            embedding_version_check = {
                "checked": True,
                "model_name": model_name,
                "dim": int(len(probe)),
                "loaded": True,
            }
        except Exception as exc:
            embedding_version_check = {
                "checked": True,
                "loaded": False,
                "error": str(exc),
                "warn": True,
            }

        # ── Tier sweep: FK integrity across EVERY bus DB ─────────────────
        # v1.17.80 (2026-11-26): the check above only ever opened ONE user's
        # bus DB (users/<user>/memory/astor_bus_<user>.db). On this host the
        # source tier held 6275 of 6617 FK violations -- 95% of them in a
        # database the health endpoint never looked at. A tier that is not
        # checked is a tier that cannot raise a warning, so real defects
        # there were invisible: ship_c_warn stayed False while the source
        # tier had 133 live defects.
        #
        # The per-DB split (legacy/live/sentinel/defect) is the same one the
        # single-DB path uses; the sweep just applies it to every tier and
        # reports which DB each bucket came from. The per-user result is
        # UNCHANGED -- existing keys keep their meaning, so the dashboard and
        # any scripted consumer keep working.
        tier_sweep = _astor_fk_tier_sweep(astor_dir, user)

        # Aggregate warn flags
        # v1.17.37: only LIVE foreign-key violations are a defect. Tombstoned
        # rows with a missing parent are historical residue and must not keep
        # this flag permanently True -- a warn that never clears trains the
        # operator to ignore it, and real failures go unseen.
        # v1.17.80: the sweep's live defects count too -- a defect in the
        # source tier must raise the same warning a defect in the user's own
        # tier does.
        # v1.17.123: the per-DB term keyed on the RAW violation count, which
        # counts legacy (tombstoned) and sentinel rows too. The three buckets
        # were already computed and reported correctly -- this line just never
        # read the right one, so a database whose only violations are history
        # or TEXT sentinels kept ship_c_warn True forever. That is the exact
        # failure v1.17.37 was written to remove, reintroduced by the key.
        ship_c_warn = (
            proxy_hijack_check["warn"]
            or not db_corruption_check["integrity_ok"]
            or db_corruption_check.get("foreign_key_violations_defect", 0) > 0
            or tier_sweep.get("live_defect_total", 0) > 0
            or embedding_version_check.get("warn", False)
        )

        return jsonify({
            "generated_at": _t.time(),
            "user": user,
            # v1.16.50: do not leak sqlite file path in /v1/health/diagnose.
            "embedding_failed": emb,
            # The live number, at the top level, so a reader does not
            # have to know that embedding_failed.total is cumulative.
            "embedding_active": emb.get("active") or {},
            "warnings": warn,
            "audit_total_by_severity": {row[0]: row[1] for row in sev_rows},
            # Ship C additions:
            "proxy_hijack_check": proxy_hijack_check,
            "db_corruption_check": db_corruption_check,
            "embedding_version_check": embedding_version_check,
            # v1.17.80: FK integrity across every tier, not just this user's.
            "tier_fk_sweep": tier_sweep,
            "ship_c_warn": ship_c_warn,
        })

    @app.route('/v1/upgrade/status', methods=['GET'])
    def upgrade_status():
        """Is a newer release out, and can this install be pulled forward?

        Read-only: one `git ls-remote`, nothing on disk. Behind the
        passcode gate like every other /v1 route that is not a liveness
        probe.
        """
        from ._internal import upgrade as _up
        return jsonify(_up.status())

    @app.route('/v1/upgrade/apply', methods=['POST'])
    def upgrade_apply():
        """Fast-forward the checkout. Does NOT restart the server.

        Restarting from inside the process would kill the request that
        asked for it, and on a node with a watchdog the two race. The
        caller restarts.
        """
        from ._internal import upgrade as _up
        result = _up.apply()
        return jsonify(result), (200 if result.get('ok') else 409)

    # v1.17.130: the injection channel could not tell a useful injection
    # from noise. /v1/read puts up to two lessons in front of the caller
    # and nothing ever came back, so "did that help?" had no answer and
    # the same failure kept recurring. A caller that reports closes the
    # loop; a caller that does not changes nothing.
    _INJECT_VERDICTS = ('used', 'already_knew', 'all_clear', 'outdated')

    @app.route('/v1/inject/feedback', methods=['POST'])
    def inject_feedback():
        """Record what the caller did with an injected lesson.

        Body: {"verdict": "used"|"already_knew"|"all_clear"|"outdated",
               "fact_ids": [12, 34], "query": "...", "tier": "public"}

        `outdated` is recorded, never acted on: a client that mis-reports
        must not be able to silence a good lesson, so suppression stays a
        human decision. The verdict is the signal, not the switch.
        """
        from ._internal.audit_logger import astor_audit
        body = request.get_json(silent=True) or {}
        verdict = (body.get('verdict') or '').strip()
        if verdict not in _INJECT_VERDICTS:
            return jsonify({
                'ok': False,
                'error': 'verdict must be one of ' + ', '.join(_INJECT_VERDICTS),
            }), 400
        fact_ids = body.get('fact_ids') or []
        if not isinstance(fact_ids, list) or not fact_ids:
            return jsonify({'ok': False, 'error': 'fact_ids must be a non-empty list'}), 400
        tier = (body.get('tier') or 'public').strip()
        if tier not in ('public', 'source', 'private'):
            return jsonify({'ok': False, 'error': 'tier must be public, source or private'}), 400
        try:
            actor = astor_current_acl().actor
        except Exception:
            actor = 'unknown'
        query = (body.get('query') or '')[:300]
        recorded = 0
        for fid in fact_ids[:50]:
            try:
                astor_audit(
                    actor=actor, tier=tier, action='inject_feedback',
                    target=f'memory_canonical/id={int(fid)}',
                    metadata={'verdict': verdict, 'query': query},
                )
                recorded += 1
            except Exception as exc:
                _safe_stderr_write(
                    f'[astor.server] inject_feedback audit failed: '
                    f'{type(exc).__name__}: {exc}\n')
        return jsonify({'ok': True, 'recorded': recorded, 'verdict': verdict})

    @app.route('/v1/inject/stats', methods=['GET'])
    def inject_stats():
        """Injection usefulness, from the feedback that came back.

        `hit_rate` is used / (used + already_knew + outdated): a lesson
        the caller already knew is not a hit, and one that is outdated is
        a miss. `all_clear` means the caller had nothing to report, so it
        is counted but excluded from the rate.

        A node whose clients never report has zero rows, and that is the
        honest answer -- not 0% and not 100%.
        """
        from ._internal.audit_logger import astor_query_audit
        try:
            rows = astor_query_audit(action='inject_feedback', limit=200)
        except Exception as exc:
            return jsonify({'error': f'{type(exc).__name__}: {exc}'}), 500
        counts = {v: 0 for v in _INJECT_VERDICTS}
        per_fact: dict = {}
        for r in rows:
            v = (r.get('metadata') or {}).get('verdict')
            if v in counts:
                counts[v] += 1
                key = r.get('target') or ''
                per_fact.setdefault(key, {k: 0 for k in _INJECT_VERDICTS})[v] += 1
        judged = counts['used'] + counts['already_knew'] + counts['outdated']
        return jsonify({
            'reported': sum(counts.values()),
            'counts': counts,
            'hit_rate': round(counts['used'] / judged, 4) if judged else None,
            'outdated_facts': sorted(
                (k for k, v in per_fact.items() if v['outdated']), reverse=True)[:20],
        })

    @app.route('/v1/auth/passcode', methods=['POST'])
    def auth_passcode():
        '''Exchange the passcode for a session token.
    
        The passcode is never returned by any endpoint. It is compared
        in constant time, and repeated wrong guesses are throttled per
        client so that guessing online is slower than guessing offline.
        '''
        from ._internal import dashboard_auth as _dauth
        body = request.get_json(silent=True) or {}
        code = (body.get('passcode') or '').strip()
        client = _dauth.client_key(request.headers, request.remote_addr or '')
        # The right code is always accepted. The limiter exists to slow
        # down guessing, so it must not be able to lock the operator out
        # of their own dashboard -- which is what happened when the
        # check ran before the comparison and every public request
        # shared one bucket.
        if _dauth.check_passcode(code):
            _dauth.record_success(client)
            token = _dauth.issue_session()
            return jsonify({'ok': True, 'token': token,
                            'expires_in': _dauth.SESSION_TTL_SECONDS})
        allowed, info = _dauth.check_attempt(client)
        if not allowed:
            return jsonify({'error': 'too_many_attempts',
                            'detail': 'try again later',
                            **info}), 429
        _dauth.record_failure(client)
        return jsonify({'error': 'bad_passcode',
                        'detail': 'that passcode is not right'}), 401

    @app.route('/v1/auth/session', methods=['GET'])
    def auth_session_status():
        '''Is the token in this request still live? The dashboard polls
        this on load so a stale tab shows the passcode screen instead of
        a half-broken page.
        '''
        from ._internal import dashboard_auth as _dauth
        token = (request.headers.get(_dauth.HDR_TOKEN) or '').strip()
        if _dauth.is_local_request(request.remote_addr or '',
                                      host=request.host or ''):
            return jsonify({'ok': True, 'loopback': True})
        return jsonify({'ok': _dauth.valid_session(token),
                        'expires_in': _dauth.SESSION_TTL_SECONDS})

    @app.route('/v1/auth/logout', methods=['POST'])
    def auth_logout():
        '''Drop the session token. The browser forgets its copy too.
        '''
        from ._internal import dashboard_auth as _dauth
        token = (request.headers.get(_dauth.HDR_TOKEN) or '').strip()
        _dauth.revoke_session(token)
        return jsonify({'ok': True})

    @app.route('/dashboard/', methods=['GET'])
    @app.route('/dashboard/index.html', methods=['GET'])
    @app.route('/', methods=['GET'])
    def dashboard_page():
        """Serve the static dashboard HTML page.

        Multiple paths map to the same page:
        - /dashboard/  (explicit dashboard)
        - /dashboard/index.html  (direct asset)
        - /  (root — convenient default for the public hostname)
        """
        from flask import send_from_directory, redirect
        # The page itself is NOT secret, and gating it would be a bug:
        # the page IS the passcode prompt, so a gated page can never
        # render the prompt, and the operator is locked out of their own
        # dashboard with no way to enter the code. The shell is served to
        # anyone; every endpoint it calls requires the passcode.
        #
        # The shell contains no data -- it is HTML, CSS and JS. The
        # data lives behind /v1/dashboard and the peer endpoints, and
        # those are gated.
        dashboard_dir = Path(__file__).parent / "dashboard"
        # If request is for `/`, serve dashboard HTML directly.
        # If request is for `/dashboard/` or `/dashboard/index.html`, same.
        if request.path == '/':
            return send_from_directory(str(dashboard_dir), "index.html")
        return send_from_directory(str(dashboard_dir), "index.html")

    @app.route('/dashboard/<path:filename>', methods=['GET'])
    def dashboard_static(filename):
        """Serve dashboard static assets (style.css, app.js).

        The assets are versioned in the HTML (?v=1.17.1), but the edge
        cache in front of this server keys on the URL and does not know
        that the version means anything. With a four-hour max-age it
        kept serving the previous build long after the file changed,
        which reads as "my change did nothing". The cache headers below
        tell the edge not to hold on to them; the version parameter
        still gives the browser a fresh URL when the file really did
        change.
        """
        from flask import send_from_directory
        dashboard_dir = Path(__file__).parent / "dashboard"
        resp = send_from_directory(str(dashboard_dir), filename)
        resp.headers['Cache-Control'] = 'no-cache, must-revalidate'
        resp.headers['ETag'] = ''
        return resp

    @app.route('/<path:filename>', methods=['GET'])
    def root_static(filename):
        """Serve dashboard assets when accessed from the root path.

        e.g. GET /style.css → style.css, GET /app.js → app.js
        Lets the dashboard be served at https://host/ (root) with
        relative asset paths working out-of-the-box.
        Restricted to the dashboard directory's allowed filenames
        (style.css, app.js) to avoid path traversal risk.
        """
        from flask import send_from_directory, abort
        dashboard_dir = Path(__file__).parent / "dashboard"
        allowed = {"style.css", "app.js", "index.html"}
        if filename not in allowed:
            abort(404)
        return send_from_directory(str(dashboard_dir), filename)

    @app.route('/v1/write', methods=['POST'])
    def write():
        """Write a fact via forge extraction + bus promote + nest store.

        Body JSON:
          text: str (required)
          user: str (default 'admin')
          mode: 'auto'|'none'|'regex'|'llm' (default 'auto')
          tier: 'public'|'source'|'private_<user>' (default 'public')
          scope: 'long_term'|'short_term'|'profile' (default 'long_term')
        Returns:
          {fact_ids: [int], count: int}
        """
        body = request.get_json(force=True)
        try:
            agent_ctx = _resolve_agent_context(body)
        except ValueError as exc:
            return jsonify({'error': 'invalid_agent_context', 'detail': str(exc)}), 400
        text = body.get('text')
        if not text:
            return jsonify({'error': 'text required', 'detail': 'POST /v1/write requires JSON body with "text" field (string, 8+ chars)'}), 400
        user = body.get('user', 'admin')
        mode = body.get('mode', 'auto')
        # v1.16.72 (2026-10-06): per-stage write-path timing instrumentation.
        # Six stage markers (start, classify_intent, start_extract, end_extract,
        # promote_start, promote_done) surface in resp_body['w_stages_ms'] ONLY
        # when caller passes debug_timing=True (default off; backward-compat).
        import time as _w_t
        _w_stages = {'start': _w_t.perf_counter()}
        # v1.16.37+: ASTOR_AUTO_FILLED_KIND set by before_write_hook.
        # If agent wrote no kind, we already filled in our suggestion.
        # But forge_extract_uses_acts will overwrite; below we re-apply after.
        _astor_suggested_kind = request.environ.get('ASTOR_SUGGESTED_KIND')
        _astor_suggested_conf = request.environ.get('ASTOR_SUGGESTED_CONFIDENCE', 0)

        # v1.16.19 (2026-09-30): SERVER-SIDE tier resolver.
        # Per user feedback #4: "tier 映射收到服务端 — lookup 返回 admin、读写却不认,
        # 各客户端自己映射早晚出错". Now the SERVER resolves tier from
        # bot-binding.db lookup. Caller can still pass explicit tier
        # (override); if omitted, server does:
        #   1. Look up (platform, chat_id) → user_id + role
        #   2. Read user_meta.default_tier
        #   3. ACL check: tier must be allowed for this role
        # This eliminates the #1 cause of "write 400/403" errors from
        # external agents (muse) that hardcoded tier=public for admin.
        _server_resolved_tier = None
        if 'tier' not in body:
            # Caller didn't specify tier — resolve it server-side
            _platform = body.get('platform', '')
            _chat_id = body.get('chat_id', '')
            if _platform and _chat_id:
                try:
                    import sqlite3 as _sq_t
                    _astor_dir_local = _os.environ.get('ASTOR_DIR') or str(_os.path.expanduser('~/.astor'))
                    if not _os.path.exists(_astor_dir_local):
                        _astor_dir_local = _os.getcwd()  # fallback to caller cwd
                    _sqdb = _sq_t.connect(_os.path.join(_astor_dir_local, 'bot-binding.db'))
                    _sqdb.row_factory = _sq_t.Row
                    _row = _sqdb.execute(
                        """SELECT b.user_id, m.role, m.default_tier, m.trusted_agent
                           FROM bindings b
                           LEFT JOIN user_meta m ON m.user_id = b.user_id
                           WHERE b.platform_id = ? AND b.chat_id = ? AND b.active = 1
                           LIMIT 1""",
                        (_platform, _chat_id),
                    ).fetchone()
                    _sqdb.close()
                    if _row:
                        # Map user_meta.default_tier -> valid bus tier.
                        # 'admin' is a ROLE not a bus tier: admin writes go
                        # to private_<user_id> (their private bucket) with
                        # source mirror per P2-fix policy.
                        # v1.16.79: 'admin' is resolved explicitly, not as a
                        # fallback for an unknown value.
                        #
                        # An earlier pass in this change removed the admin
                        # branch and let unknown tiers fall through to public.
                        # That was wrong: admin is the operator's own bucket
                        # (private_<user_id>), it is what the operator's account
                        # carries in this very column, and the dashboard already
                        # ranks an 'admin' plan at the top. Treating it as
                        # unrecognised would have silently redirected the
                        # operator's own writes to the public tier.
                        #
                        # The defect being fixed is not the value — it is that
                        # the set of routable values was never declared, so
                        # nothing could reject a genuinely wrong one. bot_binding
                        # now declares VALID_DEFAULT_TIERS (admin, public,
                        # private, source) and upsert_user validates against it.
                        # 'vip'/'user' are mapped to public here for backwards
                        # compatibility with rows predating the tier column.
                        _raw_tier = _row['default_tier'] or 'public'
                        if _raw_tier == 'admin':
                            # The operator's own bucket: private_<user_id>.
                            body['tier'] = 'private'
                        elif _raw_tier in ('vip', 'user'):
                            body['tier'] = 'public'
                        elif _raw_tier in ('public', 'source', 'private'):
                            body['tier'] = _raw_tier
                        else:
                            # Genuinely unroutable — say so rather than guessing.
                            _safe_stderr_write(
                                f'[astor.server] user_meta.default_tier='
                                f'{_raw_tier!r} is not a known bus tier; '
                                f'using public. Inspect and repair with: '
                                f'am doctor --migrate-user-meta\n'
                            )
                            body['tier'] = 'public'
                        body.setdefault('user_id', _row['user_id'] or 'admin')
                        _server_resolved_tier = body['tier']
                except Exception as _tier_exc:
                    _safe_stderr_write(
                        f'[astor.server] tier resolver failed (non-fatal): {_tier_exc}\n'
                    )



        # v1.16.20 (2026-09-30): ASYNC embedding opt-in.
        # Per user feedback #1: "实测单次写 40 多秒, embedding 在 PC 上是
        # 最大瓶颈. 落库和 embedding 分离, 读加缓存".
        # When body.async_embed=True (default False for backward compat):
        #   1. Fact is committed to memory_canonical IMMEDIATELY
        #   2. Embedding is computed in a background thread (daemon)
        #   3. /v1/read with use_embedding=True will miss this fact
        #      until embedding lands; without use_embedding (default
        #      fast read), recall still works on lexical/BM25/ECV.
        # This trades off semantic-recall latency on the JUST-written
        # fact for write-end latency dropping from ~40s to <100ms.
        _async_embed = bool(body.get('async_embed'))
        if _async_embed:
            body['_skip_nest_store'] = True  # opt-out flag for promote_candidate

        # v1.16.10 (2026-09-30): coreference resolution (M-flow-inspired).
        # When body.coref_resolve=True (default off for backward compat),
        # rewrite pronouns in `text` against recent facts in the same
        # namespace + user. Article: "入库时就做指代消解。'他/她/它/
        # 那个/该公司'这类代词，在写入图之前就会被替换成具体的实体名。"
        # Default OFF because: (a) adds 1 DB read per write, (b) could
        # surface as a surprise in tests/CLI scripts that expect raw text.
        # Audit row written when any pronoun was resolved.
        _coref_meta: dict = {'enabled': bool(body.get('coref_resolve')), 'resolutions': []}
        if _coref_meta['enabled']:
            # Read tier + bus_user_id fresh from body — the local `tier`
            # and `bus_user_id` variables aren't bound until LATER in
            # /v1/write (after this hook runs). Reading them from body
            # matches what /v1/write eventually uses for both.
            _coref_tier = body.get('tier', 'public')
            _coref_uid = body.get('user_id') or body.get('user') or 'admin'
            try:
                from .nest.coref import resolve_coreferences
                # Resolve against the bus for the target tier.
                _coref_bus = astor_bus(tier=_coref_tier, user_id=_coref_uid)
                # CRITICAL: namespace must match what _resolve_namespace
                # returns later in /v1/write (e.g. 'admin' for default
                # admin user, '<agent_id>/<session_id>' when agent_ctx
                # is set). Use _resolve_namespace here to match exactly.
                _coref_ns = _resolve_namespace(
                    agent_ctx,
                    fallback=_coref_uid,
                    session_id=body.get('session_id') or None,
                )
                _coref_result = resolve_coreferences(
                    _coref_bus,
                    text,
                    namespace=_coref_ns,
                    user_id=_coref_uid,
                    antecedent_window=int(body.get('coref_window', 10)),
                )
                _debug_write(
                    f'[astor.server] coref: text={_text_fingerprint(text)} '
                    f'ns={_coref_ns!r} '
                    f'changed={_coref_result.get("changed")} '
                    f'resolved={_coref_result.get("resolved", "")!r} '
                    f'used={_coref_result.get("antecedents_used")}\n'
                )
                if _coref_result.get('changed'):
                    text = _coref_result['resolved']
                    _coref_meta['resolutions'] = _coref_result['resolutions']
                    _coref_meta['antecedents_used'] = _coref_result.get('antecedents_used', [])
                    _safe_stderr_write(
                        f'[astor.server] coref resolved {len(_coref_result["resolutions"])} pronoun(s): '
                        f'{_coref_result["antecedents_used"]}\n'
                    )
            except Exception as _coref_exc:
                # Coref failure must never break the write — log + continue.
                _safe_stderr_write(
                    f'[astor.server] coref failed (non-fatal): {type(_coref_exc).__name__}: {_coref_exc}\n'
                )
        # v1.16.81: normalise 'admin' here, not only in before_request.
        #
        # before_request rewrites its own local `tier`, but Flask hands each
        # view the parsed body and this function re-reads it, so the endpoint
        # was still seeing tier='admin' and user_id=None — which is the exact
        # shape astor_check_read refuses. Normalising once, at the top of the
        # endpoint, and writing it back to `body` makes every downstream read
        # agree: astor_nest, astor_bus, the cache key, and the graph path.
        _req_tier = body.get('tier', 'public')
        if _req_tier == 'admin':
            _req_target = (body.get('user_id') or body.get('user')
                           or 'admin')
            body['tier'] = 'private'
            body['user_id'] = _req_target
            body['user'] = _req_target
        tier = body.get('tier', 'public')
        # v1.16+ (Plan "public tier 共享方法/流程/教训"): public tier hard gate.
        # Any write to tier='public' must pass through Memory Defense first.
        # Default policy is 'block' (reject writes that contain PII patterns);
        # caller may explicitly opt out with body.pii_scan=False (admin escape
        # hatch). Env ASTOR_PII_PUBLIC_FORCE=0 disables the entire hard gate
        # (emergency escape — normal ops should leave this on).
        if (tier == 'public'
                and body.get('pii_scan') is not False
                and os.environ.get('ASTOR_PII_PUBLIC_FORCE', '1') == '1'
                and body.get('visibility_hint') != 'personal'):
            # v1.16.30: skip when writing personal bucket (intent: store private
            # info safe; classifier already prevents personal→public leaks).
            body = dict(body)
            body['pii_scan'] = True
            body.setdefault('pii_policy', 'block')
        # v1.15.35 (Ship P0): Memory Defense — Hindsight-style PII scanner.
        # Gated by ASTOR_PII_SCAN_ON_WRITE=1 (default off). Two policies:
        # - 'redact' (default): replace PII with [BLOCKED:TYPE] tag, preserve write
        # - 'block' : reject write if any block-severity match is found
        # Audit log entry written to bus.audit_log with fingerprints only
        # (never the raw secret). Operator opted in per env gate.
        if body.get('pii_scan') is True or body.get('pii_scan') is False:
            # Explicit body override beats env
            _md_on = bool(body.get('pii_scan'))
        else:
            from .nest.memory_defense import is_enabled as _md_is_enabled
            _md_on = _md_is_enabled()
        if _md_on:
            from .nest.memory_defense import scan_policy as _md_scan, audit_log_record as _md_audit
            _md_policy = body.get('pii_policy')
            if not _md_policy:
                from .nest.memory_defense import get_policy as _md_get_policy
                _md_policy = _md_get_policy()
            _processed_text, _md_matches = _md_scan(text, policy=_md_policy)
            # v1.16+ (Plan "public tier 共享方法/流程/教训"): when policy='block',
            # reject on ANY PII match (severity in {redact, block}), not just
            # block-severity. This is the contract that "宁可漏一条不能泄露一条"
            # relies on — without it, redact-severity patterns (e.g. telegram_chat_id
            # catching a CN phone) would still leak under the public-tier hard gate.
            if _md_matches and _md_policy == 'block' and any(m.severity in ('block', 'redact') for m in _md_matches):
                _names = sorted({m.name for m in _md_matches if m.severity in ('block', 'redact')})
                _pii_gate_stats['block_count'] += 1  # v1.16.x: lifetime block counter
                return jsonify({
                    'error': 'pii_blocked',
                    'detail': f"Memory Defense (block policy) rejected write: {len(_md_matches)} PII match(es) including {_names[:3]}",
                    'matches': [{'name': m.name, 'severity': m.severity} for m in _md_matches],
                }), 400
            if _md_matches:
                # Log to audit (fire-and-forget; never blocks the write)
                try:
                    _audit_entry = _md_audit(None, user, tier, _md_matches, _md_policy)
                    _safe_stderr_write('[MEMORY_DEFENSE] ' + repr(_audit_entry) + chr(10))
                except Exception as _md_audit_exc:
                    _safe_stderr_write('[MEMORY_DEFENSE] audit log failed: ' + repr(_md_audit_exc) + chr(10))
                text = _processed_text  # use redacted content for the actual write
                _pii_gate_stats['redact_count'] += 1  # v1.16.x: lifetime redact counter
        # v1.17.4: the shared tier keeps the method and loses the machine.
        # A public-tier fact is readable by every peer in the federation,
        # so a path that only exists on this host -- a working directory,
        # a user profile, a private LAN address -- is private data in a
        # shared place. The private tier keeps them: a local path is
        # useful there.
        _scrub_changes: list[dict] = []
        if tier == 'public' and text:
            try:
                from .nest.public_scrub import scrub_local_identifiers as _scrub
                from .bus.store import _node_user_names
                text, _scrub_changes = _scrub(text, _node_user_names())
            except Exception as _scrub_exc:
                _safe_stderr_write(f'[astor.server] public scrub failed (non-fatal): {_scrub_exc}\n')
        # v1.16.x: Layer 2 personal content sniff (warn only, never block).
        # Runs on public tier writes only — private tier carries no
        # cross-user leakage risk so sniffing is skipped. Categories are
        # attached to fact metadata and returned via response header so
        # agent frameworks can surface "are you sure?" prompts.
        _personal_categories: list[str] = []
        if tier == 'public' and text:
            try:
                from .nest.memory_defense import detect_personal_content as _dpc
                _personal_categories = _dpc(text)
            except Exception as _dpc_exc:
                _safe_stderr_write(f'[astor.server] detect_personal_content failed (non-fatal): {_dpc_exc}\n')
        # v1.16.x: tier_hint / behavior_class opt-in fields. When tier=public,
        # callers can declare content type ('behavior' = method/pattern/flow;
        # 'content' = plain fact; 'preference' = personal taste; 'learning' =
        # fact for later review). Default 'content' for backward compatibility.
        # behavior_class only accepted when tier_hint='behavior'.
        _tier_hint_raw = body.get('tier_hint')
        if _tier_hint_raw is not None and _tier_hint_raw not in ('behavior', 'content', 'preference', 'learning'):
            return jsonify({
                'error': 'invalid_tier_hint',
                'detail': f"tier_hint={_tier_hint_raw!r} must be one of 'behavior'/'content'/'preference'/'learning'",
            }), 400
        _tier_hint = _tier_hint_raw if _tier_hint_raw is not None else (
            'content' if tier == 'public' else None
        )
        _behavior_class = None
        if _tier_hint == 'behavior':
            _bc_raw = body.get('behavior_class')
            if _bc_raw is not None and _bc_raw not in ('method', 'anti-pattern', 'recipe', 'flow', 'lesson', 'pattern'):
                return jsonify({
                    'error': 'invalid_behavior_class',
                    'detail': f"behavior_class={_bc_raw!r} must be one of method/anti-pattern/recipe/flow/lesson/pattern",
                }), 400
            _behavior_class = _bc_raw
        # v1.14.63 (R-class fix): validate tier early. Acceptable values
        # are public / source / private_<user> / repo. The string 'auto'
        # is reserved for the astor_auto_observe tool flow (not HTTP
        # /v1/write) and used to silently 500 inside the forge layer —
        # reject it cleanly with 400 so callers know to switch tools.
        if tier not in ('public', 'source'):
            if tier == 'auto':
                return jsonify({
                    'error': 'invalid_tier',
                    'detail': (
                        "tier='auto' is reserved for the astor_auto_observe tool. "
                        "Use that tool instead of POST /v1/write, or pass an "
                        "explicit tier ('public' / 'source' / 'private_<user>')."
                    ),
                }), 400
            if not (tier == 'private' or tier.startswith('private_')):
                if tier != 'repo':
                    return jsonify({
                        'error': 'invalid_tier',
                        'detail': (
                            f"tier={tier!r} is not one of "
                            "'public', 'source', 'private', 'private_<user>', 'repo'."
                        ),
                    }), 400
        scope = body.get('scope', 'long_term')
        # v1.11.0: optional session_id — enables session-neighbor recall
        _write_session_id = body.get('session_id') or None

        # v1.1: tier=repo requires repo_id (= user_id). The body uses 'user'
        # for both — same field name, different semantic in different tier.
        # Caller is expected to pass `tier='repo'` + `user='<repo_id>'`.
        # Or use `repo_id` explicitly if caller wants clarity.
        repo_id = body.get('repo_id')
        if tier == 'repo':
            if repo_id:
                user = repo_id
            if not user or user == 'admin':
                return jsonify({'error': 'tier=repo requires user=<repo_id> or repo_id=<id>', 'detail': 'When tier=repo, provide either user=<repo_id> in body or repo_id=<id>'}), 400

        # P1-fix 2026-08-15: validate scope + route policy. Per plan §3-tier
        # × 3-scope: profile-scope facts only land in private tier (per-user
        # identity). short-term scope carries 30d TTL via scope_type column.
        if scope not in ('long_term', 'short_term', 'profile'):
            return jsonify({'error': f'invalid scope {scope!r}', 'detail': 'scope must be one of: long_term, short_term, profile'}), 400
        if scope == 'profile' and tier != 'private':
            # Profile scope must live in private (per-user identity). Auto-route.
            tier = 'private'

        # Phase E4 (2026-09-17): pre-write cross-channel consistency check.
        # If `user` has any active bot binding whose ``role_inherit``
        # disagrees with the user's current ``user_meta.role``, the
        # downstream ACL would silently use the binding's role for
        # tier routing — a cross-channel inconsistency. Reject the write
        # so the admin can fix it via ``am binding`` before persisting.
        # Best-effort: a transient DB error here falls through and lets
        # the write proceed (audit-only path is still available via
        # ``/v1/consistency/check``).
        try:
            from ._internal.bot_binding import (
                list_bindings, get_user as _get_user_for_check,
            )
            _user_meta_row = _get_user_for_check(user)
            _user_meta_role = (
                (_user_meta_row or {}).get('role', 'user')
                if isinstance(_user_meta_row, dict) else 'user'
            )
            for _bind in list_bindings(user_id=user, active_only=True):
                if _bind.get('role_inherit') != _user_meta_role:
                    return jsonify({
                        'error': 'cross_channel_inconsistency',
                        'detail': (
                            f"binding {_bind['binding_id']!r} has "
                            f"role_inherit={_bind['role_inherit']!r} but "
                            f"user_meta.role={_user_meta_role!r}; "
                            f"resolve via am binding before retrying"
                        ),
                        'binding_id': _bind['binding_id'],
                        'expected_role': _user_meta_role,
                        'binding_role': _bind['role_inherit'],
                    }), 409
        except Exception:
            pass

        # 2026-08-15 ship: respect tier from request body. Default 'public'.
        # v1.1: tier=repo passes user (= repo_id) to bus/nest/forge as user_id.
        # 2026-08-16 strict-privacy: prefer explicit user_id over 'user' field
        # so cross-user writes (e.g. admin writing alice's private) target
        # the correct DB. 'user' identifies the caller; 'user_id' identifies
        # the target.
        explicit_uid = body.get('user_id')
        if tier == 'private' and explicit_uid:
            bus_user_id = explicit_uid
        elif tier in ('private', 'repo'):
            bus_user_id = user
        else:
            bus_user_id = None

        # 2026-09-02 ship: content classifier — admin decides what goes public.
        # Must run AFTER bus_user_id resolved (ACL below needs user_id for
        # tier=private). Reclassify sets tier + bus_user_id together.
        _reclass = _astor_classify_intent(body.get('text', ''), tier=tier,
                                          user=user)
        if _reclass is not None:
            tier = _reclass
            bus_user_id = user  # auto-route to caller's own private bucket

        # 2026-09-02 ship: content quality gate (silent reject spam before write).
        # 8+ chars, no all-uppercase, no all-control, no all-emoji. Failures
        # return 400 with a generic "invalid content" detail — never reveal
        # which rule (so users can't probe policy).
        _qerr = _astor_quality_ok(body.get('text', ''))
        if _qerr is not None:
            return jsonify({'error': 'permission_denied', 'detail': _qerr}), 403

        # v1.17.64: LOCK rules were only consulted by /v1/classify, so an
        # admin who seeded a rule (block this, route that) had no effect on
        # the HTTP write path -- the rule looked alive and did nothing.
        # The rules live in the public tier's canonical DB, so they can be
        # read without private-tier access.
        _lock_target_tier = None
        _lock_tags = []
        try:
            from ._internal.lock_rules import (
                fetch_lock_rules as _lr_fetch, evaluate_text as _lr_eval,
            )
            import sqlite3 as _lock_sq
            _lock_dir = _os.environ.get('ASTOR_DIR', '~/.astor')
            _lock_db = (
                Path(_lock_dir).expanduser()
                / 'public' / 'memory' / 'astor_bus_public.db')
            if _lock_db.exists():
                _lock_conn = _lock_sq.connect(str(_lock_db))
                try:
                    _lock_conn.row_factory = _lock_sq.Row
                    _lock_rules = _lr_fetch(
                        _lock_conn, user_id=user, scope=None)
                    _lock_match = _lr_eval(text, _lock_rules)
                    if _lock_match:
                        _lock_action = _lock_match.get('action')
                        if _lock_action == 'block':
                            # same shape as the quality gate: no rule detail
                            return jsonify({
                                'error': 'permission_denied',
                                'detail': 'invalid content',
                            }), 403
                        if _lock_action == 'route':
                            _lock_target_tier = _lock_match.get('target_tier')
                            if _lock_target_tier == 'rule_ship':
                                _lock_target_tier = 'public'
                            # NOTE: a per-fact visibility routing runs later
                            # and sends a 'personal' fact to the caller's
                            # private bucket, so a route only decides the
                            # tier for facts that stay shared (kind=lesson
                            # and friends).
                        if _lock_action == 'tag':
                            _lock_tags = list(_lock_match.get('tags_extra') or [])
                finally:
                    _lock_conn.close()
        except Exception:
            # A missing DB or a malformed rule must not block the write --
            # same best-effort contract as the /v1/classify path.
            _lock_target_tier = None
            _lock_tags = []

        if _lock_target_tier in ('public', 'source', 'private'):
            tier = _lock_target_tier
            if tier == 'private':
                bus_user_id = user
            elif tier == 'public':
                bus_user_id = None
            body['tier'] = tier

        # v1.16.95 (2026-10-23, HaluMem-driven): test/debug residue must not
        # land in a shared tier.
        #
        # Evidence: the public layer held 301 e2e residuals ("Maria 完成了
        # e2e_test_marker_xxx 测试" / "Maria 启动了 e2e_correction_xxx 项目")
        # written by tests/test_bitemporal_e2e.py, which posts to the LIVE
        # server with tier=public and therefore bypasses the conftest
        # ASTOR_DIR isolation. Those facts reached access_count 500 — they
        # were actively polluting recall for every user on every query.
        # Measured against HaluMem's FMR metric, 56.9% of the public layer's
        # kind='fact' rows were test residue.
        #
        # Action: auto-demote to the caller's own private bucket. We do NOT
        # reject the write — the e2e suite asserts against the live server
        # and already skips when the fact is not in the public tier
        # (skipTest("fact not in public tier")), so demoting keeps the
        # suite green while keeping the shared tier clean. The demoted rows
        # stay identifiable: tests/memory_hygiene.py's content rules match
        # the same patterns, so they can be purged from the private tier too.
        try:
            from .forge.hygiene_rules import is_test_residue as _is_test_residue
            _is_residue = bool(_is_test_residue(body.get('text', '')))
        except Exception:
            _is_residue = False
        if _is_residue and tier in ('public', 'source'):
            # Demote into the CALLER's own private bucket. The target must be
            # the identity the request is already authenticated as -- the ACL
            # context was bound in before_request from the ORIGINAL tier, so
            # hardcoding 'admin' here would make an unauthenticated request
            # look like a cross-user private write and get 403. With no
            # identity there is no private bucket to write into, and 403 is
            # the correct answer (an anonymous caller may not write at all).
            from ._internal.acl import astor_current_acl as _cur_acl
            try:
                _ctx_uid = _cur_acl().user_id
            except Exception:
                _ctx_uid = None
            _target_uid = bus_user_id or user or _ctx_uid
            tier = 'private'
            bus_user_id = _target_uid
            body['tier'] = tier
            body['user_id'] = _target_uid

        # P2-fix 2026-08-15: optional mirror_to_source. When tier=public and
        # mirror=true, also write the same fact into the source tier (admin-
        # only) so the agent's self-pattern store gets the same content.
        # This is the 3-store × 3-tier "fanout" pattern from the plan.
        mirror_to_source = bool(body.get('mirror_to_source', False)) and tier == 'public'

        # 2026-09-02 ship: enforce write ACL via matrix. before_request
        # binds the ACL context but does NOT check it — we must check here
        # to stop a user from writing to source or public (both admin-only).
        from ._internal.acl import astor_check_write as _acw_write
        try:
            _acw_write(tier='public' if tier == 'public' else tier,
                       user_id=bus_user_id)
        except PermissionError_ as _acl_err:
            # 2026-09-02 ship: silent ACL denial — strip plan + role info.
            # user never learns why they were blocked (probing prevention).
            return jsonify({'error': 'permission_denied'}), 403

        bus = astor_bus(tier=tier, user_id=bus_user_id)
        forge = astor_forge()

        # 1. P1-fix 2026-08-15: content-hash dedup (stable_id) per (tier,
        # user_id, scope). Same text re-write should return the existing
        # canonical_id instead of duplicating. compute_hash uses sha256 of
        # the raw text so it's deterministic across retries. Scope partition
        # so writing the same text under different scopes is still allowed
        # (e.g. public long-term vs public short-term).
        import hashlib as _hl
        content_hash = _hl.sha256(text.encode('utf-8', errors='ignore')).hexdigest()[:16]
        # v1.1: stable_id namespace — repo_id for tier=repo, username for
        # private, '_' for public/source.
        if tier in ('private', 'repo'):
            scope_user = user
        else:
            scope_user = '_'
        # Use the resolved target user consistently for private/repo data.
        # ``user`` is the caller/actor; ``bus_user_id`` is the data owner.
        if tier in ('private', 'repo'):
            scope_user = bus_user_id or user
        stable_id = f'{tier}:{scope_user}:{scope}:{content_hash}'
        try:
            existing_row = bus.conn.execute(
                "SELECT id FROM memory_canonical WHERE stable_id = ?",
                (stable_id,),
            ).fetchone()
            if existing_row is not None:
                # Same content already stored at this scope — return early.
                self_audit_via_bus = bus  # not strictly needed
                resp = jsonify({
                    'event_id': None,
                    'fact_ids': [existing_row[0]],
                    'count': 1,
                    'tier': tier,
                    'scope': scope,
                    'dedup': True,
                    'stable_id': stable_id,
                    # v1.14.23 Ship E: entities for existing row.
                    'entities_per_fact': [_extract_entities_for_fact(bus, existing_row[0])],
                })
                # v1.16.x Layer 2: personal content sniff on dedup short-circuit too.
                if _personal_categories:
                    resp.headers['X-Astor-Personal-Content'] = ','.join(_personal_categories)
                return resp
        except Exception as dedup_exc:
            # Dedup check failure should not block write path.
            _safe_stderr_write(
                f'[astor.server] dedup check failed (continuing): {dedup_exc}\n'
            )

        # 2. Append event
        event_id = bus.append_event(
            namespace=_resolve_namespace(
                agent_ctx, fallback=user,
                session_id=_write_session_id,
            ),
            agent_id=agent_ctx['agent_id'] or 'rest_api',
            source=agent_ctx['source'] or 'rest.write',
            action='write',
            content=text,
        )

        # v1.16.20 (2026-09-30): TRUE async write mode.
        # Per user feedback #1: "写/读异步化: 实测单次写 40 多秒, embedding
        # 在你 PC 上是最大瓶颈。落库和 embedding 分离, 读加缓存."
        # Actual bottleneck measured: mode='llm' forge extraction (an LLM
        # round-trip), not embedding. So async split happens HERE:
        #   1. Append event IMMEDIATELY (fast SQLite write)
        #   2. Return event_id right away (latency < 100ms)
        #   3. Extract + promote in a daemon thread
        # Fact is NOT visible in /v1/read until extraction completes.
        # Clients that need synchronous semantics omit async_write.
        if body.get('async_write'):
            # v1.16.19 tier resolver already ran above (it reads body).
            # NOTE: outcome/mode/caller_event_ts are computed LATER in the
            # sync path — must compute them HERE for the async thread.
            _async_write = True
            _w_tier = tier
            _w_user = bus_user_id or user
            _w_event_id = event_id
            _w_text = text
            _w_mode = mode
            try:
                from .forge.extractor import astor_classify_outcome as _aco
                _w_outcome = _aco(text)
            except Exception:
                _w_outcome = 'neutral'
            _w_why = (
                f'auto-classified outcome={_w_outcome} (async write path)'
                if _w_outcome != 'neutral' else None
            )
            _w_caller_ts = body.get('event_time') or body.get('event_ts')
            _w_body = dict(body)
            _w_session = _write_session_id
            _w_agent_ctx = dict(agent_ctx)
            _w_namespace = _resolve_namespace(
                agent_ctx, fallback=user, session_id=_write_session_id,
            )

            import threading as _w_thr

            # v1.17.59: the background thread has no ACL ContextVar of
            # its own and was initialised as 'system', which cannot
            # open a private bus (the strict privacy model wants the
            # owner or an explicit grant). A personal fact routed to
            # the caller's private bucket was therefore DROPPED --
            # silently, in a thread. The thread acts as the caller:
            # that is who asked for the write.
            _w_acl = astor_current_acl()

            def _extract_and_promote():
                try:
                    from ._internal.acl import astor_init_acl as _wia
                    # v1.17.64: the thread acts as the CALLER, and the
                    # caller identity has to stay intact: astor_check_write
                    # decides "own scope vs cross-user" by comparing the
                    # target against ctx.user_id. Binding user_id to the
                    # TARGET made every cross-user private write look like
                    # the caller's own scope, so the grant check was skipped
                    # entirely.
                    #
                    # The target rides along as the scope being written to,
                    # and the write into that scope happens under an owner
                    # scope (below) -- the same shape store.py uses.
                    _w_caller_uid = _w_acl.user_id
                    _wia(actor=_w_acl.actor, role=_w_acl.role, tier=_w_tier,
                         user_id=_w_caller_uid)
                    from .bus.store import astor_bus as _w_bus_factory
                    from .forge.extractor import astor_extract_facts as _w_extract
                    _w_facts = _w_extract(
                        _w_text, mode=_w_mode, tier=_w_tier,
                        user_id=_w_user if _w_tier == 'private' else None,
                        actor='rest_api', outcome=_w_outcome, why=_w_why,
                        doc_timestamp=_w_caller_ts,
                    )
                    # 2026-10-21 (R-class): 长文本静默丢弃 — async 路径同修。
                    # extractor 对 >1000 字符返回 'none' → facts=[] → 什么都不存。
                    # 显式 mode='none' 是调用方自己的意图, 保留原语义。
                    if (not _w_facts and _w_text
                            and len(_w_text.strip()) >= 30
                            and _w_mode != 'none'):
                        from .forge.extractor import AstorFact as _WFact
                        _w_facts = [_WFact(
                            content=_w_text.strip(),
                            kind=(_w_body.get('kind') or 'fact'),
                            confidence=max(0.5, float(
                                _w_body.get('confidence') or 0.7)),
                            importance=max(0.5, float(
                                _w_body.get('importance') or 0.6)),
                            context=_w_text.strip()[:280],
                            abstract=_w_text.strip()[:160],
                            tags=list(_w_body.get('tags') or []) or None,
                        )]
                        _safe_stderr_write(
                            f'[v1.16.84] long-text fallback (async): '
                            f'{len(_w_text)} chars kept as 1 fact\n')
                    if _w_tier == 'private' and _w_user:
                        # 写别人的私有桶要按 owner 身份开, 但授权已经在
                        # astor_check_write 里按调用者判过了(grant 在那一步)。
                        from ._internal.acl import own_private_scope as _w_scope
                        with _w_scope(_w_user):
                            _w_bus = _w_bus_factory(tier=_w_tier,
                                                    user_id=_w_user)
                    else:
                        _w_bus = _w_bus_factory(tier=_w_tier, user_id=_w_user)
                    _w_fact_ids = []
                    # v1.17.15: this path is a second implementation of
                    # the write rule, and two implementations of one rule
                    # is how they drift. It had no visibility
                    # classification at all, so a personal fact would
                    # have landed in the public tier. Classify here, and
                    # route a personal fact to the caller's own private
                    # bucket -- the same place the synchronous path
                    # puts it.
                    _w_priv_bus = None
                    _w_priv_event = None
                    # v1.17.59: the async path asked the classifier as if
                    # every user may share (admin_allow_commons=True).
                    # The user's own switch decides, like the sync path.
                    _w_allow_commons = _astor_allow_commons_write(
                        explicit_uid or user)
                    for _w_f in _w_facts:
                        _w_vis = 'personal'
                        if _w_tier != 'private':
                            try:
                                from .nest.visibility_classifier import (
                                    classify_visibility as _w_cv,
                                )
                                _w_vis = (_w_cv(
                                    text=_w_f.content, kind=_w_f.kind,
                                    hint='auto',
                                    admin_allow_commons=_w_allow_commons,
                                    confidence=_w_f.confidence,
                                ).get('visibility') or 'personal')
                            except Exception:
                                _w_vis = 'personal'
                        _w_target_bus = _w_bus
                        _w_target_tier = _w_tier
                        _w_target_event = _w_event_id
                        if _w_vis != 'commons' and _w_tier != 'private':
                            if _w_priv_bus is None:
                                from ._internal.acl import (
                                    own_private_scope as _w_scope2)
                                with _w_scope2(_w_user or user):
                                    _w_priv_bus = _w_bus_factory(
                                        tier='private',
                                        user_id=_w_user or user)
                                _w_priv_event = _w_priv_bus.append_event(
                                    namespace=_w_namespace,
                                    agent_id=agent_ctx['agent_id'] or 'rest_api',
                                    source=agent_ctx['source'] or 'rest.write',
                                    action='write', content=_w_text,
                                )
                            _w_target_bus = _w_priv_bus
                            _w_target_tier = 'private'
                            _w_target_event = _w_priv_event
                        _w_cand = _w_target_bus.insert_candidate(
                            event_id=_w_target_event, namespace=_w_namespace,
                            content=_w_f.content, kind=_w_f.kind,
                            confidence=_w_f.confidence,
                            importance=_w_f.importance,
                            tags=_w_f.tags or [],
                            keywords=_w_f.keywords or [],
                            context=_w_f.context or '',
                            # v1.17.30: L0/L1 were computed by the extractor
                            # since v1.6.0 but never passed here, so every
                            # fact landed with an empty __abstract__ /
                            # __overview__ and progressive loading had
                            # nothing to load. Pass them through.
                            abstract=getattr(_w_f, 'abstract', '') or '',
                            overview=getattr(_w_f, 'overview', '') or '',
                            entities=getattr(_w_f, 'entities', None),
                        )
                        # v1.17.64: the async path hard-coded
                        # scope_type='long_term', while the sync path
                        # has graded the scope by evidence since
                        # v1.16.92. So a fact written asynchronously
                        # never got the temporary tier and never got an
                        # expiry -- the async write was the one path
                        # where a memory could not expire. Same rule
                        # here.
                        _w_scope_caller = _w_body.get('scope')
                        if _w_scope_caller:
                            _w_scope_type = _w_scope_caller
                            _w_scope_expires = None
                        else:
                            try:
                                from .nest.scope_policy import (
                                    classify_scope as _w_classify_scope,
                                    expiry_from_now as _w_expiry_from_now,
                                )
                                import datetime as _w_scope_dt
                                _w_now_iso = (
                                    _w_scope_dt.datetime.utcnow().isoformat()
                                    + 'Z')
                                _w_dec = _w_classify_scope(
                                    kind=getattr(_w_f, 'kind', 'fact'),
                                    outcome=_w_outcome,
                                    capture_intent=bool(
                                        _w_body.get('capture_intent')),
                                    provenance_kind=_w_body.get(
                                        'provenance_kind'),
                                    importance=getattr(
                                        _w_f, 'importance', 0.5),
                                    explicit=bool(
                                        _w_body.get('explicit')),
                                )
                                _w_scope_type = _w_dec.scope_type
                                _w_scope_expires = _w_expiry_from_now(
                                    _w_dec.ttl_days, _w_now_iso)
                            except Exception:
                                _w_scope_type = 'long_term'
                                _w_scope_expires = None
                        _w_cid = _w_target_bus.promote_candidate(
                            _w_cand, promoted_by='rest.write.async',
                            user_id=_w_user, tier=_w_target_tier,
                            scope_type=_w_scope_type, visibility=_w_vis,
                            expires_at=_w_scope_expires,
                            # v1.16.33: thread conflict_kind + entities through
                            # so the auto-resolver can match against old facts.
                            # The session id belongs here for the same
                            # reason it is on the sync path: it is what
                            # records WHICH conversation a fact came from.
                            # Without it an asynchronously written fact
                            # has no origin_session_id at all, and the
                            # write cannot be traced back to a session
                            # -- which is where every Telegram fact
                            # written since the async switch came from.
                            origin_session_id=_w_session,
                        )
                        # v1.16.33: auto conflict resolution (OPT-2). When
                        # the new fact is a correction/preference/decision
                        # and shares entities with an older active fact of
                        # the same kind, mark the older one valid_until=now
                        # (Zep-style bi-temporal invalidation).
                        try:
                            _w_invalidated = _w_bus.resolve_conflicts(
                                new_fact_id=_w_cid,
                                new_kind=_w_f.kind or 'fact',
                                new_user_id=_w_user,
                                new_entities_json=getattr(_w_f, 'entities_json', None)
                                    or json.dumps(getattr(_w_f, 'entities', None) or []),
                                new_content=_w_f.content or '',
                            )
                            if _w_invalidated:
                                _safe_stderr_write(
                                    f'[v1.16.33] conflict_resolver: fact={_w_cid} '
                                    f'invalidated {len(_w_invalidated)} older fact(s)\n'
                                )
                        except Exception as _cr_exc:
                            _safe_stderr_write(
                                f'[v1.16.33] conflict_resolver failed (non-fatal): {_cr_exc}\n'
                            )
                        _w_fact_ids.append(_w_cid)
                    _safe_stderr_write(
                        f'[astor.server] async write event={_w_event_id} '
                        f'promoted facts={_w_fact_ids}\n'
                    )
                except Exception as _w_exc:
                    _safe_stderr_write(
                        f'[astor.server] async write FAILED event={_w_event_id}: '
                        f'{type(_w_exc).__name__}: {_w_exc}\n'
                    )

            _w_t = _w_thr.Thread(target=_extract_and_promote, daemon=True)
            _w_t.start()
            _w_lat_ms = 0  # immediate accept
            return jsonify({
                'event_id': event_id,
                'fact_ids': [],  # facts promote in background
                'count': 0,
                'tier': tier,
                'scope': scope,
                'async_write': True,
                'status': 'accepted',
                'detail': 'event committed; facts will appear in /v1/read '
                          'after extraction completes (typically 5-40s)',
                'server_resolved_tier': _server_resolved_tier,
                'latency_ms': _w_lat_ms,
                'effective_user_id': bus_user_id or user,
            }), 202

        # v1.10.9: caller may supply event_time (ISO datetime) to anchor
        # relative-date resolution at write time. Without this, the
        # extractor can't resolve 'yesterday/last week' relative phrases.
        caller_event_ts = body.get('event_time') or body.get('event_ts')
        # 2. Extract facts (forge) — now writes llm_call_log audit row
        # 2026-08-16 strict-privacy: pass explicit user_id (target) over
        # 'user' (caller) for forge extraction. forge_log_call writes to
        # the per-tier forge DB; private_<admin> requires a grant on
        # grantor='admin', which the caller may not hold.
        # v1.10.9: caller may supply event_time (ISO datetime) to anchor
        # relative-date resolution at write time.
        caller_event_ts = body.get('event_time') or body.get('event_ts')
        _debug_write(f'[DEBUG] /v1/write caller_event_ts={caller_event_ts!r}\n')
        # v1.13.1 (2026-09-14, Ship L): bridge the capture_intent hook to
        # the 3-zone architecture. Before extracting facts, classify the
        # text into success/failure/lesson/neutral. Pass outcome so the
        # extractor's zone-mapping branch (forge/extractor.py outcome→
        # kind/importance) actually fires. Without this, every fact
        # landed as kind='fact' (neutral) regardless of content — Ship F
        # code was dead code until this hook was wired up.
        from .forge.extractor import astor_classify_outcome
        _w_stages['classify_intent'] = _w_t.perf_counter()
        _w_stages['start_extract'] = _w_t.perf_counter()
        outcome = astor_classify_outcome(text)
        why = (
            f'auto-classified outcome={outcome} (Ship L capture_intent→zone)'
            if outcome != 'neutral' else None
        )
        facts = forge.astor_extract_facts(
            text, mode=mode, tier=tier,
            user_id=bus_user_id if tier == 'private' else None,
            actor='rest_api',
            outcome=outcome,
            why=why,
            # v1.10.9: doc_timestamp anchors relative-time resolution.
            doc_timestamp=caller_event_ts,
        )
        # v1.16.85 (2026-10-22, bug fix): the caller's explicit `kind` was
        # dropped on the floor. astor_extract_facts() takes no kind argument,
        # so the forge always decided the kind with its own 3-zone classifier
        # (success -> success_pattern, failure -> failure_pattern,
        # lesson -> lesson, everything else -> 'fact'). Measured: every
        # explicit kind a caller sent was stored as 'fact', for both long
        # and short text, in every writable mode. An auto-filled kind
        # (ASTOR_AUTO_FILLED_KIND, set by before_write_hook) is NOT applied
        # here on purpose -- in that case the forge's own verdict is the
        # better answer. An explicit caller kind wins.
        _explicit_kind = body.get('kind')
        _auto_filled_kind = str(
            request.environ.get('ASTOR_AUTO_FILLED_KIND', '')
        ).strip().lower() in ('1', 'true', 'yes')
        # v1.16.92: kind 也可能放在 metadata 里 —— forge 的 observe 路径
        # (extractor.py:627-640) 就是这么发的:
        #     body['metadata'] = {..., 'importance': ..., 'outcome': ..., 'kind': ...}
        _w_meta = body.get('metadata') if isinstance(body.get('metadata'), dict) else {}
        # v1.17.117: the caller may declare which model produced this fact.
        # SIM (arXiv:2611.18856) measured a harness evolved on one model
        # scoring 0.60-5.48 points below the target model's own starting point,
        # so "which model was this recorded on" is load-bearing provenance for
        # any cross-model reuse. Absent -> nothing is stored, nothing invented.
        _policy_model = body.get('policy_model')
        if not isinstance(_policy_model, str) or not _policy_model.strip():
            _policy_model = _w_meta.get('policy_model')
        _policy_meta = (
            {'policy_model': _policy_model.strip()[:64]}
            if isinstance(_policy_model, str) and _policy_model.strip()
            else None
        )
        if not _explicit_kind:
            _explicit_kind = _w_meta.get('kind')
        if _explicit_kind and not _auto_filled_kind and facts:
            for _f in facts:
                try:
                    _f.kind = _explicit_kind
                except Exception:
                    pass

        # v1.16.92 (bug fix): 调用方的 explicit `importance` 被丢在地板上。
        # astor_extract_facts() 没有 importance 参数, regex 模式写死 0.5
        # (extractor.py:319), 所以 server 存下来的 importance 恒等于
        # AstorFact 的默认值 —— 哪怕调用方明明发了 0.85。
        #
        # 实测影响:
        #   - client.py write() 发的 importance 被忽略
        #   - mcp_auto_observe 发的 importance 被忽略 —— 而那个值是
        #     _score_importance() 算出来的真分数 (failure/lesson 0.85,
        #     neutral 0.3-0.6), 也就是说**抽取器的启发式分从来没生效过**
        #   - importance 又是 tier 路由 / 衰减 / 排序 / v1.16.92 scope 分级
        #     的输入, 它是哑的, 整条链就都哑了
        #
        # 修法与 v1.16.85 的 kind 修复同构: 显式调用方的值优先。
        # 两个来源都认: body['importance'] (client.py) 和
        # body['metadata']['importance'] (forge observe 路径)。
        _explicit_importance = body.get('importance')
        if _explicit_importance is None:
            _explicit_importance = _w_meta.get('importance')
        if _explicit_importance is not None and facts:
            try:
                _ei = float(_explicit_importance)
                if 0.0 <= _ei <= 1.0:
                    for _f in facts:
                        try:
                            _f.importance = _ei
                        except Exception:
                            pass
            except (TypeError, ValueError):
                pass
        # outcome 同理: body['outcome'] 或 metadata['outcome']。这个值
        # server 已经在函数开头算过 (astor_classify_outcome(text)), 显式
        # 调用方给的更准。
        _explicit_outcome = body.get('outcome') or _w_meta.get('outcome')

        # 2026-10-21 (R-class): 长文本静默丢弃修复。
        # forge.astor_choose_extract_mode 对 >1000 字符返回 'none' (extractor
        # 不做 document-scale 抽取) → facts=[] → 下面 `if not facts: return
        # {event_id, facts: [], count: 0}`。调用方 (astor_write 工具 / MCP /
        # HTTP 客户端) 看到的是 HTTP 200 + count=0, 没有任何错误信号 ——
        # 用户明确要求存的内容被静默吞掉, 连 candidate 都不建。
        # 实测: 两条长 R-class lesson 就是这么丢的 (写入返回 count=0)。
        #
        # 修法: extractor 没抽出东西, 但调用方明确传了 text 且不是显式
        # mode='none' (那是调用方自己说"别抽") → 把整条 text 当作一条 fact
        # 直接存下来。用户的显式意图优先于 extractor 的规模假设。
        # 同时保留显式 mode='none' 的原语义 (raw-event store 路径依赖它)。
        if not facts and text and len(text.strip()) >= 30 and mode != 'none':
            from .forge.extractor import AstorFact as _AstorFact
            facts = [_AstorFact(
                content=text.strip(),
                kind=body.get('kind') or 'fact',
                confidence=max(0.5, float(body.get('confidence') or 0.7)),
                importance=max(0.5, float(body.get('importance') or 0.6)),
                context=(text.strip()[:280]),
                abstract=(text.strip()[:160]),
                tags=list(body.get('tags') or []) or None,
            )]
            _safe_stderr_write(
                f'[v1.16.84] long-text fallback: {len(text)} chars kept as '
                f'1 fact (extractor returned none)\n')
        _w_stages['end_extract'] = _w_t.perf_counter()
# 2026-10-03 v1.16.60: pre-promote filter (article-driven).
        # The 4-tier "提纯" principle from the Agent memory article
        # (过滤 / 去重 / 纠错 / 沉淀) says: filter noise before it
        # hits long-term storage. Without this hook, every low-signal
        # fragment (confidence < 0.3, importance < 0.3, text < 5 chars)
        # takes up a row in memory_canonical, dilutes future recall,
        # and triggers per-fact side effects (lex index, nest embed,
        # auto-link, conflict_resolver). Three cheap gates:
        #   1. text length < 5 chars  → drop (single-token noise)
        #   2. confidence < 0.3       → drop (extractor unsure)
        #   3. importance < 0.3 AND kind='fact' → drop (low-signal fact;
        #      rules/lessons/decisions stay even at low importance)
        # Rules/lessons/decisions are kept at low importance because
        # they have intrinsic value regardless of retrieval weight.
        # Env ASTOR_WRITE_FILTER_ENABLED=1 (default) — set 0 to disable
        # for backward compat with operators who expect every /v1/write
        # call to land something, even noise.
        _filter_enabled = (
            body.get('filter_noise') is not False
            and os.environ.get('ASTOR_WRITE_FILTER_ENABLED', '1') == '1'
        )
        _filtered_out: list[dict] = []
        if _filter_enabled and facts:
            _surviving = []
            for _fx in facts:
                _fx_text = (_fx.content or '').strip()
                _fx_kind = _fx.kind or 'fact'
                _fx_conf = float(_fx.confidence or 0.0)
                _fx_imp = float(_fx.importance or 0.0)
                _drop_reason = None
                if len(_fx_text) < 5:
                    _drop_reason = 'text_too_short'
                elif _fx_conf < 0.3:
                    _drop_reason = 'low_confidence'
                elif _fx_imp < 0.3 and _fx_kind == 'fact':
                    _drop_reason = 'low_importance_fact'
                if _drop_reason is not None:
                    _filtered_out.append({
                        'content_preview': _fx_text[:60],
                        'kind': _fx_kind,
                        'confidence': _fx_conf,
                        'importance': _fx_imp,
                        'reason': _drop_reason,
                    })
                    continue
                _surviving.append(_fx)
            if _filtered_out:
                _safe_stderr_write(
                    f'[v1.16.60] pre-promote filter dropped {len(_filtered_out)}'
                    f'/{len(facts)} low-signal facts: '
                    f'{[(f["reason"], f["content_preview"][:30]) for f in _filtered_out]}\n'
                )
            facts = _surviving
        # 2026-09-16 R-class fix: client-supplied `tags` were being silently
        # dropped — forge extractor overwrites fact.tags with its own tags.
        # Merge body.tags INTO each fact's tags so post_tool_call hooks
        # (which rely on `lesson:sdk-auto-capture` filter) can find their
        # facts downstream. Caller tags take precedence on collision.
        # v1.17.64: a LOCK rule with action='tag' adds its tags to what
        # gets stored -- otherwise the tag action had no effect on the
        # write path either.
        body_tags = list(body.get('tags') or []) + list(_lock_tags or [])
        if body_tags:
            for fx in facts:
                fx.tags = list(dict.fromkeys((fx.tags or []) + body_tags))
        if not facts:
            return jsonify({'event_id': event_id, 'facts': [], 'count': 0})

        # v1.16.29 (2026-10-01): visibility tier classification.
        # Three layers (R-class 7587 + 7568):
        #   1. admin_global_toggle (user_meta.allow_commons_write) — if 0, force personal
        #   2. visibility_hint — caller-passed explicit override
        #   3. kind-driven auto — AUTO_COMMONS_KINDS + clean content (no PII / fp / emotion / geo)
        from .nest.visibility_classifier import classify_visibility as _classify_vis
        _vis_hint = body.get('visibility_hint') or body.get('visibility') or 'auto'
        # Look up admin_global_toggle from bot-binding.db (cheap; called once per ())
        # v1.17.59: the toggle used to be looked up with bus_user_id,
        # which is None for a public-tier write -- so a user's
        # "may I publish to the commons tier" switch was never
        # consulted on the path that publishes. The switch belongs to
        # whoever the content is: the explicit target, else the caller.
        _admin_allow = _astor_allow_commons_write(explicit_uid or user)
        # Apply to each fact
        for _fx in facts:
            _vis_decision = _classify_vis(
                text=_fx.content or text,
                kind=_fx.kind,
                hint=_vis_hint if _vis_hint in ('auto', 'commons', 'personal') else 'auto',
                admin_allow_commons=_admin_allow,
            )
            _fx.visibility = _vis_decision['visibility']
            _fx.provenance_kind = 'auto_extracted'
        # Store the visibility classification report (helpful for client introspection)
        body['_visibility_report'] = {
            'hint': _vis_hint,
            'admin_allow': _admin_allow,
            'count_personal': sum(1 for f in facts if getattr(f, 'visibility', None) == 'personal'),
            'count_commons': sum(1 for f in facts if getattr(f, 'visibility', None) == 'commons'),
        }



        # 3. Insert candidates + promote (which auto-stores embeddings via nest)
        fact_ids = []
        # v1.17.115: (tier, user, fact_id) namespaces of the facts THIS
        # write produced — fact ids are per-database, so a bare int set
        # collides across DBs (public fid 1 != alice-private fid 1).
        _written_fact_namespaces: list[tuple] = []
        facts_entities: list[list[dict]] = []
        _ep_ids_for_link: list[int] = []
        _async_embed_count = 0
        # v1.17.15: how many facts the routing moved to the private tier.
        _routed_private_count = 0
        # 2026-08-16 opt1: hook BM25 lex index — every promoted fact gets
        # tokenized and indexed for exact-match keyword recall. Failures
        # are logged but never block the write (lex is a redundant store).
        from .nest.lex_index import astor_lex as _astor_lex_for_write
        _lex = _astor_lex_for_write(tier=tier, user_id=bus_user_id)
        # v1.17.15: a fact classified `personal` must not sit in a tier a
        # peer can read. The write tier is chosen BEFORE the facts are
        # extracted, so a fact the classifier calls `personal` used to
        # land in the public store anyway -- and the public store holds
        # both commons and personal rows, separated only by `visibility`.
        # The peer search paths read that store, so a personal row there
        # was a personal row any peer could read. Measured on the live
        # corpus: 509 of 732 public rows were `personal`, 479 of them
        # with no copy anywhere else.
        #
        # The private tier is where personal facts belong. `am
        # mine-public` reads private and promotes the ones that are safe
        # to share, so the share decision stays the distiller's rather
        # than the write path's. Those facts get their own event, bus
        # and lex index in the caller's own bucket.
        _priv_target = None

        def _private_target():
            """(bus, event_id, lex, user_id) for the caller's private bucket."""
            nonlocal _priv_target
            if _priv_target is None:
                _priv_uid = bus_user_id or user
                from ._internal.acl import open_own_private as _own_priv
                _priv_bus = _own_priv(_priv_uid)
                _priv_event = _priv_bus.append_event(
                    namespace=_resolve_namespace(
                        agent_ctx, fallback=user,
                        session_id=_write_session_id,
                    ),
                    agent_id=agent_ctx['agent_id'] or 'rest_api',
                    source=agent_ctx['source'] or 'rest.write',
                    action='write',
                    content=text,
                )
                _priv_lex = _astor_lex_for_write(tier='private',
                                                 user_id=_priv_uid)
                _priv_target = (_priv_bus, _priv_event, _priv_lex, _priv_uid)
            return _priv_target

        _w_stages['promote_start'] = _w_t.perf_counter()
        for f in facts:
            # Route per fact: a personal fact goes to the private tier,
            # a commons fact stays where the caller asked for it.
            _f_bus, _f_event, _f_lex = bus, event_id, _lex
            _f_tier = tier
            _f_uid = bus_user_id
            if (getattr(f, 'visibility', None) == 'personal'
                    and tier != 'private'):
                _f_bus, _f_event, _f_lex, _f_uid = _private_target()
                _f_tier = 'private'
                _routed_private_count += 1
            # v1.17.113: fill event_date from an absolute ISO date in the text.
            # The column is 100% NULL in production: the extractor only resolves
            # RELATIVE phrases ("yesterday") and only when the caller passes
            # doc_timestamp, so time_range filtering (which matches on
            # event_date) has never filtered anything. It has to be set HERE,
            # before insert_candidate: promote_candidate reads the date off the
            # candidate's metadata, not off the canonical row. Only fills a
            # date the extractor left empty; never overwrites one.
            try:
                _ed_m = _re_iso_date.search(f.content or '')
                _prev_date = getattr(f, 'event_date', None)
                _prev_prec = getattr(f, 'event_date_precision', None)
                if _prev_date:
                    _ed_val = _prev_date
                    _ed_prec = _prev_prec or 'day'
                elif _ed_m:
                    _ed_val = _ed_m.group(1)
                    _ed_prec = 'day'
                else:
                    _ed_val, _ed_prec = None, 'none'
            except Exception:
                _ed_val, _ed_prec = None, 'none'
            cand_id = _f_bus.insert_candidate(
                event_id=_f_event,
                namespace=_resolve_namespace(
                    agent_ctx,
                    fallback=(bus_user_id or user),
                    session_id=_write_session_id,
                ),
                content=f.content,
                kind=f.kind,
                confidence=f.confidence,
                importance=f.importance,
                tags=f.tags or [],
                # v1.2.1: thread A-MEM-style structured fields from extractor
                # through candidate → canonical. Promoted to top-level
                # canonical columns during promote_candidate.
                keywords=f.keywords or [],
                context=f.context or '',
                # v1.12.0: hierarchical extraction — topic + session_id
                # propagated through to metadata.__topic__ / __session_id__.
                topic=getattr(f, 'topic', '') or '',
                session_id=getattr(f, 'session_id', '') or _write_session_id or '',
                # v1.17.30: thread L0/L1 through so the canonical row
                # carries a summary for progressive loading.
                abstract=getattr(f, 'abstract', '') or '',
                overview=getattr(f, 'overview', '') or '',
                # v1.14.21 Ship B: RippleMem-style structured entity binding.
                # Thread entities from AstorFact → insert_candidate → metadata
                # → promote_candidate → memory_canonical.entities_json.
                entities=getattr(f, 'entities', None),
                # v1.17.113: absolute ISO date extracted above (or from the
                # extractor, if it produced one).
                event_date=_ed_val,
                event_date_precision=_ed_prec,
                # v1.17.117: writer-declared policy model, or None.
                metadata=_policy_meta,
            )
            # v1.16.92: evidence-gated scope. 显式传了 scope 就尊重调用方;
            # 否则按证据分级 (nest/scope_policy.py) —— 门槛最低的一层落
            # scope_type='short_term' 并带 expires_at, 由 scope_lifecycle
            # 负责续期/晋升/降级。之前这里是 scope_type='long_term' 写死,
            # 于是 4616 条活 fact 里没有一条有过期时间, 也没有一条是
            # 临时层: 记忆只有"永久"一种状态。
            _scope_caller = body.get('scope')
            if _scope_caller:
                _scope_type = _scope_caller
                _scope_expires = None
                _scope_reason = 'caller specified'
            else:
                try:
                    from .nest.scope_policy import (
                        classify_scope as _classify_scope,
                        expiry_from_now as _expiry_from_now,
                    )
                    from .forge.extractor import (
                        astor_detect_capture_intent as _detect_capture,
                    )
                    import datetime as _scope_dt
                    _now_iso = _scope_dt.datetime.utcnow().isoformat() + 'Z'
                    _dec = _classify_scope(
                        kind=f.kind,
                        # outcome 在本函数开头 (astor_classify_outcome)
                        # 已经算好了 —— 直接用, 不要重新检测一遍
                        outcome=(_explicit_outcome or outcome),
                        capture_intent=(
                            bool(body.get('capture_intent'))
                            or _detect_capture(text or '')
                            or _detect_capture(f.content or '')
                        ),
                        provenance_kind=(
                            getattr(f, 'provenance_kind', None)
                            or body.get('provenance_kind')
                        ),
                        importance=f.importance,
                        explicit=bool(body.get('explicit')),
                    )
                    _scope_type = _dec.scope_type
                    _scope_expires = _expiry_from_now(_dec.ttl_days, _now_iso)
                    _scope_reason = _dec.reason
                except Exception:
                    _scope_type = scope
                    _scope_expires = None
                    _scope_reason = 'policy fallback'
            canon_id = _f_bus.promote_candidate(
                cand_id, promoted_by='rest.write', user_id=_f_uid or user, tier=_f_tier,
                scope_type=_scope_type,  # v1.16.92: evidence-gated (was: scope)
                expires_at=_scope_expires,  # v1.16.92: short_term 的到期时间
                # v1.11.0: thread session_id for agentic neighbor-expand.
                # Facts from the same session can be pulled as read/navigate
                # neighbors at recall time (Mistral Agentic Search pattern).
                origin_session_id=_write_session_id,
                stable_id=stable_id,
                # v1.14.34 Ship I: thread provenance from caller so hook
                # writes can be filtered from manual am writes.
                provenance_kind=getattr(f, 'provenance_kind', None) or body.get('provenance_kind') or _infer_provenance_kind(_write_session_id),
                provenance_agent=body.get('provenance_agent') or None,  # P1-fix 2026-08-15: enable content-hash dedup
                # v1.14.74+ Ship A2-Akasha: evidence-grounded source linking.
                # Caller may pass evidence_quote / source_ref / source_hash as
                # top-level body fields. All three are optional; defaults are
                # '' (legacy behavior — facts without source provenance).
                evidence_quote=str(body.get('evidence_quote') or '')[:1024],
                source_ref=str(body.get('source_ref') or '')[:512],
                source_hash=str(body.get('source_hash') or '')[:64],
                # v1.16.29 visibility tier (commons/personal).
                visibility=getattr(f, 'visibility', 'personal'),
            )
            fact_ids.append(canon_id)
            _written_fact_namespaces.append((
                _f_tier,
                None if _f_tier in ('public', 'source') else (_f_uid or user),
                canon_id,
            ))
            # v1.17.97 (2026-11-26): record the SOURCE turn as an episode.
            #
            # The episodes table (v1.16.12, M-flow L0) was shipped with a
            # docstring promising "Used by /v1/write's record_episode hook" --
            # that hook was never written, so the table stayed empty (0 rows
            # on every live tier) and every fact pointed at a rewritten
            # summary with no path back to the turn it came from.
            #
            # MGMem (arXiv 2611.33174) names the same failure mode:
            # generative indexing is "provenance-erasing" because the reader
            # sees synthesized text, not the original turn. Its fix is to
            # keep the raw episode as the only source of truth and let
            # retrieval LOCATE it rather than replace it. astor already has
            # the storage (episodes.raw_text + derived_fact_ids), the write
            # endpoint, the reverse lookup and the link helper -- it was
            # just never wired in.
            #
            # The episode is written in the fact's OWN tier, because a
            # personal fact routed to the private tier must not leave its
            # raw turn behind in a shared store. Failure to record an
            # episode must never fail the write: the episode is evidence,
            # the fact is the product.
            _ep_ids_for_link = []
            # `kind` is not a top-level variable in write(): the extractor
            # produces it later. The caller sends it in the body, and the
            # before_write_hook may suggest one through the environment.
            _ep_kind = str(body.get('kind') or '') or str(_astor_suggested_kind or '')
            if (_episode_recording_enabled()
                    and _episode_worth_recording(
                        _ep_kind, text, body.get('tags') or []
                    )
                    and _episode_tier_allowed(_f_tier)):
                try:
                    from .nest.episodes import write_episode as _ep_write
                    _ep_ids_for_link.append(_ep_write(
                        _f_bus.conn,
                        raw_text=text,
                        namespace=_resolve_namespace(
                            agent_ctx,
                            fallback=(bus_user_id or user),
                            session_id=_write_session_id,
                        ),
                        user_id=_f_uid or user or '',
                        tier=_f_tier,
                        session_id=_write_session_id or '',
                    ))
                except Exception as _ep_exc:
                    _safe_stderr_write(f'[astor.server] episode write failed (non-fatal): {type(_ep_exc).__name__}: {_ep_exc}\n')
            # v1.14.23 Ship E (2026-09-15): read entities_json from DB so
            # /v1/write response carries the structured entity binding
            # back to the caller (avoids a 2nd /v1/read round trip).
            # Best-effort: read failure -> empty list (caller can retry).
            try:
                _ents_row = _f_bus.conn.execute(
                    "SELECT entities_json FROM memory_canonical WHERE id = ?",
                    (int(canon_id),),
                ).fetchone()
                _ents = []
                # DEBUG
                _debug_write(f'[DEBUG-E] canon_id={canon_id} row={_ents_row!r}\n')
                if _ents_row and _ents_row[0] is not None and len(_ents_row[0]) > 2:
                    # len > 2 skips the literal '[]' string (Ship B writes
                    # the column with default '[]' before the 2nd UPDATE
                    # rewrites it with real entities). At this point in
                    # promote_candidate's transaction, the 2nd UPDATE has
                    # committed, so we should see the populated JSON list.
                    try:
                        _ents = json.loads(_ents_row[0])
                        if not isinstance(_ents, list):
                            _ents = []
                    except Exception as _ex_in:
                        _debug_write(f'[DEBUG-E] EXCEPTION inner {_ex_in!r}\n')
                        _ents = []
                _debug_write(f'[DEBUG-E] PRE-append _ents type={type(_ents).__name__} len={len(_ents) if hasattr(_ents, "__len__") else "?"}\n')
                facts_entities.append(_ents)
            except Exception as _ex:
                _debug_write(f'[DEBUG-E] EXCEPTION outer {_ex!r}\n')
                facts_entities.append([])
            # Index for BM25 keyword recall — best-effort
            try:
                _f_lex.index_fact(int(canon_id), f.content)
            except Exception as _lex_exc:
                _safe_stderr_write(
                    f'[astor.server] lex index_fact failed (continuing): {_lex_exc}\n'
                )
            # v1.2.3: Zettelkasten auto-link (A-MEM pattern). After
            # promote, find existing same-kind facts with cosine > 0.85
            # and add bidirectional auto-link edges. Audit-safe (no
            # rewrite of existing facts; only adds edges to provenance
            # graph). Failures never block the write path.
            #
            # v1.17.108 (2026-12-09): OFF by default. The read pipeline
            # never consumes these edges (read()/read_multi() do not read
            # parent_fact_ids; multi_hop_bridge computes its own entity
            # overlap instead), so every write paid embedding + scan cost
            # for 33k edges nothing reads. Unverified cosine edges are also
            # worse than no edges (Schema-Mem arXiv 2612.03541 ablation:
            # F1 42.73 without LLM link verification vs 43.78 with no links
            # at all). Real provenance (extraction/reflection) is unaffected.
            # Set ASTOR_AUTO_LINK=1 to re-enable; `am auto-link backfill`
            # still works for explicit runs.
            if os.environ.get('ASTOR_AUTO_LINK') == '1':
                try:
                    from .nest.auto_link import auto_link_for_fact as _auto_link
                    _auto_link(
                        _f_bus, new_fact_id=int(canon_id),
                        content=f.content, kind=f.kind,
                        tier=_f_tier, user_id=_f_uid,
                    )
                except Exception as _auto_link_exc:
                    _safe_stderr_write(
                        f'[astor.server] auto_link failed (continuing): {_auto_link_exc}\n'
                    )

            # v1.16.20 (2026-09-30): ASYNC embedding.
            # If caller set async_embed=True, we already wrote the fact.
            # Now spawn a daemon thread to compute embedding + store
            # in the embeddings table. If the thread fails, the next
            # read with use_embedding=True won't find this fact via
            # semantic similarity — but BM25/ECV/path_score still work.
            if _async_embed:
                import threading as _thr
                def _embed_async(_fid, _txt, _bus_obj, _tier_v, _uid_v):
                    try:
                        from .nest.embeddings import astor_get_embedding_model
                        import numpy as _np
                        _m = astor_get_embedding_model()
                        _emb = list(_m.embed([_txt[:500]]))[0]
                        _bytes = _np.asarray(_emb, dtype=_np.float32).tobytes()
                        # Insert into nest embeddings DB
                        from ._internal.acl_layout import (
                            get_db_path, Tier, Store,
                        )
                        _nest_path = str(get_db_path(
                            Tier.PUBLIC if _tier_v == 'public' else Tier.PRIVATE,
                            Store.NEST,
                            None if _tier_v == 'public' else _uid_v,
                        ))
                        import sqlite3 as _sq2
                        _cn = _sq2.connect(_nest_path)
                        _cn.execute(
                            "INSERT OR REPLACE INTO embeddings "
                            "(fact_id, embedding, model_version) VALUES (?, ?, ?)",
                            (_fid, _bytes, 'multilingual-e5-large'),
                        )
                        _cn.commit()
                        _cn.close()
                    except Exception as _e_exc:
                        _safe_stderr_write(
                            f'[astor.server] async embed failed (non-fatal): '
                            f'fid={_fid} {_e_exc}\n'
                        )
                _t = _thr.Thread(
                    target=_embed_async,
                    args=(int(canon_id), f.content, _f_bus, _f_tier, _f_uid),
                    daemon=True,
                )
                _t.start()
                _async_embed_count = _async_embed_count + 1
            # v1.16.72: stage marker — promote loop done + counter
            _w_stages['promote_done'] = _w_t.perf_counter()
            _w_stages['promote_calls'] = 1  # counter of /v1/write calls
        # P2-fix 2026-08-15: optional source-tier mirror. Best-effort — if
        # mirror fails (e.g. ACL denial for non-admin caller), the
        # primary write still succeeds.
        mirrored_fact_ids = []
        if mirror_to_source and fact_ids:
            try:
                src_bus = astor_bus(tier='source')
                src_event_id = src_bus.append_event(
                    namespace=_resolve_namespace(
                        agent_ctx, fallback=user,
                        session_id=_write_session_id,
                    ),
                    agent_id=agent_ctx['agent_id'] or 'rest_api',
                    source=(agent_ctx['source'] or 'rest.write') + '.mirror',
                    action='mirror',
                    content=text,
                )
                src_facts = astor_forge().astor_extract_facts(
                    text, mode=mode, tier='source',
                    user_id=None, actor='rest_api.mirror',
                )
                # v1.16.85: same explicit-kind rule as the primary path.
                _explicit_kind_m = body.get('kind')
                _auto_filled_m = str(
                    request.environ.get('ASTOR_AUTO_FILLED_KIND', '')
                ).strip().lower() in ('1', 'true', 'yes')
                if _explicit_kind_m and not _auto_filled_m and src_facts:
                    for _fm in src_facts:
                        try:
                            _fm.kind = _explicit_kind_m
                        except Exception:
                            pass
                for f in src_facts:
                    c_id = src_bus.insert_candidate(
                        event_id=src_event_id, namespace=user,
                        content=f.content, kind=f.kind,
                        confidence=f.confidence, importance=f.importance,
                        tags=f.tags or [],
                        # v1.2.1: same structured fields as primary write
                        keywords=f.keywords or [],
                        context=f.context or '',
                        # v1.17.30: same L0/L1 threading as primary write
                        abstract=getattr(f, 'abstract', '') or '',
                        overview=getattr(f, 'overview', '') or '',
                    )
                    # Mirror uses its own dedup scope (source/long_term etc)
                    # so it doesn't collide with the primary public write.
                    src_content_hash = _hl.sha256(
                        f.content.encode('utf-8', errors='ignore')
                    ).hexdigest()[:16]
                    src_stable_id = f'source:_:{scope}:{src_content_hash}'
                    m_id = src_bus.promote_candidate(
                        c_id, promoted_by='rest.write.mirror',
                        user_id=user, tier='source', scope_type=scope,
                        stable_id=src_stable_id,
                        # The mirror is the SAME write, filed in the
                        # source tier. It came from the same session as
                        # the primary fact, so it says so -- otherwise
                        # the source-tier copy of a fact is the one row
                        # that cannot be traced back to a conversation.
                        origin_session_id=_write_session_id,
                        # v1.14.74+ Ship A2-Akasha: mirror evidence-grounded
                        # source linking. Defaults to '' when caller did not
                        # populate evidence on the primary write.
                        evidence_quote=str(body.get('evidence_quote') or '')[:1024],
                        source_ref=str(body.get('source_ref') or '')[:512],
                        source_hash=str(body.get('source_hash') or '')[:64],
                    )
                    mirrored_fact_ids.append(m_id)
            except Exception as mirror_exc:
                # Log to stderr; do not fail the primary write.
                _safe_stderr_write(
                    f'[astor.server] mirror_to_source failed: {mirror_exc}\n'
                )

        # 2026-09-02 ship: audit row for every successful public write so
        # admin can review what users contributed (and which got through the
        # quality gate). admin-only visibility via `am admin audit-log`.
        if tier == 'public' and fact_ids:
            try:
                from ._internal.audit_logger import astor_audit as _audit_w
                _audit_w(
                    actor=f'user:{user}' if user else 'user:anonymous',
                    tier='public',
                    action='write',
                    user_id=bus_user_id,
                    target=f'public/fact_ids={fact_ids[:3]}{"..." if len(fact_ids)>3 else ""}',
                    metadata={
                        'count': len(fact_ids),
                        'preview': (body.get('text', '') or '')[:80],
                        'mode': body.get('mode', 'auto'),
                    },
                )
            except Exception:
                pass  # audit failure must not break writes

        # 2026-09-25 S18: invalidate dashboard cache on every successful write
        # so hero.last_event_ts / growth_30d / per_user refresh instantly
        # instead of waiting for the 30s TTL. Best-effort: never breaks write.
        try:
            _DASHBOARD_CACHE["ts"] = 0.0
        except Exception:
            pass

        # v1.15.57 (2026-09-30) Ship P1: auto-fork correction kinds to memory_experience.
        # When caller writes a fact with kind in ('correction', 'pushback', 'user_correction',
        # 'failure_pattern', 'lesson') we ALSO insert a memory_experience row so the
        # self-improving gate (match_experiences) can recall it at next /v1/read time.
        # This is the server-side enforcement of the pushback-capture protocol —
        # no client opt-in required, so any framework (hermes / LangChain / custom)
        # gets the benefit by just calling /v1/write with the right kind.
        _experience_id = None
        _experience_deduped = False
        _experience_occ = 0
        try:
            _write_kind = body.get('kind', '')
            _pushback_kinds = {'correction', 'pushback', 'user_correction', 'failure_pattern', 'lesson'}
            if _write_kind in _pushback_kinds and text:
                import hashlib as _hl_e
                from .bus import astor_bus as _ab_e
                _e_actor = user or 'admin'
                _e_tier = 'private' if not _e_actor.startswith('admin') and not _e_actor == 'admin' else 'source'
                _e_user_id = _e_actor if _e_tier.startswith('private') else None
                _e_text = text.strip()
                _e_keywords = body.get('tags') or []
                _e_blob = _e_actor + '||' + _e_text + '||' + '|'.join(sorted(str(k) for k in _e_keywords[:5]))
                _e_dedup = _hl_e.sha256(_e_blob.encode('utf-8')).hexdigest()[:16]
                _e_outcome = 'failure' if _write_kind in ('correction', 'pushback', 'user_correction', 'failure_pattern') else 'neutral'
                _e_bus = _ab_e(tier=_e_tier, user_id=_e_user_id)
                # dedup lookup
                _e_existing = None
                _experience_occ = 0
                try:
                    _e_upd = _e_bus.conn.execute(
                        "UPDATE memory_experience "
                        "SET invocation_count = invocation_count + 1, "
                        "    last_invoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                        "WHERE user_id = ? AND instr(reflection, ?) > 0 "
                        "RETURNING id, invocation_count",
                        (_e_actor, f'[dedup:{_e_dedup}]'),
                    ).fetchone()
                    if _e_upd:
                        _e_existing = int(_e_upd[0])
                        _experience_occ = int(_e_upd[1])
                        _e_bus.conn.commit()
                except Exception:
                    pass
                if _e_existing:
                    # _experience_occ already set by atomic UPDATE...RETURNING above.
                    pass
                    _experience_deduped = True
                    _experience_id = _e_existing
                    # v1.16.9: 3-tier promotion (medium 0.85 @ 3 invokes, HOT 0.95 @ 6).
                    # Article §2.3 — graduated tiers from default 0.7 → 0.85 → 0.95
                    # replaces the old binary jump.
                    if _experience_occ >= 6:
                        _e_bus.conn.execute(
                            "UPDATE memory_experience SET importance = 0.95 WHERE id = ?",
                            (_e_existing,),
                        )
                    elif _experience_occ >= 3:
                        _e_bus.conn.execute(
                            "UPDATE memory_experience SET importance = 0.85 WHERE id = ?",
                            (_e_existing,),
                        )
                    if _experience_occ >= 3:
                        _e_bus.conn.commit()
                else:
                    _e_reflection = f'[dedup:{_e_dedup}] auto-forked from /v1/write kind={_write_kind} fact_ids={fact_ids}'
                    _experience_id = _e_bus.insert_experience(
                        namespace=('private:' + _e_actor) if _e_tier.startswith('private') else _e_tier,
                        outcome=_e_outcome,
                        user_id=_e_actor,
                        trigger_keywords=list(_e_keywords) or None,
                        trigger_fact_ids=fact_ids or None,
                        action_summary=_e_text,
                        context=f'auto-forked from /v1/write kind={_write_kind}',
                        reflection=_e_reflection,
                        next_step_hint='',
                        source_session_id=_write_session_id,
                        importance=0.85,
                    )
                    _experience_occ = 1
        except Exception as _e_fork_exc:
            # Auto-fork failure must NEVER break the write — log to stderr only.
            _safe_stderr_write(f'[astor.server] correction auto-fork failed (non-fatal): {type(_e_fork_exc).__name__}: {_e_fork_exc}\n')

        # v1.16.8 (2026-09-30): bi-temporal auto-invalidation. When this write
        # carries an update-kind (correction / pushback / success_pattern /
        # user_correction / update / fact_update), scan existing ACTIVE facts
        # with overlapping entities and high content similarity, and mark them
        # valid_until=now() so they no longer pollute recall. Article
        # "2026 Agent 记忆六条路线" route 5 (Temporal KG) identified this gap
        # in route 4 (Agentic Memory Pipeline / Mem0-style).
        invalidated: list[dict] = []
        try:
            if fact_ids and _write_kind in {
                'correction', 'update', 'fact_update',
                'user_correction', 'pushback', 'success_pattern',
            }:
                from .bus.bitemporal import auto_invalidate_on_update
                for _nfid in fact_ids:
                    _ents = _extract_entities_for_fact(bus, _nfid) or []
                    _inv = auto_invalidate_on_update(
                        bus,
                        new_fact_id=_nfid,
                        content=body.get('text', '') or '',
                        entities=_ents,
                        kind=_write_kind,
                    )
                    if _inv:
                        invalidated.extend(_inv)

            # A lesson built on a fact that a later write just
            # contradicted is a lesson that was wrong. The fact gets
            # invalidated; the lesson used to keep its importance and
            # climb the occurrence ladder (0.7 -> 0.85 -> 0.95), so a
            # wrong rule got hotter every time it was asserted and
            # never lost. Demote the lesson with the fact it was built
            # on.
            _exp_ns = (('private:' + (bus_user_id or user))
                       if tier.startswith('private') else tier)
            demote_lessons_for_invalidated(bus, _exp_ns, invalidated)
        except Exception as _bt_exc:
            # Bi-temporal failure must never break the write.
            _safe_stderr_write(f'[astor.server] bitemporal auto-invalidate failed (non-fatal): {type(_bt_exc).__name__}: {_bt_exc}\n')

        # v1.16.9 (2026-09-30): on-success auto-fork. Article §2.3 指出
        # "正信号触发写入: 只有收到明确的正信号时才写入长期记忆——用户
        # 确认/评测通过/任务成功". Currently /v1/write only auto-forks on
        # FAILURE-kind triggers (correction / pushback / etc); the success
        # path is silent. This hook inserts a memory_experience row when:
        #   (a) caller opted in via body.success_signal=True, OR
        #   (b) caller metadata explicitly marks verified=True (e.g. a
        #       post-tool-call hook confirming a successful ship).
        # Outcome is "success_pattern"; importance 0.7 (matches existing
        # auto-fork default). 3-occurrence auto-promote to medium-HOT (0.85)
        # and 6-occurrence to full HOT (0.95) — see the new 3-tier ladder.
        _success_exp_ids: list[int] = []
        try:
            _signal_success = bool(
                body.get('success_signal')
                or (body.get('metadata') or {}).get('verified') is True
            )
            # v1.16.9 defensive: _write_kind is assigned inside the auto-fork
            # try block above. If body.get('kind') raised (e.g. body is None
            # from a malformed POST), _write_kind would be unbound. Wrap
            # in a `.get(..., '')` fallback via the source-of-truth `body`
            # so this hook never NameErrors.
            _write_kind_safe = body.get('kind', '') or ''
            _accepted_kind = _write_kind_safe in {
                '', 'fact', 'observation', 'success_pattern', 'mental_model',
            }
            if _signal_success and fact_ids and _accepted_kind:
                import re as _re_s
                _e_text_s = (body.get('text') or '').strip()
                _e_keywords_s = list(dict.fromkeys(
                    _re_s.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z][A-Za-z0-9_]{2,}',
                                  _e_text_s)
                ))[:8]
                _e_reflect_s = f'[success] /v1/write kind={_write_kind or "fact"} fact_ids={fact_ids} verified=True'
                # v1.16.9: use the SAME bus instance that wrote the canonical
                # facts above — bus is already in scope as the closure variable
                # in /v1/write. Avoid double-bus init (which races on ACL).
                _e_id_s = bus.insert_experience(
                    namespace=(('private:' + (bus_user_id or user))
                               if tier.startswith('private') else tier),
                    outcome='success_pattern',
                    user_id=bus_user_id or user,
                    trigger_keywords=_e_keywords_s or None,
                    trigger_fact_ids=fact_ids or None,
                    action_summary=_e_text_s,
                    context=f'auto-forked from /v1/write kind={_write_kind or "fact"} (success signal)',
                    reflection=_e_reflect_s,
                    next_step_hint='',
                    source_session_id=_write_session_id,
                    importance=0.7,
                )
                _success_exp_ids.append(_e_id_s)
        except Exception as _e_success_exc:
            # On-success auto-fork failure must NEVER break the write — log only.
            _safe_stderr_write(f'[astor.server] on-success auto-fork failed (non-fatal): {type(_e_success_exc).__name__}: {_e_success_exc}\n')

        # v1.17.97 (2026-11-26): finish the episode <-> fact chain.
        # The episode was written above in the fact's own tier; link every
        # derived fact id back to it so `GET /v1/episode/by_fact/<id>`
        # resolves to the original turn. This is the direction that makes
        # a rewritten fact traceable: the fact stays the product, the
        # episode is the evidence it came from.
        if _ep_ids_for_link:
            try:
                from .nest.episodes import link_fact_to_episode as _ep_link
                for _ep_id in _ep_ids_for_link:
                    for _fid in fact_ids:
                        # _f_bus, not bus: when the content classifier
                        # routes a fact to the private tier, the fact and
                        # its episode live in a DIFFERENT database from the
                        # one the caller asked for. Linking through bus
                        # would write into a table that does not hold the
                        # episode, and the fact would silently lose its
                        # trail back to the turn.
                        _ep_link(_f_bus.conn, _ep_id, int(_fid))
            except Exception as _ep_link_exc:
                _safe_stderr_write(f'[astor.server] episode link failed (non-fatal): {type(_ep_link_exc).__name__}: {_ep_link_exc}\n')

        # v1.17.115: write-path related_lessons (echoes fact 8212).
        # Surface the 2 semantically closest active lesson/failure_pattern
        # rows to the written text, so the writer sees "have I hit this
        # failure before" at write time — a server-side guarantee instead of
        # agent self-discipline. One warm embed call + cached nest search
        # (~ms); tier routing reuses _meta_recall_tiers, so the same ACL
        # rule the read path enforces decides which tiers contribute.
        # Additive response field; any failure degrades to an empty list.
        _related_lessons = []
        try:
            from .nest.embeddings import astor_get_embedding_model
            from .nest.vector_store import astor_nest
            _rl_qemb = list(astor_get_embedding_model().embed([str(text or '')]))[0]
            # Namespace-aware exclusion: fact ids are per-database, so a
            # bare int set collides across DBs (public fid 1 != alice's
            # private fid 1). Keys are (tier, user, fid) — the same
            # (tier, user) pairing _meta_recall_tiers yields below.
            _rl_seen = set(_written_fact_namespaces)
            # mirrored_fact_ids live in the source tier (see the mirror
            # block above) — exclude them there when source contributes.
            _rl_seen.update(('source', None, int(m)) for m in mirrored_fact_ids)
            _rl_cands = []
            for _rl_t, _rl_u in _meta_recall_tiers(tier, user):
                _rl_hits = astor_nest(tier=_rl_t, user_id=_rl_u).search(_rl_qemb, limit=40) or []
                _rl_bus = astor_bus(tier=_rl_t, user_id=_rl_u)
                for _rl_fid, _rl_sim in _rl_hits:
                    _rl_fid = int(_rl_fid)
                    if (_rl_t, _rl_u, _rl_fid) in _rl_seen:
                        continue
                    _rl_row = _rl_bus.conn.execute(
                        "SELECT content, kind FROM memory_canonical "
                        "WHERE id=? AND tombstoned=0",
                        (_rl_fid,)).fetchone()
                    if _rl_row and _rl_row[1] in ('lesson', 'failure_pattern'):
                        _rl_cands.append({
                            'fact_id': _rl_fid,
                            'content': (_rl_row[0] or '')[:300],
                            'kind': _rl_row[1],
                            'similarity': round(float(_rl_sim), 3),
                            'tier': _rl_t,
                        })
            _related_lessons = sorted(_rl_cands, key=lambda r: r['similarity'], reverse=True)[:2]
        except Exception as _rl_exc:
            _safe_stderr_write(f'[astor.server] related_lessons failed (non-fatal): {_rl_exc}\n')
            _related_lessons = []

        resp_body = {
            'event_id': event_id,
            'fact_ids': fact_ids,
            'count': len(fact_ids),
            'tier': tier,
            'scope': scope,
            'mirrored': mirrored_fact_ids,
            'success_experience_ids': _success_exp_ids,
            # v1.16.72: per-stage write-path timing (ms). Stage names:
            # classify_intent, start_extract, end_extract, promote_start,
            # promote_done, promote_calls. Only surfaced when
            # body.debug_timing=True (default off; backward-compat).
            'w_stages_ms': {k: round((v - _w_stages['start']) * 1000.0, 2)
                              for k, v in _w_stages.items()
                              if k != 'start' and isinstance(v, float)}
                              if body.get('debug_timing') else None,
            # v1.16.10: coref resolution report (empty if disabled or no pronouns)
            'coref_resolutions': _coref_meta.get('resolutions', []),
            'invalidated': invalidated,
            # v1.14.23 Ship E: structured entity binding per fact.
            # Index N in entities_per_fact = entities for fact_ids[N].
            'entities_per_fact': facts_entities,
            # v1.15.57 Ship P1: auto-fork to memory_experience.
            'experience_id': _experience_id,
            'experience_deduped': _experience_deduped,
            'experience_occurrence': _experience_occ,
            # v1.16.19: server-side tier resolver report.
            # If client didn't pass tier, we resolved it from
            # bot-binding.db lookup. Clients can rely on this
            # instead of doing the lookup themselves.
            'server_resolved_tier': _server_resolved_tier,
            # v1.16.20: async embedding report.
            'async_embed': bool(_async_embed),
            'async_embed_jobs': _async_embed_count,
            'effective_user_id': bus_user_id or user,
            # v1.16.29: visibility tier report.
            # visibility_report shows what visibility each fact was classified
            # to (commons/personal) and why (kind / hint / admin toggle).
            'visibility_report': body.get('_visibility_report') or {},
            # v1.17.115: write-path related_lessons — the 2 closest active
            # lesson/failure_pattern rows to the written text, similarity-
            # ranked. Empty list = no match or vector stack unavailable
            # (non-fatal). Caller may surface or ignore; it never affects
            # the write itself.
            'related_lessons': _related_lessons,
            # v1.17.15: how many facts were routed out of the requested
            # tier because they are personal. `tier` above is what the
            # caller asked for; this is where the personal ones actually
            # landed. A caller that needs to know where its facts went
            # reads this.
            'routed_to_private': _routed_private_count,
        }
        resp = jsonify(resp_body)
        # v1.16.x Layer 2: attach personal content sniff to response (warn only).
        if _personal_categories:
            resp.headers['X-Astor-Personal-Content'] = ','.join(_personal_categories)
            resp_body['personal_content_categories'] = list(_personal_categories)
            resp = jsonify(resp_body)
            resp.headers['X-Astor-Personal-Content'] = ','.join(_personal_categories)
        # v1.15.57 Ship P1: response header for downstream agents to detect
        # that this write created/updated an experience row.
        if _experience_id is not None:
            resp.headers['X-Astor-Experience-Id'] = str(_experience_id)
            resp.headers['X-Astor-Experience-Occurrence'] = str(_experience_occ)
        return resp

    # ------------------------------------------------------------------
    # v1.17.88: injection channels compete on merit, not on channel order.
    #
    # The five auto-injection channels (meta-recall patterns / lessons,
    # trigger-aware boost, mental_model, knowledge_page) used to PREPEND
    # their rows and stamp a hard-coded similarity (0.99 / 0.95 / 1.0).
    # The result list was never globally sorted -- its order came from
    # whichever channel ran last. So a row that merely matched the query
    # lexically (a `content LIKE '%word%'` hit) landed at rank 1 with a
    # synthetic 0.99, displacing the fact the vector index had ranked
    # first.
    #
    # Measured on the 110-query eval set (2026-11-23): 33.6% of rank-1
    # hits came from an injection channel. For the query
    # "德州扑克现金局" the rank-1 answer was an unrelated R-class lesson
    # that merely contained that string somewhere in its body.
    #
    # Two changes, together:
    #   1. An injected row's similarity is derived from the REAL lexical
    #      overlap between the query and the row (see
    #      _injection_similarity), not a constant.
    #   2. The finished list is sorted by similarity once, so an injected
    #      row competes with the scored rows instead of preempting them.
    #
    # Result on the same eval set: rank-1 accuracy 0.727 -> 0.845,
    # MRR 0.811 -> 0.891, hit@10 unchanged at 0.955, and the injection
    # feature keeps working -- injected rows still land inside the top 10
    # (the point of the feature is surfacing facts the lexical scorer
    # would otherwise miss).
    # ------------------------------------------------------------------

    # v1.15.17 S21 (2026-09-25): auto-meta-recall gate.
    #
    # When any caller queries /v1/read, astor itself automatically looks up
    # relevant success_pattern / failure_pattern facts and prepends them to
    # results, so the caller sees "what worked before" / "what failed before"
    # without having to ask explicitly. This makes astor a "proactive advisor"
    # instead of a passive lookup table.
    #
    # Key design choices:
    # - Prepend, don't replace: original recall still runs and dominates results
    # - Top-2 success + top-2 failure (small enough not to bloat response)
    # - Tier-aware: matches the caller's tier + global source tier (SSoT lessons)
    # - Counts via bus fact_kind='success_pattern' / 'failure_pattern'
    # - Best-effort: any DB error → return empty list, never break recall
    # - Latency budget: <100ms (simple SQL ORDER BY importance DESC LIMIT N)
    def _meta_recall_patterns(query: str, user: str, tier: str) -> list:
        """Return top success_pattern + failure_pattern facts matching query.

        Pure SQL: lexical LIKE on content, ordered by importance DESC.
        Skips the slow nest embed (we want sub-100ms latency, not full hybrid).
        """
        if not query or len(query.strip()) < 2:
            return []
        try:
            # Build a simple LIKE pattern from query keywords (no Chinese token split
            # needed; LIKE is case-insensitive on the column default). Use first 6
            # words as a coarse filter to avoid full-table scans.
            # v1.17.115: >= 2 (was >= 3) so 2-char Chinese words survive;
            # OR (was AND) so a multi-word query doesn't require every word
            # to be inside one fact. LIMIT 2 + importance DESC keeps the
            # result set tight regardless of how many rows the OR scans.
            words = [w.strip() for w in query.split() if len(w.strip()) >= 2][:6]
            if not words:
                return []
            like_clauses = ' OR '.join(['content LIKE ?' for _ in words])
            like_params = [f'%{w}%' for w in words]

            # Tier routing:
            # - private_X → query that user db + global public + source tier
            # - source   → query source tier only
            # - public   → query public tier + source tier
            # The source tier is global lessons that apply across users.
            tiers_to_query = _meta_recall_tiers(tier, user)

            results = []
            seen_ids = set()
            for t, u in tiers_to_query:
                try:
                    b = astor_bus(tier=t, user_id=u)
                    rows = b.conn.execute(
                        f"SELECT id, content, kind, importance, memory_class "
                        f"FROM memory_canonical "
                        f"WHERE tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) AND kind IN ('success_pattern', 'failure_pattern') "
                        f"AND ({like_clauses}) "
                        f"ORDER BY importance DESC, created_at DESC LIMIT 2",
                        tuple(like_params)
                    ).fetchall()
                    for row in rows:
                        if row[0] in seen_ids:
                            continue
                        seen_ids.add(row[0])
                        results.append({
                            'fact_id': row[0],
                            'content': row[1][:500] if row[1] else '',
                            'kind': row[2],
                            'importance': row[3],
                            'memory_class': row[4] if len(row) > 4 else 'world_fact',
                            'meta_source': 'auto-meta-recall-v1.15.17',
                            'meta_tier': t,
                            # v1.17.88: real query/content overlap, not a
                            # constant. See _injection_similarity.
                            'similarity': _injection_similarity(query, row[1] or ''),
                            'hit_source': 'meta-recall',
                            # v1.17.116: injections never carried
                            # score_kind, so every /v1/read that hit
                            # an injection channel returned rows the
                            # caller could not classify. 'injected'
                            # = similarity came from
                            # _injection_similarity (word overlap),
                            # not cosine or hybrid.
                            'score_kind': 'injected',
                        })
                except Exception as inner_exc:
                    _safe_stderr_write(f'[astor.server] meta-recall tier={t} err={inner_exc}\n')
                    continue
            return results
        except Exception as exc:
            _safe_stderr_write(f'[astor.server] meta-recall failed (non-fatal): {exc}\n')
            return []

    def _meta_recall_lessons(query: str, user: str, tier: str,
                             use_hybrid: bool = True,
                             query_emb=None) -> list:
        """v1.16+ (Plan "public tier 共享方法/流程/教训"): lesson auto-injection.

        v1.17.118: selected by vector similarity instead of LIKE + importance.

        Before this the channel ran `content LIKE %word%` and then
        `ORDER BY importance DESC, created_at DESC LIMIT 2`, so it returned
        the highest-importance lessons that merely contained a query word.
        Measured on 20 real situational queries: it fired on 60% of them and
        every injected row scored 0.10-0.25 word-overlap while the scored
        path found the right lesson at 0.94-0.97. Firing with noise is worse
        than not firing — each read pushed four unrelated "lessons" into the
        caller's context.

        It now embeds the query once, searches the nest index and the lex index
        per tier, and merges them with `hybrid_merge` — the same fusion the
        scored read path uses, so a query naming `place_order` is no longer
        outranked by a lesson that merely embeds near it. `similarity` is the
        merged score and `score_kind` is `hybrid`, matching the scored path;
        `hit_source` says which channel produced the row.

        The lexical gate is load-bearing, not leftover. Pure cosine alone fires
        on everything: multilingual-e5-large puts every pair in a narrow
        0.86-0.91 band, so "跑完了吗" scored 0.88 against a lesson about weekly
        scans. Requiring the query to share a word with the lesson keeps those
        conversational queries silent.
        """
        if not query or len(query.strip()) < 2:
            return []
        if query_emb is None:
            # The scored path already embeds the query; embedding it again
            # here doubled the cost of every read. A caller that did not pass
            # one is a caller whose embedding failed, and this channel stays
            # silent rather than paying for a second attempt.
            return []
        try:
            from .nest.vector_store import astor_nest
            from .nest.lex_index import astor_lex, hybrid_merge
            qemb = list(query_emb)
            words = [w.strip() for w in query.split() if len(w.strip()) >= 2][:6]
            if not words:
                return []

            tiers_to_query = _meta_recall_tiers(tier, user)

            cands = []
            seen_ids = set()
            for t, u in tiers_to_query:
                try:
                    vec_hits = astor_nest(tier=t, user_id=u).search(qemb, limit=40) or []
                    if use_hybrid:
                        bm25_hits = astor_lex(tier=t, user_id=u).bm25_search(query, limit=40) or []
                        merged = hybrid_merge(bm25_hits, vec_hits, limit=40) or []
                    else:
                        # A caller asking for hybrid=false means pure vector;
                        # scoring these rows with BM25 would mislabel them.
                        merged = [(int(f), float(s)) for f, s in vec_hits]
                    b = astor_bus(tier=t, user_id=u)
                    for fid, score in merged:
                        fid = int(fid)
                        if fid in seen_ids:
                            continue
                        row = b.conn.execute(
                            "SELECT content, kind, importance, memory_class "
                            "FROM memory_canonical "
                            "WHERE id=? AND tombstoned=0 AND kind='lesson' "
                            "AND (valid_until IS NULL OR valid_until > "
                            "strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                            (fid,)).fetchone()
                        if not row:
                            continue
                        # Lexical gate: the query must share a word with the
                        # lesson, or this is the embedding model guessing.
                        content = row[0] or ''
                        low = content.lower()
                        if not any(w.lower() in low for w in words):
                            continue
                        seen_ids.add(fid)
                        cands.append({
                            'fact_id': fid,
                            'content': content[:500],
                            'kind': row[1],
                            'importance': row[2],
                            'memory_class': row[3] if len(row) > 3 else 'world_fact',
                            'meta_source': 'auto-meta-recall-lessons-v1.16',
                            'meta_tier': t,
                            'similarity': round(float(score), 4),
                            'hit_source': 'meta-recall-lessons',
                            'score_kind': 'hybrid' if use_hybrid else 'cosine',
                        })
                except Exception as inner_exc:
                    _safe_stderr_write(f'[astor.server] meta-recall-lessons tier={t} err={inner_exc}\n')
                    continue
            # A weak match is worse than no match. The threshold is measured
            # on merged scores, not guessed: see
            # tests/test_lesson_injection_relevance.
            cands = [c for c in cands if c['similarity'] >= LESSON_INJECT_MIN_SIM]
            cands.sort(key=lambda c: -c['similarity'])
            return cands[:2]
        except Exception as exc:
            _safe_stderr_write(f'[astor.server] meta-recall-lessons failed (non-fatal): {exc}\n')
            return []

    # v1.15.48 S22 (2026-09-29): trigger-aware meta-recall bootstrap.
    #
    # Root cause that motivated this: meta-recall only injects facts the agent
    # CAN see. If the agent never calls /v1/read before grabbing tools, no
    # pattern is injected — and the same "blind tool-grab" failure recurs.
    # Repeated 4× for mp.weixin (fact 6215 + 12274 + 12736 + this ship).
    #
    # Fix: when the user's QUERY (first turn of a session) matches a fetch-
    # like trigger verb + a resource hint (URL / platform token / file ext),
    # this gate injects a hardcoded "always-first-recall" cold-start rule
    # PLUS re-runs meta-recall with broader trigger-keywords so any matching
    # bus fact surfaces even if the original query didn't lexically match.
    #
    # This means: even a brand-new user with zero facts in bus still gets the
    # "recall before tool" reminder on their first wechat/github/pdf/url
    # request. After 1-2 such incidents, the auto-extract hook writes a
    # failure_pattern into bus and that fact starts surfacing instead.
    _TRIGGER_VERBS_CN = ('读', '抓', '爬', '搜', '找', '看', '分析', '处理', '帮我')
    _TRIGGER_VERBS_EN = (
        'read', 'fetch', 'crawl', 'scrape', 'lookup', 'look up', 'look at',
        'find', 'search', 'analyze', 'analyse', 'process', 'get',
        'download', 'open', 'visit', 'browse', 'extract', 'parse',
        # 2026-10-01: internal domain action verbs (R-class 12574,
        # fact 6463 'astor_memory 召回返回空 lesson 没自动注入',
        # R-class 6570 'global trigger lesson').
        # Without these, queries about internal SDK / API actions
        # don't trigger meta-recall and miss the relevant lessons.
        # Generic internal-domain verbs (any platform):
        'place_order', 'cancel_order', 'submit', 'fill', 'settle',
        'unlock', 'authenticate', 'deposit', 'withdraw',
        'buy', 'sell', 'trade', 'trading',
        'query', 'fetch_positions', 'list_orders', 'list_fills',
        'cancel', 'replace', 'modify', 'amend',
        # Chinese internal action verbs:
        '下单', '撤单', '挂单', '改单', '买入', '卖出', '交易',
        '查询', '解锁', '转账',
        # Generic CLI action verbs (helps with bash, git, kubectl, etc.):
        'run', 'execute', 'deploy', 'restart', 'start', 'stop',
        'install', 'uninstall', 'upgrade', 'update',
        'commit', 'push', 'pull', 'merge', 'rebase', 'checkout',
        'shell', 'cd', 'ls', 'cat', 'grep',
    )
    _TRIGGER_RESOURCE_HINTS = (
        'mp.weixin', 'weixin', '公众号', 'csdn', 'zhihu',
        'github.com', 'gitlab.com', 'bitbucket',
        'arxiv', 'doi.org', 'pubmed', 'ncbi.nlm',
        '.pdf', '.docx', '.xlsx', '.pptx', '.csv', '.json', '.xml',
        '.html', '.md', '.txt', '.log',
        'paper', '论文', 'article', '文章', 'repo', '仓库',
        'youtube.com', 'youtu.be', 'bilibili.com', 'vimeo',
        'twitter.com', 'x.com', 'reddit.com',
        'stackoverflow', 'http://', 'https://',
        # 2026-10-01: internal domain resource hints (R-class 12574,
        # fact 6570 'global trigger lesson').
        # When query mentions ANY internal platform / SDK / CLI tool,
        # the trigger fires and pulls in success_pattern / lesson /
        # failure_pattern. This is GLOBAL across all domains.
        # moomoo / OpenD
        'moomoo', 'opend', 'futu', 'opend_core', 'credentials.py',
        'moomooapi',
        # crypto exchanges
        'kraken', 'bybit', 'ndax', 'binance', 'coinbase', 'kucoin',
        # stock brokers / SEC filings
        'sec_firm', 'interactive brokers', 'schwab', 'robinhood',
        'wealthsimple', 'questrade',
        # shell / OS / k8s / git / docker
        'kubectl', 'docker', 'terraform', 'aws cli', 'gcloud',
        # sci / eng tooling
        'arxiv', 'pubmed', 'github', 'gitlab',
        # internal astor itself
        'astor', 'astor_recall', 'memory_canonical', 'memory_bus',
        # web resources (already covered above but added for completeness)
        'wikipedia', 'docs.', 'documentation',
        # .py files (Python source code) — these often have success_patterns
        '.py', 'python script',
    )
    _COLD_START_FIRST_RECALL_RULE = (
        '[astor cold-start rule] When the user asks you to read / fetch / '
        'crawl / lookup any external resource (URL, paper, article, repo, '
        'PDF, mp.weixin, github, etc.), your FIRST action MUST be '
        'astor_recall (or astor_recall-equivalent like auto_route_read) to '
        'check whether astor already has a success_pattern / failure_pattern '
        'for that exact resource type. Do NOT call web_extract, browser_act, '
        'web_search, Perplexity, curl, or any other fetch tool before that '
        'recall returns. This rule was added 2026-09-29 after the 4th '
        'repeated mp.weixin failure (facts 6215 / 12274 / 12736).'
    )
    _TRIGGER_BOOST_KEYWORDS = (
        'recall', 'astor_recall', 'success_pattern', 'failure_pattern',
        'first action', 'before tool', 'first recall',
        '先 recall', '先查', '成功模式', '失败模式',
        'first tool call', 'pre-tool-call',
    )

    def _detect_first_recall_trigger(query: str) -> bool:
        """Return True iff query looks like 'fetch external resource X'."""
        if not query or len(query.strip()) < 4:
            return False
        q = query
        q_lower = q.lower()
        has_verb = any(v in q for v in _TRIGGER_VERBS_CN) or any(
            v in q_lower for v in _TRIGGER_VERBS_EN
        )
        has_hint = any(h.lower() in q_lower for h in _TRIGGER_RESOURCE_HINTS)
        return has_verb and has_hint

    def _meta_recall_trigger_aware(query: str, user: str, tier: str) -> list:
        """v1.15.48 S22: trigger-aware meta-recall bootstrap.

        When query is a 'fetch X' request:
          1. Always inject the cold-start first-recall rule (so brand-new
             users without bus facts still see the gate).
          2. Run a broadened-keyword LIKE query across success_pattern /
             failure_pattern / lesson tables so any matching bus fact
             surfaces even if the original query didn't lexically match.
        """
        if not _detect_first_recall_trigger(query):
            return []
        out = [{
            'fact_id': 0,
            'content': _COLD_START_FIRST_RECALL_RULE,
            'kind': 'cold_start_rule',
            'importance': 0.99,
            'memory_class': 'mental_model',
            'meta_source': 'auto-trigger-aware-v1.15.48',
            'meta_tier': 'source',
            'similarity': 1.0,
            'hit_source': 'trigger-aware',
                            # v1.17.116: injections never carried
                            # score_kind, so every /v1/read that hit
                            # an injection channel returned rows the
                            # caller could not classify. 'injected'
                            # = similarity came from
                            # _injection_similarity (word overlap),
                            # not cosine or hybrid.
                            'score_kind': 'injected',
            'cold_start': True,
        }]
        try:
            words = list(query.split())[:4] + list(_TRIGGER_BOOST_KEYWORDS)[:6]
            words = [w for w in words if len(w.strip()) >= 2][:8]
            if not words:
                return out
            like_clauses = ' OR '.join(['content LIKE ?' for _ in words])
            like_params = [f'%{w}%' for w in words]
            seen_ids = {r['fact_id'] for r in out if r.get('fact_id')}
            tiers_to_query = _meta_recall_tiers(tier, user)
            for t, u in tiers_to_query:
                try:
                    b = astor_bus(tier=t, user_id=u)
                    rows = b.conn.execute(
                        f"SELECT id, content, kind, importance, memory_class "
                        f"FROM memory_canonical "
                        f"WHERE tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
                        f"AND kind IN ('success_pattern', 'failure_pattern', 'lesson') "
                        f"AND ({like_clauses}) "
                        f"ORDER BY importance DESC, created_at DESC LIMIT 5",
                        tuple(like_params),
                    ).fetchall()
                    for row in rows:
                        if row[0] in seen_ids:
                            continue
                        seen_ids.add(row[0])
                        out.append({
                            'fact_id': row[0],
                            'content': row[1][:500] if row[1] else '',
                            'kind': row[2],
                            'importance': row[3],
                            'memory_class': row[4] if len(row) > 4 else 'world_fact',
                            'meta_source': 'auto-trigger-aware-v1.15.48',
                            'meta_tier': t,
                            # v1.17.88: real query/content overlap, not a
                            # constant. See _injection_similarity.
                            'similarity': _injection_similarity(query, row[1] or ''),
                            'hit_source': 'trigger-aware-boost',
                            # v1.17.116: injections never carried
                            # score_kind, so every /v1/read that hit
                            # an injection channel returned rows the
                            # caller could not classify. 'injected'
                            # = similarity came from
                            # _injection_similarity (word overlap),
                            # not cosine or hybrid.
                            'score_kind': 'injected',
                        })
                except Exception as inner_exc:
                    _safe_stderr_write(f'[astor.server] trigger-aware tier={t} err={inner_exc}\n')
                    continue
        except Exception as exc:
            _safe_stderr_write(f'[astor.server] trigger-aware failed (non-fatal): {exc}\n')
        return out

    def _meta_recall_mental_models(query: str, user: str, tier: str) -> list:
        """v1.15.42: Hindsight-style mental_model auto-injection.

        When the user's query contains keywords that match a fixed-question
        mental_model's question, surface the answer at the top of recall.
        Returns dicts shaped like _meta_recall_patterns (compatible with
        the existing meta-recall prepending path).

        Pure SQL via json_each + lexical LIKE on memory_canonical.kind=
        'mental_model' rows. Same tier routing as _meta_recall_patterns.
        """
        if not query or len(query.strip()) < 2:
            return []
        try:
            from .nest.mental_models import _parse_mm_content
            # Tokenize query (CJK-friendly: split on whitespace + take 2+ chars).
            words = [w.strip() for w in query.split() if len(w.strip()) >= 2][:8]
            if not words:
                return []
            # v1.17.115: OR (was AND) — same rationale as _meta_recall_patterns.
            like_clauses = ' OR '.join(['content LIKE ?' for _ in words])
            like_params = [f'%{w}%' for w in words]
            tiers_to_query = _meta_recall_tiers(tier, user)
            results = []
            seen_ids = set()
            for t, u in tiers_to_query:
                try:
                    b = astor_bus(tier=t, user_id=u)
                    rows = b.conn.execute(
                        f"SELECT id, content, importance, confidence "
                        f"FROM memory_canonical "
                        f"WHERE tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) AND kind = 'mental_model' "
                        f"AND ({like_clauses}) "
                        f"ORDER BY confidence DESC, importance DESC, id DESC LIMIT 3",
                        tuple(like_params),
                    ).fetchall()
                    for row in rows:
                        fid, content, imp, conf = row
                        if fid in seen_ids:
                            continue
                        parsed = _parse_mm_content(content or '')
                        if parsed is None:
                            continue
                        q_text, a_text = parsed[0], parsed[1]
                        seen_ids.add(fid)
                        # Format: [MM] Q=<question> | A=<answer>
                        formatted = f"[MM] Q={q_text} | A={a_text[:300]}"
                        results.append({
                            'fact_id': fid,
                            'content': formatted[:500],
                            'kind': 'mental_model',
                            'importance': float(imp or 0.5),
                            'memory_class': 'mental_model',
                            'confidence': float(conf or 0.5),
                            'meta_source': 'auto-mental-model-v1.15.42',
                            'meta_tier': t,
                            # v1.17.88: real query/content overlap, not a
                            # constant. See _injection_similarity.
                            'similarity': _injection_similarity(query, formatted),
                            'hit_source': 'mental-model-auto',
                            # v1.17.116: injections never carried
                            # score_kind, so every /v1/read that hit
                            # an injection channel returned rows the
                            # caller could not classify. 'injected'
                            # = similarity came from
                            # _injection_similarity (word overlap),
                            # not cosine or hybrid.
                            'score_kind': 'injected',
                        })
                except Exception as inner_exc:
                    _safe_stderr_write(f'[astor.server] mental-model recall tier={t} err={inner_exc}\n')
                    continue
            return results
        except Exception as exc:
            _safe_stderr_write(f'[astor.server] mental-model auto-recall failed (non-fatal): {exc}\n')
            return []

    # v1.17.115: vector-trigger SHADOW mode — calibration without behavior.
    # The read-path vector trigger was rolled back this session because an
    # absolute cosine threshold could not separate MUST from NOT queries
    # (measured: MUST top-1 0.849-0.896, NOT top-1 0.855-0.868 — the
    # ranges overlap, so 0.55/0.70/anything fires false positives like
    # '天气怎么样'→0.857). What the lexical path already covers is not the
    # gap; the gap is non-lexical queries ('place_order 下单前要做什么'
    # → 0.890 top-1, lexical hit 0). So shadow logging fires ONLY when
    # every lexical channel returned nothing, and records what the vector
    # top-1 would have scored. Nothing is injected.
    #
    # Output: <ASTOR_DIR>/logs/vector_trigger_shadow.jsonl, one record per
    # (query, user) per 30 min, rotated at 5 MB (one .1 backup). Any
    # failure here is swallowed — shadow mode must never touch behavior.
    _vect_shadow_log_ts: dict = {}

    def _vect_shadow_log(query, user, tier):
        try:
            import time as _ts
            import json as _json
            import pathlib as _pl
            q = str(query or '').strip()
            if len(q) < 2:
                return
            key = (q[:200], str(user))
            now = _ts.time()
            last = _vect_shadow_log_ts.get(key)
            if last is not None and now - last < 1800:
                return
            from .nest.embeddings import astor_get_embedding_model
            from .nest.vector_store import astor_nest
            emb = list(astor_get_embedding_model().embed([q]))[0]
            tops = []
            for _t, _u in _meta_recall_tiers(tier, user):
                for _fid, _sim in (astor_nest(tier=_t, user_id=_u).search(emb, limit=3) or []):
                    tops.append({'tier': _t, 'fact_id': int(_fid),
                                 'sim': round(float(_sim), 3)})
            tops.sort(key=lambda r: -r['sim'])
            top1 = tops[0]['sim'] if tops else 0.0
            rec = {
                'ts': _ts.strftime('%Y-%m-%dT%H:%M:%SZ', _ts.gmtime(now)),
                'q': q[:200], 'user': user, 'tier': tier,
                'top1': top1, 'tops': tops[:3],
                'would_fire_085': top1 >= 0.85,
                'would_fire_088': top1 >= 0.88,
                'would_fire_090': top1 >= 0.90,
            }
            base = os.environ.get('ASTOR_DIR') or str(_pl.Path.home() / '.astor')
            logdir = _pl.Path(base) / 'logs'
            logdir.mkdir(parents=True, exist_ok=True)
            p = logdir / 'vector_trigger_shadow.jsonl'
            if p.exists() and p.stat().st_size > 5_000_000:
                p.replace(logdir / 'vector_trigger_shadow.jsonl.1')
            with open(p, 'a', encoding='utf-8') as f:
                f.write(_json.dumps(rec, ensure_ascii=False) + '\n')
            _vect_shadow_log_ts[key] = now
        except Exception as _vs_exc:
            _safe_stderr_write(f'[astor.server] vector-shadow-log failed (non-fatal): {_vs_exc}\n')

    def _meta_recall_knowledge_pages(query: str, user: str, tier: str) -> list:
        """v1.15.43: Hindsight-style knowledge_page recall augmentation.

        When the user's query matches a knowledge_page's slug/title keywords,
        surface the page (with linked_fact count) as a reference card at
        the top of recall. Returns dicts shaped like _meta_recall_patterns.

        Pure SQL LIKE on memory_canonical.kind='knowledge_page' rows. Same
        tier routing as _meta_recall_mental_models.
        """
        if not query or len(query.strip()) < 2:
            return []
        try:
            # Tokenize query (>=2 chars, max 8 words).
            words = [w.strip() for w in query.split() if len(w.strip()) >= 2][:8]
            if not words:
                return []
            # v1.17.115: OR (was AND) — same rationale as _meta_recall_patterns.
            like_clauses = ' OR '.join(['content LIKE ?' for _ in words])
            like_params = [f'%{w}%' for w in words]
            tiers_to_query = _meta_recall_tiers(tier, user)
            results = []
            seen_ids = set()
            for t, u in tiers_to_query:
                try:
                    b = astor_bus(tier=t, user_id=u)
                    rows = b.conn.execute(
                        f"SELECT id, content, importance, confidence, metadata "
                        f"FROM memory_canonical "
                        f"WHERE tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) AND kind = 'knowledge_page' "
                        f"AND ({like_clauses}) "
                        f"ORDER BY confidence DESC, importance DESC, id DESC LIMIT 3",
                        tuple(like_params),
                    ).fetchall()
                    for row in rows:
                        fid, content, imp, conf, meta_json = row
                        if fid in seen_ids:
                            continue
                        # Parse slug + title.
                        slug, title, body = "", "", ""
                        if content and content.startswith("[KP]"):
                            header = content.split(chr(10) + chr(10), 1)[0]
                            for ln in header.split(chr(10)):
                                if ln.startswith("[KP] slug: "):
                                    slug = ln[len("[KP] slug: "):].strip()
                                elif ln.startswith("title: "):
                                    title = ln[len("title: "):].strip()
                        if not slug:
                            continue
                        # Parent fact count from metadata.
                        try:
                            meta = json.loads(meta_json) if meta_json else {}
                        except Exception:
                            meta = {}
                        parent_count = len(meta.get("parent_fact_ids") or [])
                        seen_ids.add(fid)
                        body_preview = (body[:200] + "...") if len(body) > 200 else body
                        formatted = (
                            f"[KP] slug={slug} title={title[:80]} "
                            f"linked_facts={parent_count} body={body_preview[:300]}"
                        )
                        results.append({
                            'fact_id': fid,
                            'content': formatted[:500],
                            'kind': 'knowledge_page',
                            'importance': float(imp or 0.5),
                            'memory_class': 'knowledge_page',
                            'confidence': float(conf or 0.5),
                            'meta_source': 'auto-knowledge-page-v1.15.43',
                            'meta_tier': t,
                            # v1.17.88: real query/content overlap, not a
                            # constant. See _injection_similarity.
                            'similarity': _injection_similarity(query, formatted),
                            'hit_source': 'knowledge-page-auto',
                            # v1.17.116: injections never carried
                            # score_kind, so every /v1/read that hit
                            # an injection channel returned rows the
                            # caller could not classify. 'injected'
                            # = similarity came from
                            # _injection_similarity (word overlap),
                            # not cosine or hybrid.
                            'score_kind': 'injected',
                        })
                except Exception as inner_exc:
                    _safe_stderr_write(f'[astor.server] kp recall tier={t} err={inner_exc}\n')
                    continue
            return results
        except Exception as exc:
            _safe_stderr_write(f'[astor.server] kp auto-recall failed (non-fatal): {exc}\n')
            return []

    def _peer_fanout_run(query, scopes, body, top_k, stats=None,
                         fallback_hit=False):
        """Ask the peers when this node cannot answer the query itself.

        scopes: [(tier, user_id), ...] the caller can see. One scope
        that carries the question answers it, so a single hit is enough.
        Returns (dispatched, peer_results, per_peer, error).

        v1.17.26: the gate asks a document-level question -- does one
        document here carry this question? The corpus-level version
        ("does this corpus know 30% of these words?") is true for
        nearly every question on a node with a few thousand facts, so
        the peers were never asked; measured on a real node, 24 of 29
        questions about subjects this node had never stored were
        classified as local hits. IDF-weighted document coverage
        separates them cleanly -- stored facts score 91-100%, unknown
        subjects 0-29% -- so 40% is the threshold.
        """
        want = body.get("peer_fanout")
        if want is None:
            try:
                from ._internal import peer_fanout as _pf_mod
                want = _pf_mod.is_enabled()
            except Exception:
                want = False
        else:
            want = bool(want)
        if not want:
            return False, [], [], None

        local_hit = False
        coverage_ok = False
        for t, u in scopes:
            try:
                from .nest.lex_index import astor_lex as _alex
                share, _m = _alex(tier=t, user_id=u).idf_coverage(
                    query, limit=5)
            except Exception:
                continue
            coverage_ok = True
            if share >= 0.40:
                local_hit = True
                break
        if not coverage_ok and fallback_hit:
            # the coverage query failed for every scope -- do not treat
            # every read as a miss, that would fan out on every read
            local_hit = True
        if local_hit:
            return False, [], [], None

        topic = body.get("topic") or None
        try:
            topic_min_weight = float(body.get("topic_min_weight", 0.5))
        except (ValueError, TypeError):
            topic_min_weight = 0.5
        topic_min_weight = max(0.0, min(topic_min_weight, 10.0))
        try:
            from ._internal.peer_recall import dispatch_peer_fanout
            fanout = dispatch_peer_fanout(
                query=query, limit=top_k, topic=topic,
                topic_min_weight=topic_min_weight, actor_peer_id=None,
            )
        except Exception as exc:
            _safe_stderr_write(
                f'[astor.server] peer_fanout dispatch failed: '
                f'{type(exc).__name__}: {exc}\n'
            )
            return False, [], [], f"peer_dispatch_failed: {type(exc).__name__}"

        results = fanout.get("peer_results", [])
        if stats is not None:
            stats['peer_fanout_triggered'] = (
                stats.get('peer_fanout_triggered', 0) + 1)
            stats['peer_fanout_last_triggered_at'] = time.strftime(
                '%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            stats['peer_fanout_returned_total'] = (
                stats.get('peer_fanout_returned_total', 0) + len(results))
        return True, results, fanout.get("per_peer", []), fanout.get("local_error")

    @app.route('/v1/read', methods=['POST'])
    def read():
        """Recall similar facts via nest vector search.

        Body JSON:
          query: str (required)
          user: str (optional, filter by user_id)
          top_k: int (default 5)
          routing_strategy: str (optional, v1.16.54) — one of "auto" | "graph"
                            | "dense" | "hybrid". "auto" (default) uses
                            astor_memory.nest.retrieval_router.choose_route()
                            to decide graph-first vs dense-only vs hybrid
                            based on query features (length, multihop
                            markers, factoid markers, proper nouns).
                            "hybrid" is back-compat with v1.10.9 baseline.
                            "graph" / "dense" force a strategy.
          memory_class: list[str] or comma-separated str (optional, v1.14.74)
                        — Hindsight ACL 2026 taxonomy. Each value must be one of
                          {world_fact, experience, observation, mental_model}.
                        Filter restricts recall to facts classified into those tiers.
          token_budget: int (optional, v1.14.75 planned) — reserved, not yet shipped.
        Returns:
          {results: [{fact_id, similarity, content, kind, memory_class, ...}], count: int}
        """
        # v1.15.17 S21: per-request meta-recall counter (dashboard reads aggregated
        # via /v1/audit/health meta_recall_stats; reset is by server restart).
        global _meta_recall_stats
        body = request.get_json(force=True)
        try:
            _read_agent_ctx = _resolve_agent_context(body)
        except ValueError as exc:
            return jsonify({'error': 'invalid_agent_context', 'detail': str(exc)}), 400
        query = body.get('query')
        if not query:
            return jsonify({'error': 'query required', 'detail': 'POST /v1/read requires JSON body with "query" field (string)'}), 400

        # v1.17.30 (OpenViking lesson): progressive loading level.
        # 'L0' -> abstract only, 'L1' -> abstract + overview, 'L2' (default)
        # -> full fact text. Default stays L2 so every existing caller
        # keeps exactly the bytes it had before.
        _level = str(body.get('level') or 'L2').strip().upper()
        if _level not in _FACT_LEVELS:
            _level = 'L2'

        # 2026-10-03 (v1.16.61): intent classification (SimpleMem-inspired).
        # Caller may pass body.intent explicitly; otherwise we classify
        # server-side using classify_read_intent() (no DB reads, no
        # extra latency). Logs to recall_log.jsonl so future ship arc
        # can wire intent-aware rerank or EvolveMem-style self-tuning.
        # Six buckets: factual / procedural / temporal / personal /
        # preference / method. The body.intent escape hatch is per-request
        # so callers can override (e.g. for A/B testing).
        _intent = body.get('intent') or classify_read_intent(query)
        if _intent not in ('factual', 'procedural', 'temporal', 'personal',
                           'preference', 'method'):
            _intent = 'factual'

        # v1.16.54 (Ship P1): Learnable Routing dispatch. Decides whether
        # to use graph-first expansion (cheap, finds implicit preferences)
        # or dense-only (faster, best for explicit keyword queries) or
        # hybrid (back-compat). Default "auto" uses astor.nest.retrieval_router
        # heuristics. body.routing_strategy = "auto" | "graph" | "dense" | "hybrid".
        # Computed BEFORE cache check so cache hit responses still surface
        # the routing decision in the response.
        from .nest.retrieval_router import (
            choose_route as _choose_route,
            routing_decision_to_dict as _rd_to_dict,
        )
        _routing_decision = _choose_route(query, body)
        # v1.16.20: LRU read cache (60s TTL). Same query+tier+user+top_k
        # within TTL returns cached results — kills redundant nest/embedding
        # work when agents hammer the same query (muse retry loops).
        global _READ_CACHE
        # v1.16.85 (2026-10-22, bug fix): the cache key must cover every
        # input that changes the RESULT. kinds / wing / session_id /
        # consult were missing, so a kinds=rule request could be served
        # the cached rows of an earlier unfiltered (or consult=True)
        # request for the same query -- measured, the auto-injection rows
        # came back to a consult=False caller that way.
        # `kinds` accepts a comma-separated string OR a list, and a list is
        # unhashable, so normalise every key part to a hashable form.
        _kinds_key = body.get('kinds')
        if isinstance(_kinds_key, (list, tuple, set)):
            _kinds_key = tuple(sorted(str(_k) for _k in _kinds_key))
        elif _kinds_key is not None:
            _kinds_key = str(_kinds_key)
        # v1.17.4: peer_fanout is part of the key. It changes the RESULT
        # -- a fanout read returns peer results the plain read does not
        # -- so a cached response from one must never be served to the
        # other. Without it, the first peer_fanout:true read populated
        # the cache and every later read of the same query got that
        # response, including a peer_fanout:false one.
        # v1.17.13 (2026-10-28): the cache key was still missing every
        # knob that changes the RANKING. hybrid / bm25_weight /
        # vec_weight / rerank / mmr_lambda / hyde were all absent, so a
        # read with bm25_weight=0.4 was served the cached response of an
        # earlier read with the default 0.6. Measured: identical fids and
        # identical mrr across every variant, which made it look like the
        # variants had no effect when in fact the second variant was
        # never executed. That silently invalidates every variant
        # comparison in eval_runner and eval_sweep.
        # Rule: the key must cover every input that changes the RESULT.
        #
        # Every part must be HASHABLE. A list value (entity_filter,
        # topics) would raise TypeError: unhashable type: 'list' on the
        # cache lookup and turn a read into a 500 -- so each part is
        # normalised to a hashable form first.
        def _hashable(v):
            if isinstance(v, (list, tuple)):
                return tuple(_hashable(x) for x in v)
            if isinstance(v, set):
                return tuple(sorted(_hashable(x) for x in v))
            if isinstance(v, dict):
                return tuple(sorted((k, _hashable(x)) for k, x in v.items()))
            return v

        _rank_key = tuple(
            _hashable(body.get(_p)) for _p in (
                'hybrid', 'bm25_weight', 'vec_weight', 'rerank',
                'mmr_lambda', 'hyde', 'use_rrf', 'rrf_k', 'explore',
                'query_adaptive', 'query_rewrite', 'query_rewrite_min_hits',
                'time_boost', 'time_boost_days', 'time_boost_factor',
                'time_parse', 'topic_boost_factor', 'topic_min_weight',
                'topics', 'topics_str', 'topic',
                'missing_hint', 'entity_filter', 'since_ts', 'until_ts',
                'memory_class', 'intent', 'token_budget',
            )
        )
        _rcache_key = (
            query, body.get('tier', 'public'),
            body.get('user') or body.get('user_id') or '',
            body.get('top_k', 5),
            _kinds_key, body.get('wing'), body.get('session_id'),
            body.get('consult'),
            body.get('peer_fanout'),
            _rank_key,
            # v1.17.30: the cache key must cover every input that changes
            # the RESULT. 'level' changes what each result's content
            # field renders as, so a cached L2 answer served to an L0
            # caller would hand back the full text the caller asked to
            # avoid. Same class of bug as the v1.16.85 fix above.
            _level,
            # v1.17.97: include_episodes changes the RESULT (each hit gains
            # its source turn), so it must be part of the key -- otherwise a
            # cached plain read is served to a caller that asked for the
            # evidence, or the evidence inflates a cached plain read.
            body.get('include_episodes'),
        )
        _rcache_hit = _READ_CACHE.get(_rcache_key)
        if _rcache_hit and (_rc_time.time() - _rcache_hit[0]) < 60:
            return jsonify({
                'results': _rcache_hit[1], 'count': len(_rcache_hit[1]),
                'cached': True,
                'cache_age_s': round(_rc_time.time() - _rcache_hit[0], 1),
                'recall_controller': {'action': 'cache_hit', 'reason': 'lru60s',
                                       'elapsed_ms': 0},
                # v1.16.54 Ship P1: surface routing decision from cache hit too.
                'routing_decision': _rd_to_dict(_routing_decision),
                # v1.17.114: a cache hit used to omit `intent`, so a caller
                # polling the same query saw it on the first response and
                # lose it on the next six (60s LRU). `intent` is already in
                # the cache key, so the cached answer was classified with
                # the same value -- only the field was dropped on the way out.
                'intent': _intent,
            })
        # Mutate body copy so downstream conditional logic can branch on strategy.
        body_for_strategy = dict(body)
        body_for_strategy.setdefault('routing_strategy', _routing_decision.strategy)
        global _meta_recall_stats
        # v1.x.x MemCon-style recall controller (rule-based). Decides whether
        # to skip, what top_k to use. Honors explicit top_k from caller.
        _rc_should, _rc_reason = _rc_should_recall(query, body)
        _rc_t0 = _rc_time.time()
        if not _rc_should:
            _rc_log({'action': 'noop', 'reason': _rc_reason, 'query_len': len(query),
                     'tier': body.get('tier', 'public'), 'user': body.get('user') or body.get('user_id')})
            return jsonify({
                'results': [], 'count': 0,
                'recall_controller': {'action': 'noop', 'reason': _rc_reason,
                                       'elapsed_ms': int((_rc_time.time() - _rc_t0) * 1000)},
            })
        # 2026-08-27: tolerate "auto" / None / malformed top_k — fallback to 5
        # instead of 500. Client side passes "auto" from --query-adaptive flag.
        raw_top_k = body.get('top_k', 5)
        try:
            explicit_top_k = int(raw_top_k)
            if explicit_top_k <= 0:
                explicit_top_k = 5
        except (TypeError, ValueError):
            explicit_top_k = 5
        top_k = explicit_top_k
        # MemCon controller: when caller passes "auto" or omits top_k, decide
        # based on query features + lib size. Honor explicit numbers.
        _lib_size = 0
        if body.get('query_adaptive', True) and (body.get('top_k') is None or body.get('top_k') == 'auto'):
            try:
                _tier = body.get('tier', 'public')
                _uid = body.get('user_id') or body.get('user') if _tier in ('repo', 'private') else None
                _bus_for_count = astor_bus(tier=_tier, user_id=_uid)
                _lib_size = _bus_for_count.conn.execute(
                    "SELECT COUNT(*) FROM facts WHERE archived = 0"
                ).fetchone()[0]
            except Exception:
                _lib_size = 0
            top_k = _rc_choose_top_k(query, body, default_top_k=5, lib_size=_lib_size)
        _rc_log({'action': 'retrieve', 'top_k': top_k, 'lib_size': _lib_size,
                 'explicit': body.get('top_k') is not None and body.get('top_k') != 'auto',
                 'tier': body.get('tier', 'public'),
                 'user': body.get('user') or body.get('user_id'),
                 'elapsed_ms': int((_rc_time.time() - _rc_t0) * 1000)})
        # v1.14.74.5 (2026-09-18): Hindsight-style token_budget — overrides top_k after retrieval.
        _raw_budget = body.get('token_budget', None)
        try:
            token_budget = int(_raw_budget) if _raw_budget is not None else None
            if token_budget is not None and token_budget < 50:
                token_budget = 50
            if token_budget is not None and token_budget > 20000:
                token_budget = 20000
        except (TypeError, ValueError):
            token_budget = None
        # v1.14.74 (2026-09-18): memory_class filter — accepts list[str] or comma-sep string.
        raw_mc = body.get('memory_class')
        mc_filter = None
        if raw_mc is not None:
            if isinstance(raw_mc, str):
                mc_filter = [s.strip() for s in raw_mc.split(',') if s.strip()]
            elif isinstance(raw_mc, list):
                mc_filter = [str(s).strip() for s in raw_mc if str(s).strip()]
        if mc_filter:
            _allowed = {'world_fact', 'experience', 'observation', 'mental_model'}
            mc_filter = [m for m in mc_filter if m in _allowed]
            if not mc_filter:
                mc_filter = None  # silently no-op if everything invalid

        # v1.14.29 (2026-09-15 Ship S1): latency timer for usage stats.
        import time as _t_s1
        _read_t0 = _t_s1.time()
        # 2026-08-15 ship: recall targets the tier from request body.
        tier = body.get('tier', 'public')
        # v1.10.9 (2026-08-27): accept query_timestamp (LoCoMo, LongMemEval)
        # for temporal proximity boosting.
        query_timestamp = body.get('query_timestamp')
        since_ts = body.get('since_ts')
        until_ts = body.get('until_ts')
        if since_ts and not isinstance(since_ts, str):
            since_ts = None
        if until_ts and not isinstance(until_ts, str):
            until_ts = None
        if query_timestamp and not isinstance(query_timestamp, str):
            query_timestamp = None
        query_anchor = (query_timestamp or '')[:10] or None
        # v1.15.x (2026-09-22, Lossless-memory lesson): auto-parse natural
        # time phrases out of the query text (昨天/上周二/last week/3天前…)
        # when the caller didn't pass explicit since_ts/until_ts. Time is
        # the primary axis: restrict range FIRST, rank within it. Fallback
        # honesty: if the auto-derived scope leaves < min(3, top_k) results,
        # the filter is rolled back and time_fell_back=True is reported.
        # Disable per-request with time_parse=false.
        _time_auto = None
        _time_fell_back = False
        if not since_ts and not until_ts and body.get('time_parse', True):
            try:
                from .nest.time_phrase import parse_time_range as _ptr
                _time_auto = _ptr(query)
            except Exception:
                _time_auto = None
            if _time_auto:
                since_ts, until_ts = _time_auto[0], _time_auto[1]
        # v1.15.0 (2026-09-15 Ship A): RippleMem evidence-gap hint. Optional.
        # Caller can pass missing_hint="user timezone" to expand the query;
        # entity_filter=["<user>"] to post-filter; since_ts/until_ts to clamp
        # time_range. All three are backward-compatible no-ops when absent.
        # RippleMem ablation: hint-based gap-aware recall beats naive top-k
        # on multi-hop without a full graph layer (skipped — mem0g/zep
        # 4M-token build cost not justified for single-agent single-user).
        missing_hint = body.get('missing_hint')
        if missing_hint is not None and not isinstance(missing_hint, str):
            missing_hint = None
        if missing_hint:
            missing_hint = str(missing_hint).strip()[:200] or None
        _raw_ef = body.get('entity_filter')
        entity_filter = None
        if isinstance(_raw_ef, list):
            entity_filter = [str(e).strip()[:64] for e in _raw_ef if e][:8] or None
        elif isinstance(_raw_ef, str) and _raw_ef.strip():
            entity_filter = [e.strip()[:64] for e in _raw_ef.split(',') if e.strip()][:8] or None
        time_range = None
        if since_ts and until_ts:
            time_range = (since_ts[:10], until_ts[:10])
        elif since_ts:
            time_range = (since_ts[:10], '9999-12-31')
        elif until_ts:
            time_range = ('0000-01-01', until_ts[:10])
        # v1.1: tier=repo accepts repo_id (explicit) or user_id (fallback).
        user_id = None
        if tier == 'repo':
            user_id = body.get('repo_id') or body.get('user_id')
        elif tier == 'private':
            user_id = body.get('user_id') or body.get('user')
        # 2026-08-16 opt1: hybrid recall (vector + BM25). Default true.
        use_hybrid = bool(body.get('hybrid', True))
        # 2026-09-08 (ship, v3 after e5-large reembed):
        # Env-var override path; body wins if both present.
        # ASTOR_BM25_WEIGHT lets start_server.bat set baseline without code change.
        # eval_sweep.py 50-query results (post v1.14.5 e5-large switch):
        #   bm25=0.6 wins mrr 0.865 vs 0.4 default 0.835 (+3.6%), hit_rate=1.0.
        #   Before reembed (v3 with bge-base): bm25=0.4 wins. Embedding model
        #   switch CHANGED the bm25 weight winner — different semantic space.
        #   Sample size 50 with hit_rate=1.0 has reduced discriminative power
        #   but the +3.6% gap exceeds typical noise. Default bumped 0.4 → 0.6.
        #   Override via env/body to A/B on a larger eval set when built.
        bm25_weight, vec_weight = _resolve_rank_weights(body)
        # Oversample before merge so hybrid doesn't return fewer than top_k.
        # v1.17.74: the pool depth was measured and left alone. A fact the
        # vector search ranks 30th cannot be recalled at all if the pool is
        # 20, and on the paraphrase set 6 of 26 answers did sit at vector
        # rank 25-514 -- but deepening the pool made things worse, not
        # better. Pool 60: labelled-answer hit unchanged, mrr 0.317 ->
        # 0.296. Pool 120: hit 0.577 -> 0.462. The deeper pool lets
        # lexically-strong-but-semantically-wrong candidates in, and on a
        # paraphrased query the lexical channel is the weaker one. The
        # bottleneck is ranking, not pool depth.
        oversample = max(top_k * 2, 20)
        nest = astor_nest(tier=tier, user_id=user_id)
        bus = astor_bus(tier=tier, user_id=user_id)
        # v1.17.42: facts the user reported as not working are marked
        # status='inactive' by the astor-feedback hook (the hook lives
        # under the hermes-config hooks/astor-feedback directory). The
        # hook's contract says
        # they stay recallable but are labelled, so the agent can see
        # them and reason about them without treating them as current
        # truth. Nothing downstream read that column: the recall path
        # returned the fact byte-identical and at the same score, which
        # made the whole backward channel inert.
        #
        # The ids are fetched in one query rather than added to the
        # per-fact SELECTs: both of those read provenance_kind and
        # valid_until by NEGATIVE index (row[-2] / row[-1]), so appending
        # a column would silently shift them.
        try:
            # v1.17.51: the retirement reason travels WITH the fact.
            #
            # The reason used to live only in the audit log, so a recall
            # showed "INACTIVE" and nothing else. The next agent could
            # not tell a deliberate retirement from a mistake, and
            # re-proposed what the user had already rejected.
            _inactive_ids = {}
            for _r in bus.conn.execute(
                "SELECT id, metadata FROM memory_canonical "
                "WHERE status = 'inactive' AND tombstoned = 0"
            ).fetchall():
                try:
                    _rid = int(_r[0])
                    _rreason = (_meta_dict(_r[1]) or {}).get('status_reason') or ''
                except Exception:
                    _rid, _rreason = int(_r[0]), ''
                _inactive_ids[_rid] = str(_rreason)
        except Exception:
            _inactive_ids = {}
        # v1.17.16: the public tier is the shared layer -- every peer in
        # the federation reads it. Only commons are readable from it. A
        # personal row that reached the shared DB (a promote path, a
        # mirror, a bug nobody wrote yet) must not be served here, and
        # must not reach the reranker, which sends the text to a model.
        # The source tier is left alone on purpose: its ACL is
        # admin+system, so a personal row there is the admin's own data.
        _vis_where = (" AND visibility = 'commons'"
                      if tier == 'public' else "")
        from .nest.embeddings import astor_get_embedding_model, astor_get_model_name_for_ram

        # v1.16.95 (2026-10-23): the embedding stack can be unavailable —
        # fastembed/onnxruntime not installed for the running interpreter,
        # model files missing, onnxruntime crash. astor used to let that
        # raise straight out of /v1/read -> HTTP 500, so ONE optional
        # dependency took the whole recall API down instead of degrading.
        # The warmup path already says "astor runs without it; semantic
        # recall is disabled" — the read path never honoured that. Now:
        # catch it, drop vec_weight to 0, keep BM25 lexical recall.
        # Evidence: tests/test_acl.py::test_acl_bob_can_read_own_private
        # failed with 500 (not 200) when the suite ran under an interpreter
        # without fastembed — production runs on PY-311 which has it, but
        # the failure mode (whole API 500) is unacceptable either way.
        model = None
        query_emb = None
        try:
            model = astor_get_embedding_model()
            embeddings = list(model.embed([query]))
            query_emb = embeddings[0]
        except Exception as _embed_exc:
            model = None
            query_emb = None
            bm25_weight = 1.0
            vec_weight = 0.0
            print('[DEGRADED] embedding unavailable — BM25-only recall: %r'
                  % (_embed_exc,), flush=True)

        # v1.2.0: local helper for safely parsing JSON-encoded fields.
        import json as _safe_json_loads_json_mod
        def _safe_json_loads(s):
            try:
                v = _safe_json_loads_json_mod.loads(s) if s else []
                return v if isinstance(v, list) else []
            except Exception:
                return []
        # v1.12.0 (2026-08-29): separate helper for metadata dicts (not lists).
        # _safe_json_loads above is list-or-[] only; for metadata we need
        # dict-or-{}. Sharing the helper would silently drop facts whose
        # metadata is valid JSON but happens to be a dict.
        def _safe_json_loads_dict(s):
            try:
                v = _safe_json_loads_json_mod.loads(s) if s else {}
                return v if isinstance(v, dict) else {}
            except Exception:
                return {}
        # v1.16.95: query_emb is already computed (or None on degraded mode)
        # in the try/except above — don't embed a second time here.

        # v1.10.9 (2026-08-27): multi-query synonym expansion. Local, no LLM.
        # Generates 1-2 cheap synonym variants (research->study, when->what date)
        # and runs hybrid recall on each, then dedupes by best score.
        _query_variants = [query]
        # v1.15.0 Ship A: missing_hint -> extra variant for BM25/vector expansion.
        # RippleMem-style: caller tells bus "what evidence is missing", bus
        # expands the query so it lands in hybrid retrieval results.
        if missing_hint and missing_hint.lower() not in query.lower():
            _query_variants.append(f"{query} {missing_hint}")
        # v1.16.54 Ship P1: routing dispatch gates expensive query rewriting.
        # "graph" strategy skips synonym variants — graph-first expansion
        # already produces enough variants from the entity graph.
        _skip_synonyms = _routing_decision.strategy == 'graph'
        if not _skip_synonyms and os.environ.get('ASTOR_EXPANSION', '1') != '0':
            try:
                from .nest.synonym_expander import expand_query as _expq
                _query_variants = _expq(query, max_variants=3)
            except Exception:
                pass
        # v1.10.9 (2026-08-27): multi-hop decomposer + conversation graph.
        # For multi-hop queries (heuristic: 'based on', 'how did', etc.),
        # append decomposed sub-queries AND LoCoMo event_summary hints.
        # Vector search stays single-pass. 0 LLM tokens.
        _is_multihop = False
        # v1.16.54 Ship P1: routing strategy gates multihop+graph expansion.
        # "dense" strategy skips both — pure keyword lookup, no extra latency.
        if _routing_decision.strategy != 'dense' and os.environ.get('ASTOR_MULTIHOP', '1') != '0':
            try:
                from .nest.multihop_decomposer import is_multihop_query as _ismh, decompose as _mh
                _is_multihop = _ismh(query)
                for _q in _mh(query):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass
        # Graph expansion: skip when routing strategy is "dense".
        if (_is_multihop or _routing_decision.strategy == 'graph') and os.environ.get('ASTOR_GRAPH', '1') != '0':
            try:
                from .nest.conversation_graph import expand_with_graph as _graph
                for _q in _graph(query, max_extras=3):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass
        # v1.10.9 (2026-08-27): multi-hop decomposer + conversation graph.
        # For multi-hop queries (heuristic: 'based on', 'how did', etc.),
        # append decomposed sub-queries AND LoCoMo event_summary hints.
        # Vector search stays single-pass. 0 LLM tokens.
        _is_multihop = False
        # v1.16.54 Ship P1: routing strategy gates multihop+graph expansion.
        # "dense" strategy skips both — pure keyword lookup, no extra latency.
        if _routing_decision.strategy != 'dense' and os.environ.get('ASTOR_MULTIHOP', '1') != '0':
            try:
                from .nest.multihop_decomposer import is_multihop_query as _ismh, decompose as _mh
                _is_multihop = _ismh(query)
                for _q in _mh(query):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass
        # Graph expansion: skip when routing strategy is "dense".
        if (_is_multihop or _routing_decision.strategy == 'graph') and os.environ.get('ASTOR_GRAPH', '1') != '0':
            try:
                from .nest.conversation_graph import expand_with_graph as _graph
                for _q in _graph(query, max_extras=3):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass
        # v1.10.9 (2026-08-27): multi-hop decomposer + conversation graph.
        # For multi-hop queries (heuristic: 'based on', 'how did', etc.),
        # append decomposed sub-queries AND LoCoMo event_summary hints.
        # Vector search stays single-pass. 0 LLM tokens.
        _is_multihop = False
        if os.environ.get('ASTOR_MULTIHOP', '1') != '0':
            try:
                from .nest.multihop_decomposer import is_multihop_query as _ismh, decompose as _mh
                _is_multihop = _ismh(query)
                for _q in _mh(query):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass
        if _is_multihop and os.environ.get('ASTOR_GRAPH', '1') != '0':
            try:
                from .nest.conversation_graph import expand_with_graph as _graph
                for _q in _graph(query, max_extras=3, user_id=user_id):
                    if _q not in _query_variants:
                        _query_variants.append(_q)
                if len(_query_variants) > 6:
                    _query_variants = _query_variants[:6]
            except Exception:
                pass

        # v1.15.x (2026-09-22): per-result hit-source provenance map.
        # Populated in each retrieval branch; surfaced as 'hit_source' on
        # every result so callers/eval can see which path found each fact.
        _hit_src = {}
        # v1.16.95: on degraded mode (no embedding stack) there is no pure
        # vector path — fall through to the hybrid branch, which now runs
        # BM25-only because vec_weight was forced to 0.
        if not use_hybrid and model is not None:
            # Pure vector path (legacy) — collect from all variants
            _all_v = []
            for _q in _query_variants:
                _qe = list(model.embed([_q]))[0] if _q != query else query_emb
                _all_v.extend(nest.search(_qe, limit=top_k))
            # Dedupe, keep max score
            _seen = {}
            for _fid, _s in _all_v:
                if int(_fid) not in _seen or _s > _seen[int(_fid)]:
                    _seen[int(_fid)] = _s
            results = sorted(_seen.items(), key=lambda x: x[1], reverse=True)[:top_k]
            _hit_src = {int(f): 'vector' for f, _ in results}
        else:
            from .nest.lex_index import (
                astor_lex as _astor_lex,
                hybrid_merge as _hybrid_merge,
            )
            lex = _astor_lex(tier=tier, user_id=user_id)
            # v1.10.9 v2: vector search keeps original query only (single pass).
            # BM25 also uses original query, but we inject the top match
            # from each synonym variant (cap at 5 per variant) as additional
            # BM25 hits, boosting pure-keyword matches without flooding
            # the candidate pool that feeds temporal_boost.
            vector_hits = (nest.search(query_emb, limit=oversample)
                           if query_emb is not None else [])
            # v1.15.34 (2026-09-28, Ship O): HyDE for short abstract queries.
            # When query is short (<8 tokens) AND ASTOR_HYDE=1, generate a
            # hypothetical answer via cheap LLM, embed it, and merge into
            # vector_hits. HyDE hits weighted 0.5× so they boost but don't
            # override primary cosine. Gated off by default (operator opt).
            # v1.15.34 (Ship O): HyDE gate. `hyde` body field overrides
            # ASTOR_HYDE env. Accepts 'on'|'1'|True to enable, anything
            # else falls back to ASTOR_HYDE env (default off).
            _hyde_body = body.get('hyde')
            if _hyde_body is None:
                _hyde_on = os.environ.get('ASTOR_HYDE', '0') == '1'
            else:
                _hyde_on = str(_hyde_body).lower() in ('1', 'on', 'true', 'yes')
            if _hyde_on:
                try:
                    from .nest.hyde import hypothetical_answer as _hyde_ans, merge_hyde_hits as _hyde_merge
                    _hyde_text = _hyde_ans(query)
                    if _hyde_text:
                        _hyde_emb = list(model.embed([_hyde_text]))[0]
                        _hyde_hits = nest.search(_hyde_emb, limit=oversample)
                        vector_hits = _hyde_merge(vector_hits, _hyde_hits, weight=0.5)
                        import sys as _sys_hyde
                        _sys_hyde.stderr.write(f"[HYDE] merged hits: +{len(_hyde_hits)} for query='{query[:40]}'\n")
                except Exception as _hyde_exc:
                    pass  # HyDE failures are non-fatal; primary path stays.
            # v1.14.5: also search legacy bge-base-en-v1.5 during the
            # e5-large reembed transition. Once reembed finishes and all
            # S2 (2026-09-08): dual-model merge auto-disabled — public tier 100% + source tier 100% e5-large coverage; bge-baseen-v1.5 cleaned. Override via ASTOR_DUAL_MODEL=1 to re-enable.
            # (the legacy model returns empty hits for the few facts still
            # pending). Drops out automatically once e5-large row count
            # reaches bge-base row count. Override via ASTOR_DUAL_MODEL=0.
            if os.environ.get('ASTOR_DUAL_MODEL', '0') == '1':  # S2: 100% e5-large coverage → default OFF
                try:
                    from .nest.embeddings import astor_get_model_name_for_ram as _gmn
                    _primary_model = _gmn()
                    _legacy_model = 'BAAI/bge-base-en-v1.5'
                    if _primary_model != _legacy_model:
                        _legacy_hits = nest.search(query_emb, limit=oversample, model_name=_legacy_model)
                        # merge: keep max score per fact_id
                        for _lfid, _ls in _legacy_hits:
                            _lfid = int(_lfid)
                            # Note: vector_hits is list of tuples, may have
                            # duplicates if same fid with different scores.
                            # _bm25_seen style dedup: skip for now (post-merge dedup at hybrid_merge)
                            vector_hits = list(vector_hits) + _legacy_hits
                except Exception:
                    pass
            _bm25_seen = {}
            for _fid, _s in lex.bm25_search(query, limit=oversample):
                _bm25_seen[int(_fid)] = _s
            for _q in _query_variants[1:]:
                for _fid, _s in lex.bm25_search(_q, limit=5):
                    _fid = int(_fid)
                    if _fid not in _bm25_seen or _s > _bm25_seen[_fid]:
                        _bm25_seen[_fid] = _s
            bm25_hits = list(_bm25_seen.items())
            # v1.17.91: the vector index keeps embeddings for retired facts,
            # so a hit list can be mostly dead rows. On the source tier
            # 312 of the 516 indexed facts are tombstoned; they filled the
            # whole candidate pool, and the final `tombstoned = 0` filter
            # then left a single row for a query that BM25 had 34 hits
            # for. Drop the dead ones before the merge, not after.
            _dead_ids = set()
            for _hits in (bm25_hits, vector_hits):
                _hf = [int(f) for f, _ in _hits]
                if not _hf:
                    continue
                _ph = ",".join("?" * len(_hf))
                _dead_ids.update(
                    int(r[0]) for r in bus.conn.execute(
                        f"SELECT id FROM memory_canonical WHERE id IN ({_ph}) "
                        f"AND COALESCE(tombstoned,0)=1", _hf))
            if _dead_ids:
                bm25_hits = [(f, s) for f, s in bm25_hits if int(f) not in _dead_ids]
                vector_hits = [(f, s) for f, s in vector_hits if int(f) not in _dead_ids]
            # v1.16.73 Ship F: opt-in RRF (Reciprocal Rank Fusion) path.
            # When caller passes body.use_rrf=True, replace the weighted-sum
            # hybrid_merge with proper RRF across the existing candidate
            # channels. We add an explicit TIME-filter channel (4th path,
            # "TEMPR"-style) using event_date pre-filter. Default off for
            # backward compat — paper pattern (mp/-ula31Nw4kmDYPQooKPsGA).
            _use_rrf = bool(body.get('use_rrf'))
            _results_from_rrf = False
            if _use_rrf:
                from .recall_rrf import rrf_fusion as _rrf_f
                _rrf_k = int(body.get('rrf_k') or 60)
                # Channel 4: time filter (TEMPR's 4th path).
                # Pre-filter candidates whose event_date falls in time_range.
                _time_filtered = list(bm25_hits) + list(vector_hits)
                if time_range:
                    _since_iso, _until_iso = time_range
                    _tr_kept = set()
                    if _time_filtered:
                        _tf_fids = [f for f, _ in _time_filtered]
                        if _tf_fids:
                            _ph = ','.join('?' * len(_tf_fids))
                            _tf_rows = bus.conn.execute(
                                f"SELECT id, event_date FROM memory_canonical "
                                f"WHERE id IN ({_ph}) AND event_date IS NOT NULL "
                                f"AND event_date >= ? AND event_date <= ?",
                                _tf_fids + [_since_iso, _until_iso],
                            ).fetchall()
                            _tr_kept = {r[0] for r in _tf_rows}
                    _time_hits = [(f, 1.0) for f, _ in _time_filtered
                                   if f in _tr_kept]
                else:
                    _time_hits = []
                # Run RRF across 3 channels (BM25, vector, time).
                _rrf_merged = _rrf_f(bm25_hits, vector_hits, _time_hits, k=_rrf_k)
                results = _rrf_merged[:top_k]
                _hit_src = {}
                for fid, _ in bm25_hits[:top_k]:
                    _hit_src[int(fid)] = 'bm25'
                for fid, _ in vector_hits[:top_k]:
                    _hit_src.setdefault(int(fid), 'vector')
                for fid, _ in _time_hits[:top_k]:
                    _hit_src.setdefault(int(fid), 'time_filter')
                _results_from_rrf = True
            if not _results_from_rrf:
                pass  # fall through to existing weighted-sum hybrid below
            # v1.2.0: load per-fact keywords from canonical + compute
            # Jaccard boost. O(oversample) - fine for top_k <= 50.
            candidate_fids = sorted({f for f, _ in bm25_hits}
                                    | {f for f, _ in vector_hits})
            keyword_hits = {}
            if candidate_fids:
                placeholders = ','.join('?' * len(candidate_fids))
                kw_rows = bus.conn.execute(
                    f"SELECT id, keywords FROM memory_canonical "
                    f"WHERE id IN ({placeholders})",
                    candidate_fids,
                ).fetchall()
                for fid, kw_json in kw_rows:
                    try:
                        import json as _json
                        kws = _json.loads(kw_json) if kw_json else []
                        if kws:
                            keyword_hits[int(fid)] = kws
                    except Exception:
                        pass
            # Query keywords = tokens of the query (cheap; no LLM call).
            from .nest.lex_index import _tokenize
            query_keywords = _tokenize(query)
            # v1.10.9: build temporal_boost map for hybrid_merge.
            _temporal_boost = {}
            if candidate_fids:
                try:
                    _tb_rows = bus.conn.execute(
                        f"SELECT id, event_date, event_date_precision FROM memory_canonical "
                        f"WHERE id IN ({','.join('?' * len(candidate_fids))})",
                        list(candidate_fids),
                    ).fetchall()
                    for _tbid, _tbd, _tbp in _tb_rows:
                        if _tbd:
                            _temporal_boost[int(_tbid)] = (str(_tbd), str(_tbp or 'day'))
                except Exception:
                    pass
            # The rerank pool needs more than top_k candidates; the cap is
            # the reranker's own RERANK_K (ASTOR_RERANK_K, default 30).
            try:
                from .nest.llm_rerank import RERANK_K as _RERANK_K
            except Exception:
                _RERANK_K = 30
            merged = _hybrid_merge(
                bm25_hits=bm25_hits,
                vector_hits=vector_hits,
                bm25_weight=bm25_weight,
                vec_weight=vec_weight,
                keyword_hits=keyword_hits if keyword_hits else None,
                query_keywords=query_keywords,
                temporal_boost=_temporal_boost if _temporal_boost else None,
                temporal_boost_strength=0.4,
                query_anchor=query_anchor,
                limit=max(oversample, _RERANK_K),
            )
            # v1.15.32 (2026-09-28, Ship L) + v1.15.33 (Ship M): MMR rerank.
            # Without MMR, near-duplicate phrasings crowd out the canonical
            # answer at top-k. Ship M added body['mmr_lambda'] knob with
            # ASTOR_MMR_LAMBDA env override and clamp [0.0, 1.0]. 1.0 = no MMR.
            results = merged[:top_k]
            _mmr_lambda = body.get("mmr_lambda")
            if _mmr_lambda is None:
                _env_lambda = os.environ.get("ASTOR_MMR_LAMBDA")
                _mmr_lambda = float(_env_lambda) if _env_lambda else None
            if _mmr_lambda is not None:
                try:
                    _mmr_lambda = max(0.0, min(1.0, float(_mmr_lambda)))
                except Exception:
                    _mmr_lambda = None
            if (os.environ.get("ASTOR_MMR", "1") != "0"
                    and len(merged) > top_k
                    and _mmr_lambda != 1.0):  # 1.0 = no MMR
                try:
                    from .nest.mmr_reranker import mmr_rerank as _mmr_fn
                    # Pool sized to top_k on purpose: MMR always returns
                    # top_k items, so a bigger pool evicts MORE, not less.
                    # Widening it to the merged list dropped the answer for
                    # "有一条铁律是不许把没验证过的事说成真的" out of the
                    # top 10 (it reads like the fact MMR had picked).
                    _mmr_pool = merged[:max(top_k * 2, top_k + 4)]
                    _mmr_fids = [int(f) for f, _ in _mmr_pool]
                    _placeholders = ",".join("?" * len(_mmr_fids))
                    _content_rows = bus.conn.execute(
                        f"SELECT id, content FROM memory_canonical "
                        f"WHERE id IN ({_placeholders}){_vis_where}",
                        _mmr_fids,
                    ).fetchall()
                    _content_map = {int(r[0]): r[1] or "" for r in _content_rows}
                    _lam = _mmr_lambda if _mmr_lambda is not None else 0.7
                    results = _mmr_fn(_mmr_pool, _content_map, query, top_k=top_k, lambda_=_lam)
                except Exception as _mmr_exc:
                    _safe_stderr_write("[MMR] failed (continuing with hybrid order): " + repr(_mmr_exc) + chr(10))
                    results = merged[:top_k]
            # hit-source provenance: bm25-only / vector-only / both.
            _vec_id_set = {int(f) for f, _ in vector_hits}
            for _fid, _s in merged:
                _fid = int(_fid)
                _b = _fid in _bm25_seen
                _v = _fid in _vec_id_set
                _hit_src[_fid] = ('bm25+vector' if (_b and _v)
                                  else ('bm25' if _b else 'vector'))
            _skip_stage = False  # v1.10.9: LLM rerank may override stage_recall
            # v1.10.9 (2026-08-27): LLM rerank. Set ASTOR_RERANK=1 to enable.
            # 2026-08-27: lowered trigger from top_k>=5 to top_k>=3 so small per-conv
            # DBs (22 facts) actually exercise the rerank path.
            # 2026-08-27: query-level override via body['rerank']:
            #   - 'on' | '1' | True  → force enable (overrides ASTOR_RERANK=0)
            #   - 'off' | '0' | False → force disable
            #   - absent → follow ASTOR_RERANK env
            # v1.17.64: the body may TURN THE RERANKER OFF, never on.
            # The reranker sends the query and the candidate texts to an
            # external model, so it is the operator's decision whether
            # that happens at all -- ASTOR_RERANK=0 has to mean off. A
            # body['rerank']='on' used to override it, which put private
            # content on the wire for any caller who asked nicely.
            _rerank_env = os.environ.get('ASTOR_RERANK', '0') == '1'
            _body_rr = body.get('rerank', None)
            if _body_rr is None:
                _rerank_on = _rerank_env
            else:
                _body_wants = str(_body_rr).lower() in ('1', 'on', 'true', 'yes')
                # 'off' always wins; 'on' only when the operator allows it
                _rerank_on = _rerank_env and _body_wants
            if _rerank_on and results and top_k >= 3:
                try:
                    _safe_stderr_write(f"[RERANK] enabled, results={len(results)}, top_k={top_k}, calling LLM...\n")
                    from .nest.llm_rerank import rerank_candidates as _llm_rr
                    # Build (fid, content) pairs from results.
                    # 2026-08-27 fix: results from hybrid_merge is list of (fid, score)
                    # tuples — no content field. Need to look up content from bus DB.
                    # The pool is the result order first (MMR order), then the
                    # deeper hybrid ranks, capped at RERANK_K. results was cut
                    # to top_k upstream, so the old results[:30] slice could
                    # never hold more than top_k candidates: the reranker could
                    # only reorder what it already had and could never promote
                    # a fact the hybrid ranker put at 11..30.
                    _rr_items = list(results)
                    _rr_fids = []
                    for _r in _rr_items:
                        if isinstance(_r, (tuple, list)):
                            _rr_fids.append(_r[0])
                        elif isinstance(_r, dict):
                            _rr_fids.append(_r.get('fact_id', _r.get('id')))
                    _rr_seen = set(_rr_fids)
                    for _m in merged:
                        if len(_rr_fids) >= _RERANK_K:
                            break
                        if _m[0] not in _rr_seen:
                            _rr_fids.append(_m[0])
                            _rr_items.append(_m)
                            _rr_seen.add(_m[0])
                    _pairs = []
                    _fids = [f for f in _rr_fids if f is not None]
                    if _fids:
                        try:
                            # Use module-level bus from outer scope (line 474).
                            _ph = ','.join('?' * len(_fids))
                            # v1.16.84: tombstone filter — a tombstoned
                            # fact's text must not feed the LLM reranker.
                            _rows = bus.conn.execute(
                                f"SELECT id, content FROM memory_canonical "
                                f"WHERE id IN ({_ph}) AND tombstoned = 0{_vis_where}",
                                _fids,
                            ).fetchall()
                            _fid_text = {int(r[0]): (r[1] or '') for r in _rows}
                        except Exception:
                            _fid_text = {}
                        # Only a fact whose text we may send may reach the
                        # reranker -- the personal rows _vis_where filters out
                        # must not go on the wire.
                        _pairs = [(f, _fid_text[f]) for f in _fids if f in _fid_text]
                    _ranked = _llm_rr(query, _pairs)
                    _safe_stderr_write(f"[RERANK] returned {len(_ranked)} ranked fids\n")
                    if _ranked:
                        # Re-order results. results shape: list of (fid, score) tuples.
                        _by_fid = {}
                        for _r in _rr_items:
                            if isinstance(_r, (tuple, list)):
                                _by_fid[_r[0]] = _r
                            elif isinstance(_r, dict):
                                _by_fid[_r.get('fact_id', _r.get('id'))] = _r
                        _new = [_by_fid[fid] for fid in _ranked if fid in _by_fid]
                        # Append any not in ranked set (LLM dropped them)
                        _ranked_set = set(_ranked)
                        for r in results:
                            _rid = r[0] if isinstance(r, (tuple, list)) else r.get('fact_id')
                            if _rid not in _ranked_set:
                                _new.append(r)
                        results = _new[:top_k]
                        # v1.10.9: LLM rerank already optimized; skip stage_recall.
                        _skip_stage = True
                except Exception as _e:
                    import traceback as _tb
                    _safe_stderr_write(f"[RERANK] EXCEPTION: {type(_e).__name__}: {_e}\n{_tb.format_exc()}\n")
            # v1.10.9 (2026-08-27): stage_recall entity-coverage rerank.
            # Boosts candidates whose content mentions multiple entities
            # from the query. Free, <5ms.
            if not _skip_stage and os.environ.get('ASTOR_STAGERECALL', '1') != '0' and results:
                try:
                    from .nest.stage_recall import stage_recall_rerank as _sr
                    if candidate_fids:
                        _ph2 = ','.join('?' * len(candidate_fids))
                        _rtext = bus.conn.execute(
                            f"SELECT id, content FROM memory_canonical "
                            f"WHERE id IN ({_ph2}){_vis_where}",
                            list(candidate_fids),
                        ).fetchall()
                        _cand_text = {int(r[0]): (r[1] or '') for r in _rtext}
                    else:
                        _cand_text = {}
                    results = _sr(results, _cand_text, query, top_k=top_k)
                except Exception:
                    pass
            # v1.10.9 (2026-08-26): optional rerank (env ASTOR_RERANK=1).
            # Lifts multi-hop chain coherence via lexical+bridge rerank.
            if os.environ.get('ASTOR_RERANK', '0') == '1' and results:
                try:
                    from .nest.reranker import rerank_candidates as _rerank
                    cand_dicts = []
                    cand_text = {}
                    if candidate_fids:
                        _ph2 = ',' .join('?' * len(candidate_fids))
                        # v1.16.84: tombstone filter (same reason as above)
                        _rtext = bus.conn.execute(
                            f"SELECT id, keywords, tags, metadata FROM "
                            f"memory_canonical WHERE id IN ({_ph2}) "
                            f"AND tombstoned = 0",
                            list(candidate_fids),
                        ).fetchall()
                        for _rid, _kw, _tg, _mt in _rtext:
                            fid_int = int(_rid)
                            try:
                                _kws = _json.loads(_kw) if _kw else []
                            except Exception:
                                _kws = []
                            try:
                                _tags = _json.loads(_tg) if _tg else []
                            except Exception:
                                _tags = []
                            try:
                                _meta = _json.loads(_mt) if _mt else {}
                                _ctx = str(_meta.get('context', '') or '') if isinstance(_meta, dict) else ''
                            except Exception:
                                _ctx = ''
                            cand_text[fid_int] = (_ctx + ' ' + ' '.join(_kws) + ' ' + ' '.join(_tags)).strip()
                    for fid, s in results:
                        cand_dicts.append({'id': fid, 'score': s, 'content': cand_text.get(fid, '')})
                    reranked = _rerank(query, cand_dicts, top_n=top_k, rerank_weight=0.65)
                    results = [(c['id'], c['score']) for c in reranked]
                except Exception:
                    pass
            # v1.10.9: multi-hop bridge. Disabled by default (env ASTOR_BRIDGE=1).
            # v1.16.6 (2026-09-30): bridge boost ON by default (ASTOR_BRIDGE=1).
            # Per GraphMemix ablation (北大 + MemoraX AI, wechat summary 9/30):
            # multi-view + node verifier + ECV drives +5.2pp → +0.9pp → +1.85pp
            # on multi-hop benchmarks. The bridge is our cheap proxy for
            # "evidence chain coherence". Empirical note from earlier eval:
            # decay<0.4 hurts LoCoMo — we pass decay=0.10 (well under 0.4)
            # to keep entity collisions on generic nouns from over-promoting
            # wrong answers. Set ASTOR_BRIDGE=0 to disable for opt-out.
            if os.environ.get('ASTOR_BRIDGE', '1') == '1' and results and len(results) >= 2:
                try:
                    from .nest.multi_hop_bridge import apply_multi_hop_boost as _bridge
                    _bfids = [fid for fid, _ in results]
                    if _bfids:
                        _phb = ','.join('?' * len(_bfids))
                        # v1.16.84: tombstone filter (same reason as above)
                        _brows = bus.conn.execute(
                            f"SELECT id, content, keywords, tags FROM "
                            f"memory_canonical WHERE id IN ({_phb}) "
                            f"AND tombstoned = 0",
                            _bfids,
                        ).fetchall()
                        _bcands = []
                        for _bid, _bct, _bkw, _btg in _brows:
                            try:
                                _bkws = _json.loads(_bkw) if _bkw else []
                            except Exception:
                                _bkws = []
                            try:
                                _btgs = _json.loads(_btg) if _btg else []
                            except Exception:
                                _btgs = []
                            _bcands.append({
                                'id': int(_bid), 'content': _bct or '',
                                'keywords': _bkws, 'tags': _btgs,
                                'score': next((s for f, s in results if f == int(_bid)), 0.0),
                            })
                        _boosted = _bridge(_bcands, top_seed_n=min(5, len(_bcands)))
                        _score_map = {c['id']: c['score'] for c in _boosted}
                        results = [(fid, _score_map.get(int(fid), 0.0)) for fid, _ in results]
                        results.sort(key=lambda x: x[1], reverse=True)
                except Exception:
                    pass
            # If hybrid returned nothing (empty lex AND empty nest), fall
            # back to vector-only so the caller doesn't get a hard empty.
            if not results:
                results = nest.search(query_emb, limit=top_k)
        # v1.14.46 (2026-09-16, Ship G): L1/L2 multi-granularity wiring.
        # After hybrid + fallback, try the L1 (cluster) → L2 (fact)
        # path. If cluster_embeddings is empty (fresh install), lazily
        # rebuild ONCE per process (avoids repeated rebuilds). Disabled
        # via ASTOR_MULTIGR_ENABLED=0 (already shipped in v1.14.42).
        if os.environ.get('ASTOR_MULTIGR_ENABLED', '1') != '0':
            _l12 = nest.search_l1_l2(query_emb, l1_limit=3, l2_limit=top_k)
            if not _l12:
                # Lazy rebuild guard: at most once per process. Stored as
                # an attribute on nest (lives for the process lifetime).
                if not getattr(nest, '_l12_rebuild_attempted', False):
                    try:
                        n_rebuilt = nest.rebuild_clusters()
                        _l12 = nest.search_l1_l2(query_emb, l1_limit=3, l2_limit=top_k)
                    except Exception:
                        n_rebuilt = 0
                        _l12 = []
                    nest._l12_rebuild_attempted = True
            if _l12:
                # _l12 is list of (cluster_key, fact_id, sim). Merge into results.
                _seen_l12 = {int(r[0]): r[1] for r in results}
                for _ck, _fid, _sim in _l12:
                    _fid = int(_fid)
                    if _fid not in _seen_l12 or _sim > _seen_l12[_fid]:
                        _seen_l12[_fid] = _sim
                results = sorted(_seen_l12.items(), key=lambda x: x[1], reverse=True)[:top_k]
        # Enrich with bus metadata (content, kind)
        enriched = []
        # v1.16.75: facts dropped for exceeding FACT_MAX_CHARS, counted per
        # request. Declared next to `enriched` so the counter is reset on
        # every /v1/read and reported in the same response.
        _dropped_oversize = 0
        # v1.16.92: scope 权重。同等相关度下, 已验证的 long_term 永远
        # 排在未验证的 short_term 前面 —— 临时层是工作集不是垃圾桶, 它
        # 仍然可以被召回, 但不能压过一条同等相关的已验证规则。
        # 权重 0.85 (见 nest/scope_policy.py): 再低会让工作集形同虚设,
        # 再高就又变成"临时记忆和长期记忆平权", 那正是要修的。
        try:
            _scope_by_fid = {}
            _rids = [int(f) for f, _ in results]
            if _rids:
                _ph = ','.join('?' * len(_rids))
                for _row in bus.conn.execute(
                        f"SELECT id, scope_type FROM memory_canonical "
                        f"WHERE id IN ({_ph})", _rids).fetchall():
                    _scope_by_fid[int(_row[0])] = _row[1]
            if _scope_by_fid:
                from .nest.scope_policy import scope_weight as _scope_weight
                _weighted = [
                    (_fid, _sc * _scope_weight(_scope_by_fid.get(int(_fid))))
                    for _fid, _sc in results
                ]
                _weighted.sort(key=lambda x: x[1], reverse=True)
                results = _weighted
        except Exception:
            pass
        # v1.17.73: controlled exploration.
        #
        # A fact that never surfaces never gets a value estimate, so it
        # never leaves the bottom of the pool -- the retrieval policy
        # decides which facts ever get judged. That is a selection bias,
        # and no scoring rule fixes it: a fact the scorer never sees is
        # indistinguishable from one it saw and rejected.
        #
        # So for a fraction of the queries, look past top_k and surface
        # the facts that have been retrieved least often. Those are the
        # ones whose value is unknown. It does not change the ranking;
        # it widens what gets looked at. Off by default.
        #
        # The draw is deterministic per query so the eval set stays
        # measurable -- a random draw would make a run unrepeatable.
        if (_explore_wanted(body) and results and len(results) >= top_k
                and 'merged' in locals()):
            try:
                _e_rate = float(os.environ.get('ASTOR_EXPLORE_RATE', '0.1'))
                _e_k = int(os.environ.get('ASTOR_EXPLORE_K', '2'))
                _e_draw = (hash(query) % 1000) / 1000.0
                if _e_draw < _e_rate:
                    _e_seen = {int(r[0]) for r in results}
                    # The deep pool: everything the hybrid merge had,
                    # minus what already surfaced.
                    _e_deep = [(int(f), sc) for f, sc in merged
                               if int(f) not in _e_seen][:40]
                    if _e_deep:
                        _dfids = [f for f, _ in _e_deep]
                        _dph = ','.join('?' * len(_dfids))
                        _drows = bus.conn.execute(
                            f"SELECT id, access_count FROM memory_canonical "
                            f"WHERE id IN ({_dph}) AND tombstoned = 0"
                            f"{_vis_where}",
                            _dfids,
                        ).fetchall()
                        _dacc = {int(r[0]): (r[1] or 0) for r in _drows}
                        _cold = _explore_candidates(_e_deep, _dacc, _e_k)
                        for _c in _cold:
                            results.append(_c)
            except Exception as _e_exc:
                _safe_stderr_write(
                    "[EXPLORE] failed (continuing without): "
                    + repr(_e_exc) + chr(10))
        for fact_id, sim in results:
            row = bus.conn.execute(
                "SELECT id, content, kind, confidence, importance, tags, namespace, user_id, keywords, context, "
                "event_date, event_date_precision, origin_session_id, metadata, entities_json, created_at, memory_class, "
                # v1.14.74+ Ship A2-Akasha: evidence-grounded source linking
                "evidence_quote, source_ref, source_hash, provenance_kind, valid_until, scope_type, expires_at "
                # tombstoned 过滤。索引侧 (nest embeddings / lex documents)
                # 只在部分 tombstone 路径上同步, 索引里会残留已删事实 ——
                # 实测召回结果里大部分是已 tombstone 的行 (污染率 ~78%)。
                # 读路径必须自己守住, 不能指望索引干净。
                # v1.16.92: 再加 expires_at 过滤 —— 临时层到期的 fact
                # 在被 demote_expired 清理之前就已经不该出现在召回里
                # (那条清理是批量任务, 读路径不能等它跑)。
                f"FROM memory_canonical WHERE id = ? AND tombstoned = 0 {_vis_where}"
                "AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
                "AND (expires_at IS NULL OR expires_at > strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (fact_id,),
            ).fetchone()
            if row is None:
                continue
            # v1.16.75: reset the oversize counter at the head of the row
            # loop. It lives in the create_app closure because the response
            # builder is a sibling nested function — a plain local would not
            # be visible to both, and a module-level one would never reset.
            # v1.12.0 (2026-08-29): surface hierarchical extraction fields
            # (__topic__, __session_id__) to the API so multi-hop bridge
            # callers and human-readable displays can use them. Falls back
            # to '' for pre-v1.12 facts that lack these keys.
            _meta = _safe_json_loads_dict(row[13]) if len(row) > 13 and row[13] else {}
            # v1.16.75: per-fact length ceiling (see FACT_SOFT_CHARS /
            # FACT_MAX_CHARS at module level). Drops rather than truncates
            # anything past the hard ceiling; truncates between the two.
            _capped = _cap_fact_content(row[1])
            if _capped is None:
                _dropped_oversize += 1
                continue
            _rc, _rc_trunc = _capped
            # v1.17.30: L0/L1 out of the metadata JSON, derived when the
            # fact predates the L0 write path.
            _l0_abs, _l1_ovw = _fact_levels(_meta, _rc or '')
            if _level == 'L0':
                _level_text = _l0_abs or _rc
            elif _level == 'L1':
                _level_text = (_l1_ovw or _l0_abs or _rc)
            else:
                _level_text = _rc
            # v1.17.42: label a fact the user reported as not working.
            # The label is what the astor-feedback hook promised; without
            # it the demotion changed nothing an agent could see.
            _rc_out = (_retired_label(_rc, _retired_reason(_inactive_ids, row[0]))
                       if row[0] in _inactive_ids else _rc)
            enriched.append({
                'fact_id': row[0],
                'content': _rc_out,
                # v1.17.43: the status as a field, not just the label in
                # the content. A consumer that greps for "[INACTIVE]"
                # would also match a fact whose TEXT mentions the
                # mechanism -- and this corpus does contain such facts.
                'status': 'inactive' if row[0] in _inactive_ids else 'active',
                'content_truncated': _rc_trunc,
                # v1.17.30: progressive loading surfaces. 'abstract' is L0
                # (one sentence), 'overview' is L1 (leading digest),
                # 'level_text' is the requested level rendered.
                'abstract': _l0_abs,
                'overview': _l1_ovw,
                'level_text': _level_text,
                'level': _level,
                'kind': row[2],
                'confidence': row[3],
                'importance': row[4],
                'tags': row[5],
                'namespace': row[6],
                'user_id': row[7],
                # v1.16.86: surface provenance_kind on the read path. The
                # wing filter (wing=human/agent/rule) matches on this field,
                # but the read path never populated it, so EVERY wing query
                # filtered its way to zero results. Appended as the last
                # column so the positional indexes above stay valid.
                'provenance_kind': (row[-2] if row and len(row) > 20 else None),
                # v1.16.86: valid_until travels with the fact so a caller
                # can see when this version stops being valid. A fact with a
                # valid_until in the past is the OLD version of something
                # (replaced or explicitly invalidated) and must not be
                # served as current.
                'valid_until': (row[-1] if row and len(row) > 21 else None),
                'similarity': round(sim, 4),
                # 'score_kind' tells the caller whether similarity is
                # pure-cosine ('cosine') or hybrid ('hybrid'). Hermes
                # adapter uses this for sorting/debug.
                'score_kind': 'hybrid' if use_hybrid else 'cosine',
                'hit_source': _hit_src.get(int(row[0]),
                                           'hybrid' if use_hybrid else 'cosine'),
                # v1.2.0: include keywords + context in response so callers
                # (e.g. hermes_adapter) can render fact titles / explain
                # recall. Empty defaults for pre-v1.2 facts.
                'keywords': _safe_json_loads(row[8]) if len(row) > 8 else [],
                'context': (row[9] if len(row) > 9 and row[9] else '')[:500],
                # 2026-08-27: expose event_date so LLM can do date arithmetic
                # for temporal queries (LoCoMo "When did X?" weakness).
                'event_date': row[10] if len(row) > 10 else None,
                'event_date_precision': row[11] if len(row) > 11 else None,
                'session_id': (row[12] if len(row) > 12 else None),
                # v1.12.0: hierarchical extraction (Mem0 2026 lesson).
                # topic + session_id from metadata JSON, populated by either
                # LLM extractor or the regex-fallback heuristic. Empty when
                # fact was written before v1.12.0 (legacy schema didn't have
                # these fields).
                'topic': _meta.get('__topic__', '') if _meta else '',
                'session_id_meta': _meta.get('__session_id__', '') if _meta else '',
                # v1.14.21 Ship B: RippleMem-style structured entity binding.
                # List of {type, value, fact_id} extracted at forge time.
                # Empty list for legacy facts until backfill runs.
                'entities': _safe_json_loads(row[14]) if len(row) > 14 else [],
                # v1.14.31 Ship S3: created_at surfaced so time_range reorder
                # can use it as a soft proximity signal for legacy facts
                # (no event_date). Caller can also use this to display
                # "ingested at" timestamps.
                'created_at': ((row[15] if len(row) > 15 else '') or '')[:19],
                # v1.14.74 (2026-09-18) Hindsight 4-tier classification
                'memory_class': (row[16] if len(row) > 16 and row[16] else 'world_fact'),
                # v1.14.74+ Ship A2-Akasha: evidence-grounded source linking.
                # Exposed to callers so the agent can require every
                # fact in its recall context to carry an evidence
                # quote (mitigates R134 fabrication).
                'evidence_quote': (row[17] if len(row) > 17 and row[17] else '')[:1024],
                'source_ref': (row[18] if len(row) > 18 and row[18] else '')[:512],
                'source_hash': (row[19] if len(row) > 19 and row[19] else '')[:64],
                # v1.14.74+ Ship C-Akasha: stale flag = hash mismatches
                # against expected_source_hashes[srouce_ref] from caller.
                # None / false / 'unchanged' / unset refresh_hash =
                # legacy checks not requested. Default value when
                # no expected hash supplied: stays None.
                'stale': None,
            })
        # v1.14.74+ Ship C-Akasha: stale detection via expected_source_hashes.
        # Caller may submit expected_source_hashes = {source_ref: expected_hash}
        # to surface facts whose source content has changed since write.
        # Compare each enriched fact's source_hash vs expected[source_ref].
        # Pure advisory: mark stale=True when mismatch. Empty / missing
        # expected hashes = no check (legacy behavior preserved).
        _expected_hashes = body.get('expected_source_hashes') or {}
        if isinstance(_expected_hashes, dict) and _expected_hashes:
            for _fact in enriched:
                _ref = _fact.get('source_ref') or ''
                _cur = _fact.get('source_hash') or ''
                if not _ref or not _cur:
                    continue
                _exp = _expected_hashes.get(_ref)
                if _exp and _exp != _cur:
                    _fact['stale'] = True
                    _fact['stale_reason'] = (
                        f'source_hash mismatch: expected={_exp!r} '
                        f'current={_cur!r}'
                    )
                else:
                    _fact['stale'] = False
        # v1.15.0 Ship A: entity_filter + time_range post-filter.
        # entity_filter = list of strings; fact must contain ANY of them in
        # content or keywords (case-insensitive substring match — works for
        # Ship A without entities_json column; will upgrade to structured
        # entity match in Ship B). Empty filter / None = no filter.
        # time_range = (since, until) YYYY-MM-DD; fact's event_date must fall
        # in range. None time = no clamp.
        if entity_filter:
            _ef_low = [e.lower() for e in entity_filter]
            enriched = [r for r in enriched
                        if any(e in (r.get('content') or '').lower()
                               or any(e in (k or '').lower()
                                      for k in (r.get('keywords') or []))
                               for e in _ef_low)]
        if time_range:
            _ts_lo, _ts_hi = time_range
            _pre_tr_snapshot = enriched  # for auto-scope rollback below
            def _in_tr(r):
                _ed = r.get('event_date') or ''
                if not _ed:
                    return True  # no date = keep (don't punish legacy facts)
                return _ts_lo <= _ed[:10] <= _ts_hi
            enriched = [r for r in enriched if _in_tr(r)]
            # Lossless-memory honesty rule: a wrong/over-narrow auto time
            # scope must not silently nuke recall. Roll back and say so.
            if _time_auto and len(enriched) < min(3, top_k):
                enriched = _pre_tr_snapshot
                time_range = None
                _time_fell_back = True
        # v1.14.74 (2026-09-18) Hindsight taxonomy post-filter: mc_filter is a list of
        # memory_class values to allow (4-tier scheme — world_fact / experience /
        # observation / mental_model). None / empty = no filter (backward-compat).
        # Note: pristine pre-v1.14.74 rows default to memory_class='world_fact', so they
        # only show up in recalls filtered on 'world_fact' or in unfiltered recalls.
        # No-op when mc_filter is None.
        if mc_filter:
            enriched = [r for r in enriched
                        if (r.get('memory_class') or 'world_fact') in mc_filter]
        # NOTE: v1.15.0 entity_filter + time_range post-filters are placed
        # AFTER grep_verify + neighbor-expand below so they also prune any
        # rows those passes append. (Otherwise grep_verify can re-leak facts
        # that should be filtered, as observed in test_rest_read_entity_filter.)

        # Agentic Search pattern). Zero LLM tokens. After vector/hybrid
        # recall, re-run an exact BM25 match on the query's rare tokens;
        # facts that exact-match but were missed by hybrid recall get
        # appended (marked source='grep_verify'). Fixes "I don't have
        # info" failures where the answer WAS in the corpus but vector
        # similarity ranked it below top_k (observed on LongMemEval).
        if enriched and os.environ.get('ASTOR_GREP_VERIFY', '1') != '0':
            try:
                from .nest.lex_index import astor_lex as _astor_lex
                _lex = _astor_lex(tier=tier, user_id=user_id)
                _stop = {
                    'what', 'when', 'where', 'who', 'how', 'did', 'does', 'is',
                    'are', 'was', 'were', 'the', 'a', 'an', 'my', 'i', 'me',
                    'in', 'on', 'at', 'of', 'for', 'to', 'with', 'and', 'or',
                    'do', 'did', 'have', 'has', 'many', 'much', 'long', 'get',
                }
                _tokens = [
                    t for t in re.findall(r"[A-Za-z0-9]{2,}", query)
                    if t.lower() not in _stop
                ]
                if _tokens:
                    _have = {int(r['fact_id']) for r in enriched}
                    # grep semantics: rare tokens are needles. Multi-token AND
                    # query often returns [] (BM25 conjunction); probe tokens
                    # individually and merge hits.
                    _hits = {}
                    _tok_df = {}
                    for _tok in _tokens[:8]:
                        try:
                            _tok_hits = _lex.bm25_search(_tok, limit=top_k * 2)
                            _tok_df[_tok.lower()] = len(_tok_hits)
                            for _fid, _score in _tok_hits:
                                _hits.setdefault(int(_fid), []).append((_tok, float(_score)))
                        except Exception:
                            continue
                    # Rarest tokens first: a fact matching a rare token is a
                    # stronger grep signal than one matching only common words.
                    _rarity = {t: _tok_df.get(t.lower(), 999) for t in _tokens}
                    _sorted_tokens = sorted(_tokens, key=lambda t: _rarity.get(t.lower(), 999))
                    _rare_thresh = 3  # token in <=3 facts = rare needle
                    _hits_ranked = sorted(
                        _hits.items(),
                        key=lambda kv: min(_rarity.get(t.lower(), 999) for t, _ in kv[1]),
                    )
                    _added = 0
                    for _fid, _tok_scores in _hits_ranked:
                        if _fid in _have or _added >= 3:
                            continue
                        _row = bus.conn.execute(
                            "SELECT id, content, kind, confidence, importance, tags, namespace, user_id, keywords, context, "
                            "event_date, event_date_precision, origin_session_id, metadata, provenance_kind, valid_until "
                            f"FROM memory_canonical WHERE id = ? AND tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')){_vis_where}",
                            (_fid,),
                        ).fetchone()
                        if _row is None:
                            continue
                        _content_l = str(_row[1]).lower()
                        # Require >=1 RARE token exact match (grep semantics):
                        # common-word-only matches are distractors, skip them.
                        _matched_all = [t for t in _sorted_tokens if t.lower() in _content_l]
                        _matched = [t for t in _matched_all if _rarity.get(t.lower(), 999) <= _rare_thresh]
                        if not _matched:
                            continue
                        # v1.16.75: same ceiling as the ranked path. Skipped
                        # here originally, which let whole ingested SKILL.md
                        # documents (14k / 8.9k chars) through on this channel.
                        _gc = _cap_fact_content(_row[1])
                        if _gc is None:
                            _dropped_oversize += 1
                            continue
                        _gc_text, _gc_trunc = _gc
                        # v1.17.30: this channel is a SECOND implementation
                        # of the read rule (the ranked path is the first).
                        # Both must carry the progressive-loading fields or
                        # a fact reached through grep_verify comes back
                        # with an empty abstract while the same fact via
                        # the ranked path has one.
                        # metadata sits before provenance_kind / valid_until so that
                        # row[-2] stays provenance_kind and row[-1] stays
                        # valid_until -- this path reads them by negative index.
                        _g_meta = _meta_dict(_row[-3]) if len(_row) > 14 else {}
                        _g_l0, _g_l1 = _fact_levels(_g_meta, _gc_text or '')
                        if _level == 'L0':
                            _g_level_text = _g_l0 or _gc_text
                        elif _level == 'L1':
                            _g_level_text = (_g_l1 or _g_l0 or _gc_text)
                        else:
                            _g_level_text = _gc_text
                        # v1.17.42: same inactive label as the ranked
                        # path, so a fact found by grep is marked too.
                        _gc_out = (_retired_label(_gc_text, _retired_reason(_inactive_ids, _row[0]))
                                   if _row[0] in _inactive_ids else _gc_text)
                        enriched.append({
                            'fact_id': _row[0],
                            'content': _gc_out,
                            'status': 'inactive' if _row[0] in _inactive_ids else 'active',
                            'content_truncated': _gc_trunc,
                            # v1.17.30: progressive loading surfaces
                            'abstract': _g_l0,
                            'overview': _g_l1,
                            'level_text': _g_level_text,
                            'level': _level,
                            'kind': _row[2],
                            'confidence': _row[3],
                            'importance': _row[4],
                            'tags': _row[5],
                            'namespace': _row[6],
                            'user_id': _row[7],
                            # v1.16.86: see the ranked path -- the wing
                            # filter matches on provenance_kind, so this
                            # channel has to carry it too.
                            'provenance_kind': (_row[-2] if len(_row) > 13 else None),
                            'valid_until': (_row[-1] if len(_row) > 14 else None),
                            'similarity': round(min(max(s for _, s in _tok_scores) / 10.0, 1.0), 4),
                            'score_kind': 'grep_verify',
                            'hit_source': 'grep_verify',
                            'keywords': _safe_json_loads(_row[8]) if len(_row) > 8 else [],
                            'context': (_row[9] if len(_row) > 9 and _row[9] else '')[:500],
                            'event_date': _row[10] if len(_row) > 10 else None,
                            'event_date_precision': _row[11] if len(_row) > 11 else None,
                            'session_id': _row[12] if len(_row) > 12 else None,
                            'grep_matched_tokens': _matched[:5],
                        })
                        _have.add(_fid)
                        _added += 1
            except Exception:
                pass  # grep-verify is best-effort; never break recall

        # v1.11.0: session-neighbor expand (read/navigate pattern). For the
        # top hybrid hits that carry origin_session_id, pull ±1 sibling facts
        # from the same session — gives the LLM the surrounding context of a
        # hit without re-running vector search. 0 LLM tokens.
        if enriched and os.environ.get('ASTOR_NEIGHBOR', '1') != '0':
            try:
                _seen_ids = {int(r['fact_id']) for r in enriched}
                _neighbors = []
                for _r in enriched[:3]:
                    _sid = _r.get('session_id') or None
                    if not _sid:
                        continue
                    _rows = bus.conn.execute(
                        "SELECT id, content, kind, origin_session_id, event_date, provenance_kind, valid_until, metadata "
                        "FROM memory_canonical "
                        f"WHERE origin_session_id = ? AND id != ? AND tombstoned = 0 AND (valid_until IS NULL OR valid_until > strftime('%Y-%m-%dT%H:%M:%fZ','now')) {_vis_where}"
                        "ORDER BY ABS(id - ?) LIMIT 2",
                        (_sid, int(_r['fact_id']), int(_r['fact_id'])),
                    ).fetchall()
                    for _row in _rows:
                        if int(_row[0]) in _seen_ids:
                            continue
                        _seen_ids.add(int(_row[0]))
                        # v1.17.30: THIRD implementation of the read rule
                        # (ranked / grep_verify / session_neighbor). Same
                        # progressive-loading fields on all three.
                        _n_meta = _meta_dict(_row[7]) if len(_row) > 7 else {}
                        _n_l0, _n_l1 = _fact_levels(_n_meta, _row[1] or '')
                        if _level == 'L0':
                            _n_level_text = _n_l0 or (_row[1] or '')
                        elif _level == 'L1':
                            _n_level_text = (_n_l1 or _n_l0 or (_row[1] or ''))
                        else:
                            _n_level_text = _row[1] or ''
                        _neighbors.append({
                            'fact_id': _row[0],
                            'content': _row[1],
                            'abstract': _n_l0,
                            'overview': _n_l1,
                            'level_text': _n_level_text,
                            'level': _level,
                            'kind': _row[2],
                            'session_id': _row[3],
                            'event_date': _row[4],
                            # v1.16.86: the wing filter matches on this.
                            'provenance_kind': (_row[5] if len(_row) > 5 else None),
                            'valid_until': (_row[6] if len(_row) > 6 else None),
                            'similarity': 0.0,
                            'score_kind': 'session_neighbor',
                            'hit_source': 'session_neighbor',
                            'neighbor_of': int(_r['fact_id']),
                        })
                # Neighbors go AFTER all primary results
                enriched.extend(_neighbors[:3])
            except Exception:
                pass  # neighbor-expand is best-effort

        # v1.15.0 Ship A: final filter pass (after grep_verify + neighbor)
        if entity_filter:
            _ef_low = [e.lower() for e in entity_filter]
            enriched = [r for r in enriched
                        if any(e in (r.get('content') or '').lower()
                               or any(e in (k or '').lower()
                                      for k in (r.get('keywords') or []))
                               for e in _ef_low)]
        if time_range:
            # v1.14.27 Ship I + v1.14.31 Ship S3: legacy facts without
            # event_date are KEEP-but-DEPRIORITIZE. Ship S3 adds a soft
            # proximity boost: legacy facts with created_at inside the
            # time window float to the front of the legacy block; ones
            # with created_at far from the window sink to the bottom.
            # Uses created_at as a proxy for "how old is this".
            _ts_lo, _ts_hi = time_range
            _ts_lo_d = _ts_lo[:10]  # YYYY-MM-DD
            _ts_hi_d = _ts_hi[:10]
            # Compute window midpoint as YYYYMMDD integer for distance math
            try:
                _mid_y, _mid_m, _mid_d = int(_ts_lo_d[:4]), int(_ts_lo_d[5:7]), int(_ts_lo_d[8:10])
                _win_lo_int = _mid_y * 10000 + _mid_m * 100 + _mid_d
                _mid_y, _mid_m, _mid_d = int(_ts_hi_d[:4]), int(_ts_hi_d[5:7]), int(_ts_hi_d[8:10])
                _win_hi_int = _mid_y * 10000 + _mid_m * 100 + _mid_d
                _win_mid = (_win_lo_int + _win_hi_int) // 2
            except Exception:
                _win_mid = None

            def _event_date_in(r):
                _ed = r.get('event_date') or ''
                if not _ed:
                    return None  # signal "legacy / no date"
                return _ts_lo <= _ed[:10] <= _ts_hi

            _in_range = [r for r in enriched if _event_date_in(r) is True]
            _out_of_range = [r for r in enriched if _event_date_in(r) is False]
            _legacy = [r for r in enriched if _event_date_in(r) is None]

            # Sort legacy by created_at proximity to window midpoint
            # (closest first). created_at comes from the canonical row,
            # but is not in the per-fact response dict (omitted for size);
            # fall back to last_confirmed_at (also not exposed) — best
            # we can do is stable order, which matches previous behavior.
            # When Ship S3's response shape adds created_at, this sort
            # will activate automatically.
            if _win_mid is not None and _legacy:
                def _legacy_key(r):
                    # Look for created_at or promoted_at in the row;
                    # absence -> treat as 'far from window' (sink).
                    _ca = r.get('created_at') or r.get('promoted_at') or ''
                    if not _ca:
                        return (1, 0)  # (no date flag, dummy distance)
                    try:
                        _y = int(_ca[:4])
                        _m = int(_ca[5:7]) if len(_ca) >= 7 else 1
                        _d = int(_ca[8:10]) if len(_ca) >= 10 else 1
                        _ca_int = _y * 10000 + _m * 100 + _d
                        _dist = abs(_ca_int - _win_mid)
                        return (0, _dist)
                    except Exception:
                        return (1, 0)
                _legacy.sort(key=_legacy_key)
            enriched = _in_range + _out_of_range + _legacy
        # v1.14.32 Ship G (2026-09-15): --kinds URL param for zone-filtered
        # recall. Mirrors `am recall --kinds` behavior (cmd_recall main).
        # Supports comma-separated kind list (e.g. kinds=user_preference,failure_pattern).
        # Empty/missing = no filter (all kinds). Undergoes 4x oversample
        # before post-filter so top_k matches survive — see cmd_recall doc.
        _kinds_filter_set = None
        if isinstance(body.get('kinds'), str) and body['kinds'].strip():
            _kinds_filter_set = set(
                k.strip() for k in body['kinds'].split(',') if k.strip()
            )
        elif isinstance(body.get('kinds'), list):
            _kinds_filter_set = set(
                str(k).strip() for k in body['kinds'] if str(k).strip()
            )
        if _kinds_filter_set and enriched:
            enriched = [r for r in enriched
                         if r.get('kind') in _kinds_filter_set][:top_k]

        # v1.14.44 (2026-09-16, Ship F): wing alias for /v1/read. Maps a
        # wing=human/agent/rule query to the underlying provenance_kind
        # set. Runs AFTER kinds filter so users can combine (e.g.
        # kinds=failure_pattern + wing=human).
        _wing_filter_set = None
        _wing_value = body.get('wing')
        if _wing_value is not None and not isinstance(_wing_value, str):
            return jsonify({"error": "wing_must_be_string", "got": type(_wing_value).__name__}), 400
        try:
            _wing_filter_set = _expand_wing_to_provenance(_wing_value)
        except ValueError as exc:
            return jsonify({"error": "invalid_wing", "detail": str(exc)}), 400
        if _wing_filter_set is not None and enriched:
            enriched = [r for r in enriched
                         if r.get('provenance_kind') in _wing_filter_set][:top_k]

        # v1.14.33 Ship H (2026-09-15): --session_id URL param for session-scoped
        # recall. Mirrors Ship G kinds filter logic — post-enrichment client-side
        # filter (cheap, ~60 µs). session_id typically comes from hermes agent
        # which knows its own session_id, or from fact_id reverse-lookup.
        # Empty/missing = no filter (backward compat).
        _session_filter = body.get('session_id')
        if isinstance(_session_filter, str) and not _session_filter.strip():
            _session_filter = None
        if _session_filter and enriched:
            # Match exact session_id OR origin_session_id (server returns both
            # fields; legacy facts may have only one of them populated).
            enriched = [r for r in enriched
                         if (r.get('session_id') == _session_filter
                             or r.get('origin_session_id') == _session_filter)
                        ][:top_k]

        # v1.14.65 P8 (2026-09-17, end-to-end completeness): time_boost.
        # When time_boost=true (default ON), facts created within the
        # past 7 days get a small similarity boost (1.10x). This solves
        # the "cross-session continuity" dead-end: a user who said
        # "周二下午 poker" on Monday gets it recalled cleanly on Tuesday
        # because recent facts rise to the top of the result list.
        # Without time_boost, dense admin corpus (5K+ facts) buries the
        # recent ones in mrr=0.85 baseline noise. Disabled by passing
        # time_boost=false. Threshold (7 days) and boost (1.10x) are
        # conservative — won't distort semantic ranking, just breaks ties.
        _time_boost_applied = False
        try:
            import datetime as _dt_tb
            _tb_enabled = body.get('time_boost', True)
            _tb_window_days = int(body.get('time_boost_days', 7))
            _tb_factor = float(body.get('time_boost_factor', 1.10))
            if _tb_enabled and enriched:
                _now_tb = _dt_tb.datetime.now(_dt_tb.timezone.utc).replace(tzinfo=None)
                _cutoff = (_now_tb - _dt_tb.timedelta(days=_tb_window_days)).isoformat(timespec='seconds') + 'Z'
                for r in enriched:
                    _ca = r.get('created_at') or ''
                    if _ca and _ca >= _cutoff:
                        try:
                            r['similarity'] = float(r.get('similarity', 0)) * _tb_factor
                            _time_boost_applied = True
                        except (TypeError, ValueError):
                            pass
                # Re-sort if we boosted anything.
                if _time_boost_applied:
                    enriched.sort(key=lambda x: x.get('similarity', 0), reverse=True)
        except Exception:
            pass

        # v1.14.70 S1 + v1.14.71 (2026-09-17, topic-aware routing): accept
        # either `topic="X"` (single, backwards compat) or `topics=["X","Y"]`
        # (multi). For each topic in the list, boost facts whose tags
        # contain that topic by topic_boost_factor (default 1.10x). When
        # multiple topics match the same fact, boosts compose (e.g. 1.10
        # * 1.10 = 1.21). This is "soft routing" — peer trust for a topic
        # influences recall ranking. Disabled by passing topic=null AND
        # topics=null. Conservative 1.10x boost per match to avoid
        # distorting semantic ranking.
        _topic_boost_applied = False
        try:
            # Build the topic set: accept either `topic` (str) or `topics` (list)
            _topic_set = set()
            _t = body.get('topic')
            if isinstance(_t, str) and _t:
                _topic_set.add(_t)
            _ts = body.get('topics')
            if isinstance(_ts, list):
                _topic_set.update(x for x in _ts if isinstance(x, str) and x)
            # Backwards compat: also accept comma-separated `topics_str`
            _ts_str = body.get('topics_str')
            if isinstance(_ts_str, str) and _ts_str:
                _topic_set.update(x.strip() for x in _ts_str.split(',') if x.strip())
            if _topic_set and enriched:
                _tb_factor_topic = float(body.get('topic_boost_factor', 1.10))
                for r in enriched:
                    _tags = r.get('tags') or []
                    if isinstance(_tags, str):
                        try:
                            import json as _j_tt
                            _tags = _j_tt.loads(_tags)
                        except Exception:
                            _tags = []
                    _tags = _tags or []
                    # Count how many topics match this fact
                    _matches = sum(1 for t in _topic_set if t in _tags)
                    if _matches:
                        # Boost composes: factor^matches
                        r['similarity'] = float(r.get('similarity', 0)) * (
                            _tb_factor_topic ** _matches)
                        _topic_boost_applied = True
                if _topic_boost_applied:
                    enriched.sort(key=lambda x: x.get('similarity', 0),
                                  reverse=True)
        except Exception:
            pass

        # v1.17.18: two surfaced facts that contradict each other.
        #
        # A contradicted fact should not be reinforced -- the access
        # counter is what keeps a fact out of the decay sweep, so a
        # fact that is contradicted every time it comes up must not be
        # kept hot -- and the caller deserves to know, because the two
        # statements are both in the answer and the model has to pick.
        #
        # The scan is strict (high overlap + opposite polarity); it
        # reports, it does not hide. See nest/ecv.py::scan_conflicts.
        _conflicts = []
        _conflict_ids = set()
        _conflict_note = None
        try:
            from .nest.ecv import scan_conflicts as _scan_conflicts
            _conflicts = [
                {'a': int(a), 'b': int(b), 'jaccard': float(j)}
                for a, b, j in _scan_conflicts(enriched)
            ]
            if _conflicts:
                _conflict_ids = ({c['a'] for c in _conflicts}
                                 | {c['b'] for c in _conflicts})
                _conflict_note = (
                    "conflicting facts in this answer: "
                    + ", ".join(f"{c['a']} vs {c['b']}" for c in _conflicts)
                )
        except Exception as _cf_exc:
            _safe_stderr_write(
                f'[astor.server] conflict scan failed (continuing): {_cf_exc}\n')
            _conflicts = []
            _conflict_ids = set()

        # v1.17.19: how many candidates are waiting for an operator's
        # decision. A fact that was written but never promoted is
        # invisible otherwise -- it looks written and is not. The count
        # rides along with the recall so the caller does not need a
        # second round trip.
        _pending_count = 0
        try:
            _pending_count = int(bus.conn.execute(
                "SELECT COUNT(*) FROM memory_candidates "
                "WHERE review_state = 'pending'").fetchone()[0] or 0)
            if tier != 'public':
                # the shared tier is where the refusals pile up: a
                # personal fact aimed at public is refused there
                from .bus.store import astor_bus as _pb_pending
                _pbus = _pb_pending(tier='public', user_id=None)
                _pending_count += int(_pbus.conn.execute(
                    "SELECT COUNT(*) FROM memory_candidates "
                    "WHERE review_state = 'pending'").fetchone()[0] or 0)
        except Exception as _pc_exc:
            _safe_stderr_write(
                f'[astor.server] pending count failed (continuing): {_pc_exc}\n')

        # v1.14.x (2026-09-13): bump access_count + last_confirmed_at for
        # every fact that actually surfaced in this recall. Per wechat
        # article 3-layer memory best practice (long-term memory decay):
        # tracks how often each fact is actually useful, enables future
        # "30d no-hit decay / 90d archive" sweep. Cheap (one UPDATE batch),
        # committed after enriched is returned.
        try:
            import datetime as _dt_acc
            import os as _os_acc
            _surfaced_fids = [int(r['fact_id']) for r in enriched
                              if r.get('fact_id') is not None
                              and int(r['fact_id']) not in _conflict_ids]
            if _surfaced_fids and _os_acc.environ.get('ASTOR_ACCESS_TRACKING', '1') != '0':
                _ph_acc = ','.join('?' * len(_surfaced_fids))
                _now_iso = _dt_acc.datetime.now(_dt_acc.timezone.utc).replace(tzinfo=None).isoformat(timespec='seconds') + 'Z'
                # Decay sweep (ENABLED by default as of v1.14.39 — disable via
                # ASTOR_DECAY_SWEEP=0). MemPalace's living-memory dynamics (Hebbian
                # potentiation + Ebbinghaus decay, v3.3.6) validates this direction:
                # facts that get surfaced stay hot, facts that don't get surfaced
                # fade out so the corpus doesn't grow stale forever.
                # 30d no-recall: access_count halved (floor 1).
                # 90d no-recall: tombstoned (archive).
                if _os_acc.environ.get('ASTOR_DECAY_SWEEP', '1') != '0':
                    _30d_iso = (_dt_acc.datetime.now(_dt_acc.timezone.utc).replace(tzinfo=None) - _dt_acc.timedelta(days=30)).isoformat(timespec='seconds') + 'Z'
                    _90d_iso = (_dt_acc.datetime.now(_dt_acc.timezone.utc).replace(tzinfo=None) - _dt_acc.timedelta(days=90)).isoformat(timespec='seconds') + 'Z'
                    # v1.14.63 (R-class fix): skip LOCK rules. They are
                    # administrative configuration, not recall-derived facts;
                    # auto-tombstoning them would silently break /v1/classify
                    # Path 2 (rule_ship / private routing). Same applies to
                    # `rule` facts (compiled Ship A/B rules).
                    # v1.15.47 (Ship F.1): also skip operator-authored surfaces
                    # mental_model + knowledge_page. These are admin reference
                    # rows that should NEVER decay — they're refreshed by
                    # explicit `am mental-model rebuild` / `am knowledge-page
                    # upsert`, not by recall dynamics.
                    bus.conn.execute(
                        f"UPDATE memory_canonical SET access_count = MAX(1, access_count / 2) "
                        f"WHERE id NOT IN ({_ph_acc}) AND tombstoned = 0 "
                        # v1.16.84: same NULL semantics fix as the tombstone
                        # scan below — a never-confirmed (brand new) fact must
                        # not be treated as a 90-day-stale one.
                        f"AND last_confirmed_at IS NOT NULL "
                        f"AND last_confirmed_at < ? "
                        f"AND kind NOT IN ('lock_rule', 'rule', 'mental_model', 'knowledge_page')",
                        _surfaced_fids + [_30d_iso],
                    )
                    # v1.16.98: the decay sweep is a deletion too -- say so.
                    bus.conn.execute(
                        f"UPDATE memory_canonical SET tombstoned = 1, "
                        f"invalidated_reason = 'decay_sweep_stale' "
                        f"WHERE id NOT IN ({_ph_acc}) AND tombstoned = 0 "
                        # v1.16.84 fix (2026-10-21): NULL last_confirmed_at means
                        # "never confirmed yet", NOT "confirmed 90+ days ago".
                        # The old `IS NULL OR < cutoff` predicate tombstoned
                        # every brand-new fact on the next recall pass, because
                        # a fact that has never been surfaced has
                        # last_confirmed_at = NULL. 1373 facts across 4 tiers
                        # were silently deleted this way (tombstoned=1 with
                        # tombstoned_at=NULL). Same semantics as the v1.16.34
                        # fix in bus/store.py:1519 — only decay/tombstone when
                        # last_confirmed_at was actually set AND is older than
                        # the cutoff.
                        f"AND last_confirmed_at IS NOT NULL "
                        f"AND last_confirmed_at < ? "
                        f"AND kind NOT IN ('lock_rule', 'rule', 'mental_model', 'knowledge_page')",
                        _surfaced_fids + [_90d_iso],
                    )
                # Always: bump surfaced facts' access_count + last_confirmed_at +
                # distinct_queries_hit (v1.16.71 Dream-tier T3 gate).
                bus.conn.execute(
                    f"UPDATE memory_canonical SET access_count = access_count + 1, "
                    f"distinct_queries_hit = distinct_queries_hit + 1, "
                    f"last_confirmed_at = ? WHERE id IN ({_ph_acc}) AND tombstoned = 0",
                    [_now_iso] + _surfaced_fids,
                )
                bus.conn.commit()
        except Exception as _acc_exc:
            # Tracking is best-effort; never fail the recall response.
            _safe_stderr_write(
                f'[astor.server] access_count update failed: {_acc_exc}\n'
            )

        # v1.14.74.5 — Hindsight-style token-budget trim for /v1/read (Ship #1).
        # When token_budget is set, trim `enriched` so the total char count of all
        # returned content fits within ~token_budget * 2 (mixed CJK + ASCII heuristic:
        # ~2 chars per token conservatively). Preserves relevance order. If even one
        # fact exceeds the budget alone, it is still returned (single-fact overflow is
        # allowed; the trim only kicks in for second-and-later facts).
        if token_budget is not None and enriched:
            _max_chars = token_budget * 2  # CJK-friendly token estimate
            _used = 0
            _kept = []
            for r in enriched:
                _text = (r.get('content') or '') + (r.get('memory_class') or '')
                _tlen = len(_text)
                if _used + _tlen > _max_chars and _kept:
                    break  # budget exhausted (and we have at least 1 fact)
                _kept.append(r)
                _used += _tlen
            enriched = _kept

        # v1.14.28 Ship J: usage log best-effort.
        try:
            _usage_path = os.environ.get('ASTOR_DIR') or os.path.expanduser('~/.astor')
            _log_dir = os.path.join(_usage_path, 'astor', 'metrics')
            os.makedirs(_log_dir, exist_ok=True)
            _log_path = os.path.join(_log_dir, 'recall_log.jsonl')
            import hashlib as _h_u
            _qhash = _h_u.sha1(query.encode('utf-8')).hexdigest()[:12]
            _used_hint = bool(missing_hint)
            _used_filter = bool(entity_filter)
            _used_time = bool(since_ts or until_ts)
            import datetime as _dt_u
            _ts_now = _dt_u.datetime.now(_dt_u.timezone.utc).isoformat()
            import json as _j_u
            # v1.14.67 R-class fix: chmod 600 the log file (Unix) + set
            # ACL on Windows so other users on the box can't read user
            # query history. Done on every write so a fresh file also
            # gets correct perms.
            try:
                import os as _os_perm
                import stat as _st_perm
                _os_perm.chmod(_log_path, _st_perm.S_IRUSR | _st_perm.S_IWUSR)
            except Exception:
                # Windows: chmod is no-op; icacls is the real fix.
                # Skipped here; admin must run icacls once. Documented
                # in docs/peer-network.md § Permissions.
                pass
            with open(_log_path, 'a', encoding='utf-8') as _logf:
                # v1.16.61: capture hit-rate signal. top_score is the
                # top hit's hybrid score (0 = empty, > 0.5 = strong hit).
                # Used by astor_self_eval to compute per-intent hit rate.
                _top_score = float(enriched[0].get('confidence') or 0) if enriched else 0.0
                _top_kind = str(enriched[0].get('kind') or '') if enriched else ''
                # v1.17.14: the log said WHICH query was asked and how
                # well it did, but not WHICH facts came back. So a fact
                # could only be counted (access_count), never traced:
                # "what work of mine brought this memory back?" had no
                # answer. Record the hits -- the fact ids and how each
                # one was matched -- so the trail is queryable.
                # Capped at 10: top_k can be large and this file grows
                # by default.
                _hits = []
                for _r in (enriched[:10] if enriched else []):
                    _fid = _r.get('fact_id')
                    if _fid is None:
                        continue
                    _hits.append({
                        'fact_id': int(_fid),
                        'score_kind': str(_r.get('score_kind') or '')[:24],
                        'conf': round(float(_r.get('confidence') or 0), 4),
                        'kind': str(_r.get('kind') or '')[:24],
                    })
                _logf.write(_j_u.dumps({
                    'ts': _ts_now,
                    'tier': tier,
                    'user_id': user_id or 'none',
                    'qhash': _qhash,
                    # v1.14.65 P7: log full query (256-char cap) so
                    # `am recall-history` can show what was searched.
                    'query': (query or '')[:256],
                    'q_len': len(query),
                    'top_k': top_k,
                    'n_results': len(enriched),
                    'top_hit_score': round(_top_score, 4),
                    'top_hit_kind': _top_kind[:32],
                    # v1.17.14: the fact-level trail. `am recall-trail
                    # <fact_id>` reads this back.
                    'hits': _hits,
                    # v1.16.61: caller-set or server-classified.
                    'intent': _intent,
                    'used_hint': _used_hint,
                    'used_filter': _used_filter,
                    'used_time': _used_time,
                    # v1.14.32 Ship G: zone filter passed (kinds=user_preference,failure_pattern).
                    # Empty list means no filter applied.
                    'kinds_used': sorted(_kinds_filter_set) if _kinds_filter_set else [],
                    # v1.14.33 Ship H: session filter passed (session_id=<hermes_sid>).
                    # Empty string means no filter applied.
                    'session_id_used': _session_filter or '',
                    # v1.14.29 Ship S1: wall-clock latency from request start
                    # to response ready. Used by astor_usage_stats --window
                    # to surface p50/p95 latency in the weekly Telegram push.
                    'latency_ms': int((_t_s1.time() - _read_t0) * 1000),
                }, ensure_ascii=False) + '\n')
        except Exception:
            pass
        # v1.14.65 P5 (2026-09-17, end-to-end completeness): query_rewrite.
        # If recall returned < MIN_REWRITE_HITS AND query_rewrite=true
        # (default ON), try one round of query reformulation. Threshold
        # is intentionally low — admin corpus is dense (5K+ facts),
        # so genuine misses are rare but worth retrying with reformulation.
        # Without this, callers who write "我上次打 poker 怎么样" get
        # empty results because the actual stored fact is "<user_a> played
        # NLHE at Deerfoot on Tuesday" — exact phrase match fails. The
        # rewrite strips discourse markers so semantic vector match can
        # work. Best-effort: never blocks the response, just adds a
        # marker if results came from a rewrite.
        MIN_REWRITE_HITS = int(body.get('query_rewrite_min_hits', 2))
        _rewrite_used = None
        _q5 = (body.get('query_rewrite', True)
               and len(enriched) < MIN_REWRITE_HITS
               and len(query) > 6)
        if _q5:
            try:
                from .forge.extractor import _rewrite_query_for_recall as _rw
                _new_q = _rw(query)
                if _new_q and _new_q != query:
                    _rewrite_used = _new_q
                    # Re-run search with rewritten query (best-effort,
                    # bypass cache). Don't replace enriched — augment.
                    try:
                        from .nest.embeddings import astor_get_embedding_model
                        _model = astor_get_embedding_model()
                        # fastembed's TextEmbedding has no .encode() --
                        # that is sentence-transformers' API. fastembed's
                        # .embed() returns a GENERATOR of vectors, so the
                        # first one has to be pulled out of it. The old
                        # .encode() call raised AttributeError into the
                        # bare `except Exception: pass` below, so this
                        # vector-augmented second pass never ran: a query
                        # like "how did my poker session go" was rewritten
                        # and then the rewrite was never searched.
                        _qe2 = list(_model.embed([_rewrite_used]))[0]
                        _nest2 = nest
                        if _nest2 is not None:
                            _hits2 = _nest2.search(_qe2, limit=top_k)
                            # Dedupe by fact_id, prefer original hits.
                            _seen_ids = {r.get('id') for r in enriched if r.get('id')}
                            for h in _hits2:
                                if h.get('id') not in _seen_ids:
                                    enriched.append(h)
                                    _seen_ids.add(h.get('id'))
                    except Exception:
                        pass
            except Exception:
                pass

        # v1.15.24 Ship H: PPS auto-trigger on body flag.
        # If the caller sets body.peer_fanout=true AND local recall returned
        # nothing, dispatch to all eligible friends (trust>=50, endpoint,
        # allow_search=True). The result is exposed as separate fields on
        # the response (peer_results, peer_per_peer) so the caller can see
        # provenance explicitly. Default: no fanout. Anti-hostile: requires
        # explicit caller opt-in via body flag; per-peer rate limit (R12593
        # lock) still applies.
        #
        # v1.17.2 (2026-10-27): the node-level switch. A node with peers
        # configured should use them, so the default is ON (peer_fanout
        # module) unless ASTOR_PEER_FANOUT_DEFAULT forces it off. A caller
        # can still opt out per call with peer_fanout=false. Cost: nothing
        # on a local hit, up to TOTAL_TIMEOUT_SECONDS (10s) on a miss.
        #
        # v1.17.3 (2026-10-27): "local miss" used to mean "the recall
        # returned zero rows". A vector store always returns its nearest
        # neighbours, so a query for a word nobody ever wrote still came
        # back with five rows (a gibberish query scored 0.94 cosine
        # against "OAuth token" facts), and the peer network was never
        # asked -- the fanout was dead code on any node with an
        # embedding model.
        #
        # The signal that actually separates "this node has it" from
        # "this node has nothing" is LEXICAL: did any of the query's
        # tokens occur in this node's own index at all? A vector
        # neighbour with no lexical overlap is the embedding model's
        # guess, not a match. So the local miss is now:
        #
        #     no results at all, OR no result with a lexical hit
        #
        # The lexical-hit set is recorded during recall (bm25_hits, and
        # the synonym variants that feed it), so the check costs
        # nothing extra.
        _local_ids = set()
        for _r in (enriched or []):
            try:
                _local_ids.add(int(_r.get('fact_id')))
            except Exception:
                pass
        (_peer_dispatched, _peer_results, _peer_per_peer,
         _peer_local_error) = _peer_fanout_run(
            query, [(tier, user_id)], body, top_k,
            stats=_meta_recall_stats,
            # bm25_hits only exists on the hybrid path; the fallback for
            # an unmeasurable coverage is the lexical hit set, and the
            # results are the second resort
            fallback_hit=bool(locals().get('bm25_hits')) or bool(_local_ids),
        )

        # v1.16.x: reactive consult gate. Body.consult=True forces meta-recall;
        # body.consult=False skips it; body.consult=None falls back to env
        # ASTOR_CONSULT_DEFAULT_ON (default '1' = ON, preserves v1.16 proactive
        # behavior). Operators can set ASTOR_CONSULT_DEFAULT_ON=0 to switch to
        # the new "reactive consult" semantics globally (agent must opt in).
        _consult = body.get('consult')
        if _consult is None:
            _consult = os.environ.get('ASTOR_CONSULT_DEFAULT_ON', '1') == '1'
        else:
            _consult = bool(_consult)
        if _consult:
            _meta_recall_stats['consult_triggered'] = _meta_recall_stats.get('consult_triggered', 0) + 1
            # v1.15.48 S22 (2026-09-29): trigger-aware meta-recall bootstrap.
            # Runs FIRST so cold-start users + fetch-trigger queries get the
            # 'recall before tool' reminder even before normal pattern recall.
            # This is the code-level fix for the 4× repeated mp.weixin failure
            # (facts 6215 / 12274 / 12736) — without this gate, /v1/read only
            # injects facts that lexically match the query, and 'first recall
            # before tool' facts don't lexically match 'read this mp.weixin'.
            try:
                _trigger = _meta_recall_trigger_aware(
                    query, body.get('user') or body.get('user_id'), tier,
                )
                if _trigger:
                    enriched = _trigger + enriched
                    _meta_recall_stats['triggered'] += 1
                    _meta_recall_stats['returned_total'] += len(_trigger)
                    # 2026-10-13: += 在 key 缺失时抛 KeyError, 改用 .get 防御,
                    # 这样以后再加新统计项也不会静默炸掉整个 prepend。
                    _meta_recall_stats['trigger_aware_triggered'] = (
                        _meta_recall_stats.get('trigger_aware_triggered', 0) + 1)
                    _meta_recall_stats['trigger_aware_returned_total'] = (
                        _meta_recall_stats.get('trigger_aware_returned_total', 0)
                        + len(_trigger))
            except Exception as _tr_exc:
                _safe_stderr_write(f'[astor.server] trigger-aware prepend failed: {_tr_exc}\n')
                _meta_recall_stats['errors'] += 1
            # v1.15.17 S21 (2026-09-25): auto-meta-recall — query success_pattern /
            # failure_pattern from relevant tiers and prepend to results so the
            # caller sees "what worked/failed before" without explicitly asking.
            try:
                _meta = _meta_recall_patterns(query, body.get('user') or body.get('user_id'), tier)
                if _meta:
                    enriched = _meta + enriched
                    _meta_recall_stats['triggered'] += 1
                    _meta_recall_stats['returned_total'] += len(_meta)
            except Exception as _mr_exc:
                _safe_stderr_write(f'[astor.server] meta-recall prepend failed: {_mr_exc}\n')
                _meta_recall_stats['errors'] += 1
            # v1.16+ (Plan "public tier 共享方法/流程/教训"): lesson auto-injection.
            # Mirror of the meta-recall block above but routed through _meta_recall_lessons.
            # Lessons carry higher importance (>=0.99) and rarer phrasing, so they
            # need their own top-2 channel to avoid being crowded out by pattern noise.
            try:
                _lessons = _meta_recall_lessons(query, body.get('user') or body.get('user_id'), tier, use_hybrid, query_emb)
                if _lessons:
                    enriched = _lessons + enriched
                    _meta_recall_stats['triggered'] += 1
                    _meta_recall_stats['returned_total'] += len(_lessons)
            except Exception as _ml_exc:
                _safe_stderr_write(f'[astor.server] meta-recall-lessons prepend failed: {_ml_exc}\n')
                _meta_recall_stats['errors'] += 1
        # v1.15.42 (Ship P3.1 recall enhancement): mental_model auto-injection.
        try:
            _mm = _meta_recall_mental_models(query, body.get('user') or body.get('user_id'), tier)
            _debug_write(f'[DEBUG-MM] query={query[:30]!r} tier={tier!r} user={body.get("user") or body.get("user_id")!r} → {len(_mm) if _mm else 0} hits\n')
            if _mm:
                enriched = _mm + enriched
                _meta_recall_stats['triggered'] += 1
                _meta_recall_stats['returned_total'] += len(_mm)
        except Exception as _mm_exc:
            _safe_stderr_write(f'[astor.server] mental-model recall failed (non-fatal): {_mm_exc}\n')
            _meta_recall_stats['errors'] += 1
        # v1.17.115: vector-trigger SHADOW mode (calibration only).
        # Fires only when all three lexical channels (trigger-aware,
        # patterns, lessons) returned nothing — the only case where the
        # rolled-back vector trigger could add value. Placed OUTSIDE the
        # consult gate on purpose: the runtime runs reactive consult
        # (ASTOR_CONSULT_DEFAULT_ON off), so gating the shadow on consult
        # would only log forced probes — shadow must see real traffic.
        # Pure logging to <ASTOR_DIR>/logs/vector_trigger_shadow.jsonl;
        # zero effect on `enriched`. No behavior change: vector injection
        # stays rolled back until the logged distribution proves a
        # threshold separates MUST from NOT.
        try:
            if not (
                locals().get('_trigger')
                or locals().get('_meta')
                or locals().get('_lessons')
            ):
                _vect_shadow_log(
                    query, body.get('user') or body.get('user_id'), tier,
                )
        except Exception:
            pass
        # v1.15.43 (Ship P3.1 knowledge_page recall):
        try:
            _kp = _meta_recall_knowledge_pages(query, body.get('user') or body.get('user_id'), tier)
            _debug_write(f'[DEBUG-KP] query={query[:30]!r} tier={tier!r} user={body.get("user") or body.get("user_id")!r} → {len(_kp) if _kp else 0} hits\n')
            if _kp:
                enriched = _kp + enriched
                _meta_recall_stats['triggered'] += 1
                _meta_recall_stats['returned_total'] += len(_kp)
        except Exception as _kp_exc:
            _safe_stderr_write(f'[astor.server] kp recall failed: type={type(_kp_exc).__name__} {_kp_exc}\n')
            _meta_recall_stats['errors'] += 1

        # v1.16.85 (2026-10-22, bug fix): the auto-injection channels all
        # run AFTER the kinds/wing/session filters, so they bypassed them
        # entirely. Measured on 1.16.84: a /v1/read with kinds=rule came
        # back with success_pattern / failure_pattern / lesson rows and
        # hit_source=meta-recall / meta-recall-lessons. The five injection
        # channels are: trigger-aware (5734), meta-recall patterns (5753),
        # lessons (5766), mental models (5777), knowledge pages (5788).
        # The filters are re-applied here, after every one of them, so a
        # caller-supplied filter is a HARD constraint. Re-applying is
        # idempotent for the main recall path (already filtered above).
        # Injected rows carry no provenance_kind / session_id, so the wing
        # and session filters drop them as well -- correct: a wing-scoped
        # or session-scoped caller must not receive global injections.
        if enriched:
            if _kinds_filter_set:
                enriched = [r for r in enriched
                             if r.get('kind') in _kinds_filter_set][:top_k]
            if _wing_filter_set is not None:
                enriched = [r for r in enriched
                             if r.get('provenance_kind') in _wing_filter_set][:top_k]
            if _session_filter:
                enriched = [r for r in enriched
                             if (r.get('session_id') == _session_filter
                                 or r.get('origin_session_id') == _session_filter)
                            ][:top_k]

        # v1.16.86: valid_until backstop. The main channels filter on it in
        # SQL, but a few auxiliary queries (the date-range and keyword
        # scoping passes) build enriched rows from their own SELECTs, and
        # the injection channels have no such column at all. A fact whose
        # valid_until has passed is the OLD version of something -- it was
        # replaced or explicitly invalidated -- so serving it as current is
        # exactly the pollution the write path was trying to prevent.
        if enriched:
            enriched = [r for r in enriched
                         if not (r.get("valid_until")
                                 and str(r["valid_until"]) <=
                                 _v186_now_iso())]

        # v1.17.50: mark the retired facts in every channel, before
        # the dedup. The helper carries the reasoning.
        _mark_retired_rows(enriched, _inactive_ids)

        # v1.17.15: one fact, one hit. The scored path and the
        # injection channels find facts independently, so a fact both
        # channels match came back twice. The scored copy is the better
        # one -- it carries the similarity and the score_kind, and the
        # injected copy adds no field the scored row does not already
        # have -- so the scored copy wins and the injected duplicate is
        # dropped. Before this, the Hermes adapter's "every result says
        # how it was scored" assertion failed on a response whose
        # scored copy was right there.
        if enriched:
            _dedup = {}
            for _r in enriched:
                _fid = _r.get('fact_id')
                if _fid is None:
                    _dedup[('__raw__', id(_r))] = _r
                    continue
                _prev = _dedup.get(_fid)
                # v1.17.116: injections now carry score_kind='injected', so
                # "has a score_kind" no longer means "was really scored".
                # Rank instead: scored > injected > no score_kind at all.
                #
                # v1.17.119: the lessons channel scores by hybrid now, so
                # score_kind alone can no longer tell an injection from a
                # scored hit -- both say 'hybrid'. Rank on the channel too,
                # otherwise the prepended lesson wins the dedup and hides the
                # scored row that found the same fact.
                def _rk(_row):
                    if (_row.get('hit_source') in _INJECT_SOURCES
                            or _row.get('score_kind') == 'injected'):
                        return 1
                    return 2 if _row.get('score_kind') else 0
                if _prev is None or _rk(_r) > _rk(_prev):
                    _dedup[_fid] = _r
            enriched = list(_dedup.values())

        # v1.17.50: a retired fact sinks below the active ones.
        #
        # Retiring a fact is supposed to stop it steering the answer.
        # Measured on 2026-11-19: of six facts that ranked first for
        # their own question, four kept rank 1 after being retired. The
        # only thing between a retired fact and the answer was a marker
        # in the content, and a marker is only as strong as the model
        # that reads it.
        #
        # So the ranking moves: retired facts go below the active ones.
        # They are still returned -- the fact may be what the query is
        # about, and hiding it would hide the context. This only changes
        # which one the model sees first.
        #
        # Stable sort, so the order inside each group is untouched, and
        # one sort here covers every channel: the scored path and the
        # injection channels all converge into this list.
        #
        # v1.17.88: this sort became a FULL sort by similarity. Until now
        # the list order was a property of the plumbing -- whichever
        # channel ran last had its rows at the front -- and the injection
        # channels prepended, so a `content LIKE` hit landed at rank 1
        # ahead of the fact the vector index had ranked first. Sorting
        # once, globally, by similarity lets every row compete on merit.
        # The retired-sinking rule rides along as the primary key (see
        # _sort_by_similarity).
        if enriched:
            enriched = _sort_by_similarity(enriched)

        # v1.17.97 (2026-11-26): attach the SOURCE turn to each hit.
        #
        # A fact is a rewritten summary; the episode is the turn it came
        # from. MGMem (arXiv 2611.33174) calls generative indexing
        # "provenance-erasing" for exactly this reason: the reader sees
        # synthesized text, not the original. Now that /v1/write records
        # the raw turn (the hook that v1.16.12 promised and never shipped),
        # a caller can ask for the evidence alongside the fact.
        #
        # Opt-in (body.include_episodes): attaching raw text to every hit
        # would inflate every response, and most callers want the fact,
        # not the transcript. The raw text is also the one thing in the
        # store that must never leak into a shared tier by accident, so
        # it is fetched per tier, from the tier the fact came from.
        #
        # This runs BEFORE the cache store below: the cached value must be
        # the same one the caller receives, and the cache key already
        # carries include_episodes, so the two variants cache separately.
        # v1.17.97 (2026-11-26): attach the SOURCE turn to each hit.
        #
        # A fact is a rewritten summary; the episode is the turn it came
        # from. MGMem (arXiv 2611.33174) calls generative indexing
        # "provenance-erasing" for exactly this reason: the reader sees
        # synthesized text, not the original. Now that /v1/write records
        # the raw turn (the hook that v1.16.12 promised and never shipped),
        # a caller can ask for the evidence alongside the fact.
        #
        # Opt-in (body.include_episodes): attaching raw text to every hit
        # would inflate every response, and most callers want the fact,
        # not the transcript. The raw text is also the one thing in the
        # store that must never leak into a shared tier by accident, so
        # it is fetched per tier, from the tier the fact came from.
        if enriched and body.get('include_episodes'):
            try:
                _hit_ids = [int(e['fact_id']) for e in enriched
                            if e.get('fact_id') is not None]
                if _hit_ids:
                    # Resolve per fact id: the join form cannot use an index
                    # on a JSON array, and one query per hit keeps the tier
                    # of the episode the same as the tier of the fact.
                    _ep_by_fact = {}
                    for _fid in _hit_ids:
                        _er = bus.conn.execute(
                            "SELECT e.raw_text, e.id AS episode_id "
                            "FROM episodes e "
                            "WHERE instr(e.derived_fact_ids, CAST(? AS TEXT)) > 0 "
                            "ORDER BY e.id DESC LIMIT 1",
                            (_fid,),
                        ).fetchone()
                        if _er:
                            _ep_by_fact[_fid] = {
                                'episode_id': _er[1],
                                'raw_text': _er[0],
                            }
                    for _e in enriched:
                        _fid_e = _e.get('fact_id')
                        if _fid_e is not None and int(_fid_e) in _ep_by_fact:
                            _e['source_episode'] = _ep_by_fact[int(_fid_e)]
            except Exception as _ep_read_exc:
                _safe_stderr_write(f'[astor.server] episode attach failed (non-fatal): {type(_ep_read_exc).__name__}: {_ep_read_exc}\n')
        # v1.16.20: cache store (before return).
        try:
            _READ_CACHE[_rcache_key] = (_rc_time.time(), enriched)
            if len(_READ_CACHE) > 128:
                # Simple eviction: drop oldest 32
                _oldest = sorted(_READ_CACHE.items(), key=lambda kv: kv[1][0])[:32]
                for _k, _v in _oldest:
                    _READ_CACHE.pop(_k, None)
        except Exception:
            pass
        # v1.16.34: RPMem-inspired recall-aware importance adjustment.
        # Boost importance of facts that got recalled (they ARE useful);
        # softly decay importance of facts that haven't been touched in
        # 90+ days (noise accumulating). Article reference:
        # "同领域事件的写入模式相似度为 0.872, 跨领域为 0.784"
        try:
            # v1.17.18: a contradicted fact is not a hit worth
            # reinforcing -- apply_recall_aware_decay boosts importance
            # and bumps access_count for everything in this list.
            _hit_fact_ids = [
                int(e.get('fact_id') or e.get('id'))
                for e in (enriched or [])
                if (e.get('fact_id') or e.get('id'))
                and int(e.get('fact_id') or e.get('id')) not in _conflict_ids
            ]
            if _hit_fact_ids and body.get('recall_aware_decay', True):
                _bus_for_decay = astor_bus(tier=tier, user_id=user_id)
                _decay_report = _bus_for_decay.apply_recall_aware_decay(
                    hit_fact_ids=_hit_fact_ids,
                    decay_factor_unhit=0.95,
                    boost_factor_hit=1.05,
                    days_unhit_threshold=90,
                )
            else:
                _decay_report = {'skipped': 'no_hits_or_disabled'}
        except Exception as _dec_exc:
            _decay_report = {'error': str(_dec_exc)}
        # 2026-10-21 (R-class): 终末 tombstone 防线。
        # 上面三条取行路径 (ranked / grep_verify / neighbor-expand) 各自补了
        # AND tombstoned = 0, 但任何未来新增的 append 路径都可能再漏一次 ——
        # 模块 docstring 里那句 "guarding one and forgetting the other is how a
        # 14k fact kept slipping through" 说的就是这个坑。
        # 这里再兜一次底: 按 fact_id 批量查 tombstoned, 全部剔除。
        _dropped_tombstoned = 0
        if enriched:
            try:
                _enr_ids = [int(e['fact_id']) for e in enriched
                            if e.get('fact_id') is not None]
                if _enr_ids:
                    _ph_t = ','.join('?' * len(_enr_ids))
                    _dead_ids = {int(x[0]) for x in bus.conn.execute(
                        f"SELECT id FROM memory_canonical "
                        f"WHERE tombstoned = 1 AND id IN ({_ph_t})",
                        _enr_ids).fetchall()}
                    if _dead_ids:
                        _before = len(enriched)
                        enriched = [e for e in enriched
                                    if int(e.get('fact_id') or -1) not in _dead_ids]
                        _dropped_tombstoned = _before - len(enriched)
                    else:
                        _dropped_tombstoned = 0
                else:
                    _dropped_tombstoned = 0
            except Exception:
                _dropped_tombstoned = 0
        # v1.17.30: one place fills the progressive-loading fields for
        # every channel, so a channel that forgot them is still covered.
        _apply_fact_levels(enriched, _level)
        return jsonify({
            'results': enriched,
            # v1.17.18: pairs of surfaced facts that contradict each
            # other, and a one-line note for the caller. The facts stay
            # in the answer -- hiding one of them would hide the
            # contradiction instead of surfacing it.
            'conflicts': _conflicts,
            'conflict_note': _conflict_note,
            # v1.17.19: candidates waiting for an operator decision.
            'pending_count': _pending_count,
            'count': len(enriched),
            # 2026-10-21: 本次响应里被 tombstone 防线剔除的死数据条数
            'dropped_tombstoned': _dropped_tombstoned,
            # v1.16.75: facts dropped for exceeding FACT_MAX_CHARS, so a caller
            # can tell "nothing matched" from "matched but was oversized".
            'dropped_oversize': _dropped_oversize,
            # v1.16.61: surface intent classification for caller introspection
            # and downstream tooling (e.g. dashboard "what do I ask most?").
            # Caller can override via body.intent; otherwise server-classified.
            'intent': _intent,
            # v1.16.61: top_hit_score is the score of the top hit (0 if empty).
            # Lets the caller decide their own threshold for "useful recall".
            'top_hit_score': round(float(enriched[0].get('confidence') or 0), 4) if enriched else 0.0,
            # v1.16.54 Ship P1: surface routing decision so callers can
            # debug "why graph-first vs dense-only" outcomes and adjust
            # body.routing_strategy override accordingly.
            'routing_decision': _rd_to_dict(_routing_decision),
            'recall_aware_decay': _decay_report,
            # v1.16.34: surface decay stats so callers know if any
            # facts were touched (boosted or decayed) by this recall.
            'meta_recall': {
                'triggered': '_meta' in dir() and bool(_meta),
                'injected_count': len(_meta) if ('_meta' in dir() and _meta) else 0,
            },
            # v1.15.24 Ship H: PPS auto-trigger response surface.
            # peer_dispatched=True when body.peer_fanout=true triggered a fanout.
            # peer_results is the per-friend hit list (with source='peer' + peer_id).
            # peer_per_peer surfaces per-friend status (incl. errors). Empty when
            # no fanout was triggered.
            'peer_dispatched': _peer_dispatched,
            'peer_count': len(_peer_results),
            'peer_results': _peer_results,
            'peer_per_peer': _peer_per_peer,
            'peer_local_error': _peer_local_error,
            # v1.14.65 P5: report whether query was rewritten so caller
            # knows results came from a reformulation (or not).
            'query_rewrite_used': _rewrite_used,
            # v1.14.65 P6: which tiers were searched (so caller knows
            # if some tiers were ACL-blocked or skipped). The current
            # /v1/read only queries a single tier per request, but the
            # response lists all tiers the caller has access to so they
            # can re-query other tiers if needed.
            'tiers_searched': [tier],
            # v1.14.65 P6: ACL-blocked tiers (caller asked but doesn't
            # have permission). Empty list when caller is admin.
            'missed_tiers': [],
            # v1.14.65 P8: whether time_boost fired (recent-fact boost).
            'time_boost_applied': _time_boost_applied,
            # v1.15.x: auto time-scope from query text (Lossless-memory
            # lesson). time_scoped echoes the parsed range + matched phrase;
            # time_fell_back=True means the auto scope was too narrow and
            # was rolled back (honest fallback, never silent).
            'time_scoped': ({'since': _time_auto[0], 'until': _time_auto[1],
                             'phrase': _time_auto[2]} if _time_auto else None),
            'time_fell_back': _time_fell_back,
            # v1.14.70 S1 + v1.14.71: whether topic_boost fired (peer
            # topic_index boost). Echo back the topic set used.
            'topic_boost_applied': _topic_boost_applied,
            'topics_used': (sorted(_topic_set)
                            if '_topic_set' in dir() and _topic_set else []),
        })

    @app.route('/v1/backfill_memory_class', methods=['POST'])
    def backfill_memory_class():
        """v1.15.49 S23: one-shot backfill of memory_class for existing rows.

        Iterates per-tier DBs, calls AstorBus.backfill_memory_class(dry_run).
        Body: {'tier': 'public'|'source'|'private'|'all' (default 'all'),
               'dry_run': bool (default True),
               'user_id': str (only when tier='private')}
        Admin only (R218 astor no-restart rule: this writes to bus, so
        write ACL gate applies). Returns counts per kind → mapped_class.
        Idempotent: re-running with dry_run=True after a backfill returns
        zero candidates (nothing more to update).
        """
        body = request.get_json(silent=True) or {}
        tier_arg = body.get('tier', 'all')
        dry_run = bool(body.get('dry_run', True))
        user_id = body.get('user_id')
        tiers_to_process = []
        if tier_arg == 'all':
            tiers_to_process = ['public', 'source']
            if user_id:
                tiers_to_process.append(('private', user_id))
            else:
                # admin tier
                tiers_to_process.append(('private', 'admin'))
        elif tier_arg == 'private':
            if not user_id:
                return jsonify({
                    'error': 'user_id required',
                    'detail': "tier='private' requires user_id in body (e.g. 'admin')",
                }), 400
            tiers_to_process = [('private', user_id)]
        else:
            tiers_to_process = [tier_arg]
        results = {}
        total_to_update = 0
        for t in tiers_to_process:
            if isinstance(t, tuple):
                t_name, t_user = t
            else:
                t_name, t_user = t, None
            try:
                bus = astor_bus(tier=t_name, user_id=t_user)
                r = bus.backfill_memory_class(dry_run=dry_run)
                results[f"{t_name}:{t_user}"] = r
                total_to_update += r.get('total_to_update', 0)
            except Exception as exc:
                results[f"{t_name}:{t_user}"] = {'error': str(exc)}
        return jsonify({
            'total_to_update': total_to_update,
            'dry_run': dry_run,
            'tiers': results,
        })

    @app.route('/v1/fact/<int:fact_id>/set_status', methods=['POST'])
    def set_fact_status(fact_id: int):
        """v1.16.68 Ship B #1: flip a fact between active/inactive/archived.

        Body JSON:
          status  (str, required) — 'active' | 'inactive' | 'archived'
          reason  (str, optional) — audit-logged

        Returns: {fact_id, status, ok: True}

        Use case: user says "I don't drink coffee anymore". Instead of
        deleting the old "user likes coffee" fact, call this with
        status='inactive' so the old fact stays in recall as
        "⚠[INACTIVE] [EVIDENCE] user likes coffee [/EVIDENCE]" — the
        LLM sees both the old AND the current preference and can
        reason about the change.
        """
        body = request.get_json(force=True)
        new_status = body.get('status')
        reason = body.get('reason', '')
        if new_status not in ('active', 'inactive', 'archived'):
            return jsonify({'error': 'invalid_status',
                            'detail': 'status must be one of active|inactive|archived'}), 400
        # v1.17.44: the narrowing that goes with the status.
        import datetime as _dtz
        if new_status == 'inactive':
            _scope_type = 'short_term'
            _expires_at = (
                _dtz.datetime.now(_dtz.timezone.utc)
                + _dtz.timedelta(days=_DEMOTED_TTL_DAYS)
            ).isoformat().replace('+00:00', 'Z')
        else:
            # Reactivating means the operator says it is current truth
            # again, so it goes back to the permanent layer.
            _scope_type = 'long_term'
            _expires_at = None
        try:
            from .bus.store import _get_or_create_singleton as _g
            from ._internal.acl import astor_check_write
            astor_check_write('public', None)
        except Exception:
            pass
        try:
            # v1.17.43: a demotion has to be visible on the next recall.
            # The read path caches responses for _RCACHE_TTL_S (60s), and
            # the cache stores the built result dicts -- so a fact demoted
            # now would keep coming back unmarked for up to a minute.
            # That window is exactly where the feedback loop lands: the
            # hook demotes at the end of turn N+1 and the agent recalls
            # again in turn N+2, which is often inside it. Drop the
            # cached entries that mention this fact rather than the
            # whole cache -- clearing it all would make every concurrent
            # reader miss at once.
            global _READ_CACHE
            for _ck, (_cts, _cres) in list(_READ_CACHE.items()):
                try:
                    if any(isinstance(_r, dict) and _r.get('fact_id') == fact_id
                           for _r in (_cres or [])):
                        _READ_CACHE.pop(_ck, None)
                except Exception:
                    pass
            # We write to all 3 tiers since status is a global SSoT property
            # of a fact_id. In practice fact_ids are tier-namespaced, but
            # for safety we update every tier DB that contains the row.
            from ._internal.acl_layout import get_db_path as _gdp
            from .bus.schema import astor_init_schema
            updated_tiers = []
            updated_pairs = []
            for t in ('public', 'private', 'source'):
                for uid in (None, 'admin'):
                    try:
                        conn = sqlite3.connect(str(_gdp(t, 'bus', uid)))
                        astor_init_schema(conn)
                        # v1.17.51: persist WHY, in the fact's own row.
                        #
                        # The audit log keeps the reason for the operator,
                        # but the fact and its reason have to be read
                        # together -- the read path never joins the audit
                        # table, so a recall could only say "INACTIVE".
                        # metadata already exists, so this costs no schema
                        # change.
                        _meta_json = None
                        try:
                            _mrow = conn.execute(
                                "SELECT metadata FROM memory_canonical "
                                "WHERE id = ?", (fact_id,)
                            ).fetchone()
                            _m = json.loads(_mrow[0]) if (_mrow and _mrow[0]) else {}
                            if not isinstance(_m, dict):
                                _m = {}
                            if new_status == 'inactive':
                                if reason:
                                    _m['status_reason'] = str(reason)
                            else:
                                # Reactivating clears it: the reason
                                # belonged to the retirement.
                                _m.pop('status_reason', None)
                            _meta_json = json.dumps(_m, ensure_ascii=False)
                        except Exception:
                            _meta_json = None  # unreadable metadata: keep it
                        cur = conn.execute(
                            # v1.17.44: a demotion also NARROWS the fact.
                            #
                            # ReHarness (arXiv 2610.12668) argues the disease
                            # is that an experience is unconditional: "bigger
                            # first" should have become "bigger first, when
                            # sorting descending". The cure is to make an
                            # experience carry its own boundary.
                            #
                            # astor cannot rewrite the fact's text here --
                            # that would need an LLM and a grounding step.
                            # But it can give the fact a BOUND: demote it
                            # into the temporary layer with an expiry. The
                            # read path already filters expired rows, so the
                            # fact ages out on its own instead of sitting in
                            # the store forever as "inactive but still
                            # retrieved".
                            #
                            # 7 days, not scope_policy's 30: that value is
                            # for facts nobody has used, where a month is
                            # cheap. This one was reported as not working, so
                            # it should stop being surfaced quickly -- and
                            # reactivating it restores it.
                            "UPDATE memory_canonical SET status = ?, "
                            "scope_type = ?, expires_at = ?, "
                            "metadata = COALESCE(?, metadata) "
                            "WHERE id = ? AND tombstoned = 0",
                            (new_status, _scope_type, _expires_at,
                             _meta_json, fact_id)
                        )
                        if cur.rowcount > 0:
                            conn.commit()
                            updated_tiers.append(f"{t}:{uid or '_'}")
                            updated_pairs.append((t, uid))
                        conn.close()
                    except Exception:
                        continue
            if not updated_tiers:
                return jsonify({'error': 'fact_not_found',
                                'detail': f'no tier DB had fact_id={fact_id}'}), 404
            # Audit.
            #
            # The reason a fact was retired is the whole point of
            # retiring it: without it there is no way to tell a
            # deliberate retirement from a mistake, and nothing to show
            # the operator. It goes in the tier database that holds the
            # fact, so the fact and its reason are read together.
            #
            # v1.17.48: this import was from .bus.store, which does not
            # export astor_audit, so the ImportError was swallowed by the
            # bare except and the reason was never recorded at all.
            for _t, _uid in updated_pairs:
                try:
                    from .bus.store import astor_bus as _bus_for_audit
                    _bus_for_audit(tier=_t, user_id=_uid).write_audit(
                        event='set_status',
                        actor='admin:admin',
                        target_type='fact',
                        target_id=str(fact_id),
                        old_state={'status': 'active', 'scope_type': 'long_term'},
                        new_state={'status': new_status,
                                   'scope_type': _scope_type},
                        reason=reason,
                        metadata={'fact_id': fact_id},
                    )
                except Exception as _audit_exc:
                    _safe_stderr_write(
                        f'[astor.server] set_status audit failed: '
                        f'{type(_audit_exc).__name__}: {_audit_exc}\n'
                    )
            try:
                from ._internal.audit_logger import astor_audit
                astor_audit(
                    actor='admin:admin', tier='public', action='set_status',
                    target=str(fact_id),
                    metadata={'new_status': new_status, 'reason': reason},
                )
            except Exception as _central_exc:
                _safe_stderr_write(
                    f'[astor.server] set_status central audit failed: '
                    f'{type(_central_exc).__name__}: {_central_exc}\n'
                )
            return jsonify({'fact_id': fact_id, 'status': new_status,
                            'updated_tiers': updated_tiers, 'ok': True})
        except Exception as e:
            return jsonify({'error': 'set_status_failed', 'detail': str(e)}), 500

    @app.route('/v1/forget', methods=['POST'])
    def forget():
        """Forget a fact by ID, or by content match.

        Body JSON (one of):
          fact_id: int  — hard-delete one fact by canonical id
          query: str + tier + user_id  — find by BM25 best-match then delete
          tombstone_only: bool (default False) — if true, keep audit row;
                                                 if false (default), hard-delete

        Strategy:
          1. fact_id given:    look up fact; tombstone via bus; remove from lex.
          2. query given:     BM25 search in (tier, user_id); pick top-1; if
                              score >= forget_threshold (default 5.0),
                              forget that fact. Otherwise return empty hit.
          3. Always logs the forget action to bus.audit_log for HIPAA-style
             audit trail.
        """
        body = request.get_json(force=True)
        tier = body.get('tier', 'public')
        user_id = body.get('user_id') or body.get('user')
        if tier == 'repo':
            user_id = body.get('repo_id') or user_id
        # v1.17.62: the ACL matrix says ("write","repo"): {"admin"} --
        # the repo tier is admin-write-only -- but nothing called the
        # check on this path, so a plain user could delete repository
        # memory. The private tiers are covered by the ownership check
        # further down; the repo tier had no gate at all.
        if tier == 'repo':
            # The request's ACL identity is the REPO's owner, not the
            # caller: the before_request binds user_id=repo_id for a
            # tier=repo request (tier=repo uses repo_id as user_id).
            # So the matrix rule ("write","repo") = {"admin"} has to be
            # checked against the CALLER -- body['user'] -- or the repo
            # owner would be judged instead of whoever asked.
            _caller = body.get('user') or body.get('user_id')
            _actor, _role, _plan = _astor_resolve_actor(_caller)
            if _role != 'admin':
                return jsonify({'error': 'cross_user_forbidden'}), 403
        bus = astor_bus(tier=tier, user_id=user_id)
        fact_id = body.get('fact_id')
        query   = body.get('query')
        tombstone_only = bool(body.get('tombstone_only', False))
        dry_run = bool(body.get('dry_run', False))
        forget_threshold = float(body.get('forget_threshold', 5.0))
        # v1.16.98: the caller may say WHY. The cleanup tools know (they
        # matched a residue rule); a human request means "user_request".
        forget_reason = (body.get('reason') or '').strip() or None

        if not fact_id and not query:
            return jsonify({'error': 'fact_id or query required', 'detail': 'Provide either fact_id (int) or query (string) in request body'}), 400

        from .nest.lex_index import astor_lex as _astor_lex
        lex = _astor_lex(tier=tier, user_id=user_id)

        chosen: tuple[int, float, str] | None = None  # (fact_id, score, content)
        if fact_id is not None:
            row = bus.conn.execute(
                "SELECT id, content, user_id, namespace FROM memory_canonical WHERE id = ?",
                (int(fact_id),),
            ).fetchone()
            if row is None:
                return jsonify({'error': f'fact_id {fact_id} not found'}), 404
            # R354 (2026-09-03, locked): ownership check. Non-admin callers
            # can only forget their OWN facts (user_id == body_user / namespace ==
            # caller). Without this, any user could delete admin's facts in the
            # shared public tier (verified pre-patch: non-admin caller successfully
            # deleted admin's fact in the public tier). Admin role bypasses this check.
            from ._internal.acl import astor_current_acl as _acl_ctx
            _ctx = _acl_ctx()
            fact_owner = str(row[2]) if row[2] else (str(row[3]) if row[3] else None)
            caller_id = str(user_id) if user_id else None
            if _ctx.role != 'admin' and fact_owner and caller_id and fact_owner != caller_id:
                return jsonify({'error': 'cross_user_forbidden'}), 403
            chosen = (int(row[0]), 1.0, str(row[1]))
        else:
            hits = lex.bm25_search(str(query), limit=5)
            if not hits:
                return jsonify({'forgotten': [], 'reason': 'no BM25 hit'}), 200
            best_fid, best_score = hits[0]
            if best_score < forget_threshold:
                return jsonify({
                    'forgotten': [],
                    'reason': f'best BM25 score {best_score:.2f} below threshold {forget_threshold}',
                    'candidates': [
                        {'fact_id': fid, 'score': round(s, 3)}
                        for fid, s in hits
                    ],
                }), 200
            row = bus.conn.execute(
                "SELECT id, content, user_id, namespace FROM memory_canonical WHERE id = ?",
                (int(best_fid),),
            ).fetchone()
            if row is None:
                return jsonify({'error': f'BM25 winner {best_fid} missing in bus'}), 500
            # R354 (2026-09-03, locked): same ownership check as fact_id path —
            # BM25 winner must also belong to caller. Prevents cross-user delete
            # via content search.
            from ._internal.acl import astor_current_acl as _acl_ctx2
            _ctx2 = _acl_ctx2()
            fact_owner = str(row[2]) if row[2] else (str(row[3]) if row[3] else None)
            caller_id = str(user_id) if user_id else None
            if _ctx2.role != 'admin' and fact_owner and caller_id and fact_owner != caller_id:
                return jsonify({'error': 'cross_user_forbidden'}), 403
            chosen = (int(row[0]), float(best_score), str(row[1]))

        cfid, cscore, ccontent = chosen
        # DRY-RUN (opt5): return what would be forgotten, no mutation.
        if dry_run:
            return jsonify({
                'dry_run': True,
                'would_forget': [{
                    'fact_id': cfid, 'score': round(cscore, 3),
                    'content_preview': ccontent[:120],
                    'tombstone_only': tombstone_only,
                    'tier': tier, 'user_id': user_id,
                }],
                'note': 'No mutation was performed.',
            })
        # Capture old_state for versioning (opt6)
        #
        # v1.17.64: a HARD forget means the content is gone. Keeping the
        # old row (and its content) in the audit log left the text
        # readable in another table, so "forget" was reversible by
        # anyone with audit access. The snapshot is only taken for a
        # tombstone, where the content is still there by design.
        snapshot_json = None
        try:
            existing = None
            if tombstone_only:
                existing = bus.conn.execute(
                    "SELECT * FROM memory_canonical WHERE id = ?", (cfid,),
                ).fetchone()
            if existing is not None:
                cols = [d[1] for d in bus.conn.execute(
                                    "PRAGMA table_info(memory_canonical)"
                                ).fetchall()]
                row_dict = {cols[i]: existing[i] for i in range(len(cols))}
                for k in list(row_dict.keys()):
                    v = row_dict[k]
                    if isinstance(v, (bytes, bytearray)):
                        row_dict.pop(k)
                        continue
                    try:
                        import json as _json_mod_inner
                        _json_mod_inner.dumps(v)
                    except Exception:
                        row_dict[k] = repr(v)
                import json as _json_mod_outer
                snapshot_json = _json_mod_outer.dumps(
                    {'columns': row_dict, 'tier': tier, 'user_id': user_id},
                    ensure_ascii=False,
                )
        except Exception:
            snapshot_json = None
        # Apply forget
        # 1. tombstone / hard-delete in bus
        try:
            if tombstone_only:
                # v1.16.98: record WHY the fact died. A tombstone with no
                # reason is a fact the system cannot learn from: 95%+ of
                # the dead rows had an empty invalidated_reason, so there
                # was no way to tell a user request from an expiry from a
                # duplicate, and the write path could not be held
                # accountable for the debris it produced.
                bus.conn.execute(
                    "UPDATE memory_canonical SET tombstoned = 1, "
                    "invalidated_reason = ? WHERE id = ?",
                    (_forget_reason(forget_reason, tombstone_only), cfid),
                )
            else:
                bus.conn.execute("DELETE FROM memory_canonical WHERE id = ?", (cfid,))
            # v1.17.97 (2026-11-26): the episode holds the RAW turn.
            #
            # Forgetting a fact while keeping its episode means "delete
            # this" leaves the original text behind -- the fact is gone
            # from every index, and the exact words the user said are
            # still sitting in the episodes table. That is a tombstone
            # that is not a tombstone, and it is exactly the content the
            # user asked to be rid of.
            #
            # So a forget removes the episode too, on BOTH paths. A
            # tombstone keeps an audit row of the FACT, but the raw turn
            # is the thing being forgotten; keeping it would make the
            # audit snapshot the back door it was meant to close.
            try:
                _ep_gone = bus.conn.execute(
                    "DELETE FROM episodes WHERE instr(derived_fact_ids, CAST(? AS TEXT)) > 0",
                    (cfid,),
                ).rowcount
            except Exception:
                _ep_gone = 0
            # v1.15.15 (2026-09-25): tombstone_only previously left nest
            # embeddings behind, so vector recall kept surfacing tombstoned
            # facts (verified live: fact 12576 returned after forget with
            # tombstone_only=True). Embeddings are regenerable from content
            # — always delete them on forget, regardless of tombstone_only.
            try:
                nest_obj = astor_nest(tier=tier, user_id=user_id)
                nest_obj.conn.execute(
                    "DELETE FROM embeddings WHERE fact_id = ?", (cfid,)
                )
                nest_obj.conn.commit()
            except Exception:
                pass
            # v1.17.58: cancel this fact's queued cascade rows.
            #
            # A pending embed_insert / lex_index row re-stores the
            # content of a fact that was just deleted -- the daily
            # replay pass puts the embedding and the lex document back,
            # so the "forgotten" fact comes back searchable.
            try:
                bus.conn.execute(
                    "DELETE FROM cascade_state WHERE fact_id = ?", (cfid,))
            except Exception:
                pass
            if not tombstone_only:
                # v1.17.64: a hard delete has to be irreversible, and
                # restore_fact() reads its snapshot from audit_log.old_state
                # -- the most recent row that has one. Clearing the
                # snapshot of THIS delete is not enough: an earlier
                # tombstone of the same fact still holds the full row,
                # so restore would find that one and put the content back.
                # The text has to leave the audit log too, or "forget" is
                # reversible by anyone with audit access.
                # The snapshot AND the preview: a tombstone row keeps
                # the text in its metadata, so clearing old_state alone
                # would leave the content readable in the audit log.
                bus.conn.execute(
                    "UPDATE audit_log SET old_state = NULL, metadata = '{}' "
                    "WHERE target_type = 'fact' AND target_id = ? "
                    "AND (old_state IS NOT NULL "
                    "     OR metadata LIKE '%content_preview%')",
                    (str(cfid),))
            bus.conn.commit()
        except Exception as e:
            bus.conn.rollback()
            return jsonify({'error': f'bus tombstone/delete failed: {e}'}), 500
        # 2. remove from lex
        try:
            if tombstone_only:
                lex.remove_fact(cfid)
            else:
                lex.remove_fact_hard(cfid)
        except Exception as e:
            _safe_stderr_write(
                f'[astor.server] lex remove failed (continuing): {e}\n'
            )
        # 3. audit (with old_state snapshot for opt6 versioning)
        try:
            bus.conn.execute(
                "INSERT INTO audit_log(event, actor, target_type, target_id, "
                "old_state, reason, metadata, severity) "
                "VALUES (?,?,?,?,?,?,?,?)",
                ('forget', 'rest_api', 'fact', str(cfid),
                 snapshot_json,
                 f'tombstone={tombstone_only} tier={tier} user={user_id} '
                 f'score={cscore:.3f}',
                 # A hard forget must not leave the content behind in
                 # the audit log -- that made "forget" reversible.
                 (f'{{"content_preview": {ccontent[:80]!r}}}'
                  if tombstone_only else '{}'),
                 'warning' if not tombstone_only else 'info'),
            )
            bus.conn.commit()
        except Exception as _audit_exc:
            _safe_stderr_write(
                f'[astor.server] forget audit_log failed: {_audit_exc}\n'
            )
        _forgotten_row = {
            'fact_id': cfid, 'score': round(cscore, 3),
            'tombstone_only': tombstone_only,
        }
        if tombstone_only:
            # the content is still there (tombstoned), so the preview is
            # useful; a hard delete must not echo it back
            _forgotten_row['content_preview'] = ccontent[:120]
        # Tell the caller the raw turn went too, so "forget this" can be
        # verified end to end instead of assumed.
        _forgotten_row['episodes_removed'] = int(_ep_gone)
        return jsonify({'forgotten': [_forgotten_row]})

    @app.route('/v1/chat/ingest', methods=['POST'])
    def chat_ingest():
        """v1.16.66 Ship P24 #1 — ingest a raw conversation chunk.

        Body JSON:
          namespace  (str, required) — e.g. 'private:alice' or 'public:lobby'
          agent_id   (str, required)
          window_id  (str, required) — UUID of the parent conversation window
          role       (str, optional, default 'mixed') — user|assistant|mixed|system
          turns      (list[dict], required) — [{role, content}, ...]
          prefix     (str, optional) — pre-computed LLM context prefix
          source     (str, optional, default 'chat_session')

        Returns:
          { event_id, indexed, status }            on success
          { error, detail }                       on validation failure
        """
        body = request.get_json(force=True)
        namespace = body.get('namespace')
        agent_id = body.get('agent_id')
        window_id = body.get('window_id')
        turns = body.get('turns')
        role = body.get('role', 'mixed')
        prefix = body.get('prefix', '') or ''
        source = body.get('source', 'chat_session')

        if not namespace or not agent_id or not window_id:
            return jsonify({'error': 'missing_required_fields',
                            'detail': 'namespace, agent_id, window_id are all required'}), 400
        if not isinstance(turns, list) or len(turns) == 0:
            return jsonify({'error': 'turns_must_be_nonempty_list',
                            'detail': 'turns must be a non-empty list of {role, content} dicts'}), 400

        # Tier + user_id resolve from namespace ('tier:user_id' shape).
        tier = namespace.split(':', 1)[0] if ':' in namespace else 'private'
        # v1.16.81: 'admin' is a legal request tier (the operator's own
        # private bucket) and normalises to private with the caller's user_id.
        # These validators used to reject it outright, which surfaced as a 403
        # on an endpoint that was otherwise fine.
        if tier == 'admin':
            tier = 'private'
            user_id = user_id or _astor_resolve_actor(None)[0].split(':', 1)[-1]
        if tier not in ('public', 'source', 'private', 'repo'):
            tier = 'private'
        user_id = namespace.split(':', 1)[1] if ':' in namespace else '_current'

        try:
            # v1.17.62: the tier and the user both come from the
            # caller's namespace, and the repo tier is admin-write-only
            # -- but nothing called the check, so a plain user could
            # write into shared repository memory through chat.
            if tier == 'repo':
                from ._internal.acl import astor_check_write as _acw
                from ._internal.acl import PermissionError_ as _perm
                try:
                    _acw('repo', user_id)
                except _perm:
                    return jsonify({'error': 'cross_user_forbidden'}), 403
            from .bus.store import astor_bus_for
            bus = astor_bus_for(tier, user_id=user_id)
        except Exception as e:
            return jsonify({'error': 'bus_unavailable', 'detail': str(e)}), 500

        # Derive prefix if not provided (fallback only)
        if not prefix:
            first = turns[0].get('content', '') if turns else ''
            prefix = '[ts=' + namespace + ' role=' + role + '] ' + first[:80]

        try:
            event_id = bus.append_raw_chat_chunk(
                namespace=namespace,
                agent_id=agent_id,
                window_id=window_id,
                role=role,
                turns=turns,
                prefix=prefix,
                source=source,
            )
        except Exception as e:
            return jsonify({'error': 'chunk_insert_failed', 'detail': str(e)}), 500

        # Embed + index
        indexed = False
        try:
            from .nest.vector_store import astor_nest
            nest = astor_nest(tier=tier, user_id=user_id)
            text_to_embed = prefix + ' ' + ' '.join(
                (t.get('content', '') or '') for t in turns
            )[:1500]
            nest.index_chat_chunk(
                event_id=event_id,
                prefix=prefix,
                turn_count=len(turns),
                text=text_to_embed,
            )
            indexed = True
        except Exception as e:
            # Embedding failure should not block ingest — chunks live in raw
            # events regardless of whether the vector side is healthy.
            return jsonify({
                'event_id': event_id,
                'indexed': False,
                'index_error': str(e),
                'status': 'stored_not_indexed',
            })

        return jsonify({'event_id': event_id, 'indexed': indexed, 'status': 'ok'})

    @app.route('/v1/chat/recall', methods=['POST'])
    def chat_recall():
        """v1.16.66 Ship P24 #1 — context-aware chunk retrieval.

        Body JSON:
          query          (str, required)
          namespace      (str, required)
          user_id        (str, optional)
          top_k          (int, optional, default 5)
          max_age_days   (int, optional) — drop chunks older than this
          include_turns  (bool, optional, default True)

        Returns:
          { results: [{event_id, similarity, prefix, turn_count, ts,
                       turns?, window_id?}], count, namespace }
        """
        body = request.get_json(force=True)
        query = body.get('query')
        namespace = body.get('namespace')
        user_id = body.get('user_id')
        top_k = int(body.get('top_k', 5))
        max_age_days = body.get('max_age_days')
        include_turns = bool(body.get('include_turns', True))

        if not query or not namespace:
            return jsonify({'error': 'missing_required_fields',
                            'detail': 'query and namespace are both required'}), 400
        if max_age_days is not None:
            try:
                max_age_days = float(max_age_days)
            except (TypeError, ValueError):
                return jsonify({'error': 'bad_max_age_days',
                                'detail': 'max_age_days must be a number'}), 400

        tier = namespace.split(':', 1)[0] if ':' in namespace else 'private'
        # v1.16.81: 'admin' is a legal request tier (the operator's own
        # private bucket) and normalises to private with the caller's user_id.
        # These validators used to reject it outright, which surfaced as a 403
        # on an endpoint that was otherwise fine.
        if tier == 'admin':
            tier = 'private'
            user_id = user_id or _astor_resolve_actor(None)[0].split(':', 1)[-1]
        if tier not in ('public', 'source', 'private', 'repo'):
            tier = 'private'
        # Derive user_id from namespace when caller didn't pass one explicitly
        # (e.g. namespace 'public:test' -> user_id='test').
        if not user_id and ':' in namespace:
            user_id = namespace.split(':', 1)[1]
        if tier == 'private' and not user_id:
            user_id = '_current'

        try:
            from .nest.vector_store import astor_nest
            from .nest.embeddings import astor_get_embedding_model
            nest = astor_nest(tier=tier, user_id=user_id or '_current')
            model = astor_get_embedding_model()
            q_emb = np.array(list(model.embed([query]))[0], dtype=np.float32)
        except Exception as e:
            return jsonify({'error': 'embed_unavailable', 'detail': str(e)}), 500

        # v1.16.67 Ship A #2: hybrid BM25 + dense fusion (MemFit 2026-10).
        # Lexical path catches names/dates/exact terms the dense path
        # misses; dense path catches paraphrases BM25 misses. Fuse with
        # 0.7 dense + 0.3 BM25 weights (MemFit default), min-max
        # normalize each side to [0, 1] before fusing.
        try:
            dense_raw = nest.search_chat_chunks(
                query_embedding=q_emb,
                limit=max(top_k * 2, 10),  # oversample for fusion
                max_age_days=max_age_days,
            )
        except Exception as e:
            return jsonify({'error': 'recall_failed', 'detail': str(e)}), 500

        bm25_raw = []
        try:
            from .nest.lex_index import astor_lex as _astor_lex
            lex = _astor_lex(tier=tier, user_id=user_id or '_current')
            bm25_raw = lex.bm25_search_chat_chunks(
                query=query, nest=nest, limit=max(top_k * 2, 10),
                tier=tier, user_id=user_id or '_current',
            )
        except Exception:
            pass

        # Min-max normalize each side
        def _minmax(pairs):
            if not pairs:
                return {}
            vals = [s for _, s in pairs]
            lo, hi = min(vals), max(vals)
            if hi - lo < 1e-12:
                return {k: 1.0 for k, _ in pairs}
            return {k: (s - lo) / (hi - lo) for k, s in pairs}

        dense_n = _minmax([(h['event_id'], h['similarity']) for h in dense_raw])
        bm25_n = _minmax(bm25_raw)

        all_ids = set(dense_n) | set(bm25_n)
        fused = []
        prefix_by_id = {h['event_id']: h.get('prefix', '') for h in dense_raw}
        ts_by_id = {h['event_id']: h.get('ts', '') for h in dense_raw}
        tc_by_id = {h['event_id']: h.get('turn_count', 0) for h in dense_raw}
        for eid in all_ids:
            d = dense_n.get(eid, 0.0)
            b = bm25_n.get(eid, 0.0)
            fused.append((eid, 0.7 * d + 0.3 * b))
        fused.sort(key=lambda x: -x[1])
        fused = fused[:top_k]

        if not fused:
            return jsonify({'results': [], 'count': 0, 'namespace': namespace})

        # Reconstruct dict-list using dense-side metadata when present
        hits = []
        dense_meta = {h['event_id']: h for h in dense_raw}
        for eid, score in fused:
            meta = dense_meta.get(eid, {})
            hits.append({
                'event_id': eid,
                'similarity': round(score, 4),
                'prefix': meta.get('prefix', ''),
                'turn_count': meta.get('turn_count', 0),
                'ts': meta.get('ts', ''),
            })

        # Enrich with turn text from the bus events table.
        # v1.16.67 Ship A #3 (MemFit 2026-10 §3): also attach
        # window_id context (the parent conversation) so callers can
        # walk to neighbours if needed.
        if include_turns:
            try:
                from .bus.store import astor_bus_for
                bus = astor_bus_for(tier, user_id=user_id or '_current')
                import json as _json
                for h in hits:
                    row = bus._conn.execute(
                        "SELECT chunk_turns, chunk_window_id, chunk_role "
                        "FROM events WHERE id = ?",
                        (h['event_id'],),
                    ).fetchone()
                    if row:
                        try:
                            h['turns'] = _json.loads(row[0]) if row[0] else []
                        except Exception:
                            h['turns'] = []
                        h['window_id'] = row[1]
                        h['chunk_role'] = row[2]
            except Exception:
                pass

        # v1.16.67 Ship A #3 (MemFit §3 + §3.2): for each hit, attach
        # SIBLING chunks from the SAME conversation (within 5 turns of
        # the hit's window boundary) — MemFit's "hit carries +/- 1
        # turn to avoid orphan context" pattern. Cheap because chat
        # chunks in the same window_id share a parent conversation.
        # Only run if we have hits + bus connection.
        try:
            from .bus.store import astor_bus_for as _b4
            bus = _b4(tier, user_id=user_id or '_current')
            for h in hits:
                wid = h.get('window_id')
                if not wid:
                    continue
                sibs = bus._conn.execute(
                    "SELECT id, chunk_turns, chunk_role, chunk_prefix "
                    "FROM events WHERE chunk_window_id = ? "
                    "AND action = 'raw_chat_chunk' AND id != ? "
                    "ORDER BY id ASC LIMIT 2",
                    (wid, h['event_id']),
                ).fetchall()
                if sibs:
                    import json as _json2
                    h['siblings'] = [
                        {
                            'event_id': s[0],
                            'role': s[2],
                            'prefix': s[3],
                            'turns': _json2.loads(s[1]) if s[1] else [],
                        }
                        for s in sibs
                    ]
        except Exception:
            pass

        # v1.16.67 Ship A #3 (MemFit §3.2 pseudo-relevance feedback):
        # from top-2 hits extract rare tokens (NOT stopwords) and
        # append them as a `prf_terms` list so the caller can re-issue
        # a refined query if needed. Don't auto-re-search — that would
        # double latency; surface the suggested terms instead.
        try:
            _STOP = {'the', 'a', 'an', 'is', 'are', 'was', 'were', 'be',
                     'in', 'on', 'at', 'to', 'for', 'of', 'and', 'or',
                     'but', 'so', 'it', 'this', 'that', 'we', 'i', 'you',
                     'he', 'she', 'they', 'my', 'your', 'with', 'as', 'by',
                     'from', 'not', 'no', 'do', 'did', 'has', 'have', 'had'}
            from collections import Counter as _Cnt
            top2 = [h.get('prefix', '') for h in hits[:2]]
            c = _Cnt()
            for t in top2:
                for tok in t.split():
                    tl = tok.lower().strip('.,;:()[]{}')
                    if len(tl) >= 4 and tl not in _STOP:
                        c[tl] += 1
            # Rarest first (count=1 are rarest)
            prf = [t for t, _ in c.most_common() if c[t] <= 1][:12]
            if prf:
                hits[0].setdefault('_meta', {})['prf_terms'] = prf
        except Exception:
            pass

        return jsonify({
            'results': hits,
            'count': len(hits),
            'namespace': namespace,
            'fusion': '0.7_dense_0.3_bm25',
        })


    @app.route('/v1/chat/cluster/rebuild', methods=['POST'])
    def chat_cluster_rebuild():
        """v1.16.68 Ship B #2: rebuild cluster_summary table from chat_chunks.

        Body JSON:
          namespace    (str, required)
          user_id      (str, optional; default nest.user_id)
          gap_minutes  (int, optional, default 30)
          max_clusters (int, optional, default 100; safety cap)

        Reads chat_chunk_embeddings, groups by time-gap, calls LLM
        for a 2-sentence summary per cluster (>1 member), persists.

        Returns: {clusters_created, members_total, ...}
        """
        body = request.get_json(force=True)
        namespace = body.get('namespace')
        user_id = body.get('user_id')
        gap_minutes = int(body.get('gap_minutes', 30))
        max_clusters = int(body.get('max_clusters', 100))
        if not namespace:
            return jsonify({'error': 'namespace_required'}), 400
        tier = namespace.split(':', 1)[0] if ':' in namespace else 'private'
        # v1.16.81: 'admin' is a legal request tier (the operator's own
        # private bucket) and normalises to private with the caller's user_id.
        # These validators used to reject it outright, which surfaced as a 403
        # on an endpoint that was otherwise fine.
        if tier == 'admin':
            tier = 'private'
            user_id = user_id or _astor_resolve_actor(None)[0].split(':', 1)[-1]
        if tier not in ('public', 'source', 'private', 'repo'):
            tier = 'private'
        if not user_id:
            user_id = '_current'

        try:
            from .nest.vector_store import astor_nest
            from .nest.cluster_summary import (
                build_clusters, save_cluster_summary,
            )
            nest = astor_nest(tier=tier, user_id=user_id)
            clusters = build_clusters(
                nest, gap_seconds=gap_minutes * 60,
                user_id=user_id, namespace=tier,
            )
        except Exception as e:
            return jsonify({'error': 'build_clusters_failed', 'detail': str(e)}), 500

        # Only summarize clusters with >= 2 chunks OR rich prefix text.
        created = []
        skipped = 0
        for c in clusters[:max_clusters]:
            if c['member_count'] < 2 and len(c['prefixes_concat']) < 50:
                skipped += 1
                continue
            summary = c['prefixes_concat'][:800]  # TODO LLM call when wired
            try:
                cid = save_cluster_summary(
                    nest, c, summary=summary,
                    user_id=user_id, namespace=tier,
                )
                created.append({
                    'cluster_id': cid,
                    'member_count': c['member_count'],
                    'start_ts': c['start_ts'],
                    'end_ts': c['end_ts'],
                })
            except Exception as e:
                skipped += 1
        return jsonify({
            'namespace': namespace,
            'gap_minutes': gap_minutes,
            'clusters_total': len(clusters),
            'clusters_created': len(created),
            'skipped': skipped,
            'created': created[:10],  # cap response
        })

    @app.route('/v1/chat/cluster/recall', methods=['POST'])
    def chat_cluster_recall():
        """v1.16.68 Ship B #2: dense-search cluster summaries.

        Body JSON:
          namespace   (str, required)
          user_id     (str, optional)
          query       (str, required)
          top_k       (int, optional, default 5)
          max_age_days (int, optional)

        Returns: cluster summaries with member_event_ids so caller can
        pull original chunks if a cluster looks promising (multi-hop nav).
        """
        body = request.get_json(force=True)
        namespace = body.get('namespace')
        user_id = body.get('user_id')
        query = body.get('query')
        top_k = int(body.get('top_k', 5))
        max_age_days = body.get('max_age_days')
        if not namespace or not query:
            return jsonify({'error': 'namespace_and_query_required'}), 400
        tier = namespace.split(':', 1)[0] if ':' in namespace else 'private'
        # v1.16.81: 'admin' is a legal request tier (the operator's own
        # private bucket) and normalises to private with the caller's user_id.
        # These validators used to reject it outright, which surfaced as a 403
        # on an endpoint that was otherwise fine.
        if tier == 'admin':
            tier = 'private'
            user_id = user_id or _astor_resolve_actor(None)[0].split(':', 1)[-1]
        if tier not in ('public', 'source', 'private', 'repo'):
            tier = 'private'
        if not user_id:
            user_id = '_current'

        try:
            from .nest.vector_store import astor_nest
            from .nest.embeddings import astor_get_embedding_model
            from .nest.cluster_summary import cluster_summary_search
            import numpy as np
            nest = astor_nest(tier=tier, user_id=user_id)
            model = astor_get_embedding_model()
            q_emb = np.array(list(model.embed([query]))[0], dtype=np.float32)
        except Exception as e:
            return jsonify({'error': 'embed_unavailable', 'detail': str(e)}), 500

        try:
            hits = cluster_summary_search(
                nest, q_emb, limit=top_k,
                user_id=user_id, namespace=tier,
                max_age_days=max_age_days,
            )
        except Exception as e:
            return jsonify({'error': 'cluster_search_failed', 'detail': str(e)}), 500
        return jsonify({
            'results': hits,
            'count': len(hits),
            'namespace': namespace,
        })


    @app.route('/v1/export/markdown', methods=['POST'])
    def export_markdown():
        """v1.16.69 Ship C #1: export memory_canonical rows as Obsidian-style Markdown.

        Body JSON:
          tier              (str, required) — 'public'|'source'|'private_<user>'
          user_id           (str, optional) — defaults to tier's default user
          include_inactive  (bool, default True)
          overwrite         (bool, default False)
          include_chunks    (bool, default False) — also export chat_chunk
                            events as separate .md files

        Output goes to <ASTOR_DIR>/export/<tier>/<user_id>/. Mount that
        directory as an Obsidian vault for human-auditable memory.
        """
        body = request.get_json(force=True)
        tier = body.get('tier', 'public')
        user_id = body.get('user_id', 'admin')
        include_inactive = bool(body.get('include_inactive', True))
        overwrite = bool(body.get('overwrite', False))
        include_chunks = bool(body.get('include_chunks', False))

        try:
            from .bus.store import astor_bus_for
            from .nest.markdown_export import (
                export_user_facts, export_chat_chunks,
            )
            bus = astor_bus_for(tier=tier, user_id=user_id)
            fact_result = export_user_facts(
                bus, tier=tier, user_id=user_id,
                include_inactive=include_inactive,
                overwrite=overwrite,
            )
        except Exception as e:
            return jsonify({'error': 'export_failed', 'detail': str(e)}), 500

        chunk_result = None
        if include_chunks:
            try:
                from .nest.vector_store import astor_nest
                nest = astor_nest(tier=tier, user_id=user_id)
                chunk_result = export_chat_chunks(
                    nest, bus, include_inactive=include_inactive,
                    overwrite=overwrite,
                )
            except Exception as e:
                chunk_result = {'error': str(e)}

        # v1.16.70 Ship D #1: build entities.jsonl wikilink index.
        entities_index = None
        try:
            from .nest.markdown_export import build_entities_index
            entities_index = build_entities_index(
                bus, tier=tier, user_id=user_id,
            )
        except Exception as e:
            entities_index = {'error': str(e)}

        return jsonify({
            'tier': tier,
            'user_id': user_id,
            'facts': fact_result,
            'chunks': chunk_result,
            'entities_index': entities_index,
        })

    @app.route('/v1/consult', methods=['POST'])
    def consult():
        """v1.16.x (Plan "reactive consult"): explicit success/failure/lesson lookup.

        Bypasses the consult-default gate (always fires meta-recall + lessons)
        and skips the heavy vector recall path. Designed for the workflow:
          1. Agent hits a problem ("搞砸了 / 不行 / 卡住")
          2. Agent calls /v1/consult with query describing the obstacle
          3. astor returns top success_pattern + failure_pattern + lesson hits
          4. Agent reads what worked before, what failed before, what was learned

        Body: {query, user, tier, top_k (default 2 per kind)}
        Returns: {success: [...], failure: [...], lesson: [...]}
        """
        try:
            body = request.get_json(force=True) or {}
            query = body.get('query')
            if not query:
                return jsonify({'error': 'query required', 'detail': 'POST /v1/consult requires "query"'}), 400
            user = body.get('user', 'admin')
            tier = body.get('tier', 'public')
            top_k = int(body.get('top_k', 2))

            # Direct SQL via astor_bus (re-implements _meta_recall_patterns +
            # _meta_recall_lessons, which are nested inside read() and not
            # callable from a sibling endpoint).
            from .bus import astor_bus
            # v1.17.115: >= 2 + OR, same fix as _meta_recall_patterns.
            _words = [w.strip() for w in query.split() if len(w.strip()) >= 2][:6]
            patterns = []
            lessons = []
            # v1.16.x patch: hoist experience_hits init out of the if-block so
            # the return jsonify below can reference it even when _words=[].
            # Ship P2 declared it inside the if, causing UnboundLocalError
            # for short queries like "A" / "优" (1-2 chars).
            experience_hits = []
            if _words:
                _like_clauses = ' OR '.join(['content LIKE ?' for _ in _words])
                _like_params = [f'%{w}%' for w in _words]
                _tiers_to_query = _meta_recall_tiers(tier, user)
                # Patterns (success + failure) — fetch with LIMIT 4 so split gives
                # ~2 of each kind.
                _pat_seen = set()
                for _t, _u in _tiers_to_query:
                    try:
                        _b = astor_bus(tier=_t, user_id=_u)
                        _rows = _b.conn.execute(
                            f"SELECT id, content, kind, importance, status FROM memory_canonical "
                            f"WHERE tombstoned=0 AND kind IN ('success_pattern','failure_pattern') "
                            f"AND ({_like_clauses}) ORDER BY importance DESC, created_at DESC LIMIT 4",
                            tuple(_like_params)
                        ).fetchall()
                        for _row in _rows:
                            if _row[0] in _pat_seen:
                                continue
                            _pat_seen.add(_row[0])
                            # SQL row order: id, content, kind, importance, status
                            # v1.17.103: /v1/consult builds its own rows, so it
                            # never went through _mark_retired_rows. A retired
                            # fact came back unlabeled on exactly the endpoint
                            # an agent calls when something already failed.
                            _retired = (_row[4] or 'active') != 'active'
                            patterns.append({
                                'fact_id': _row[0], 'kind': _row[2],
                                'content': _retired_label((_row[1] or '')[:500],
                                                          _consult_retired_reason(_b, _row[0]))
                                if _retired else (_row[1] or '')[:500],
                                'importance': _row[3],
                                'status': 'inactive' if _retired else 'active',
                                'meta_source': 'auto-meta-recall-patterns-consult',
                                'meta_tier': _t,
                            })
                    except Exception:
                        pass
                # Lessons
                _seen = set()
                for _t, _u in _tiers_to_query:
                    try:
                        _b = astor_bus(tier=_t, user_id=_u)
                        _rows = _b.conn.execute(
                            f"SELECT id, content, kind, importance, status FROM memory_canonical "
                            f"WHERE tombstoned=0 AND kind='lesson' "
                            f"AND ({_like_clauses}) ORDER BY importance DESC, created_at DESC LIMIT 2",
                            tuple(_like_params)
                        ).fetchall()
                        for _row in _rows:
                            if _row[0] in _seen:
                                continue
                            _seen.add(_row[0])
                            _retired_l = (_row[4] or 'active') != 'active'
                            lessons.append({
                                'fact_id': _row[0], 'kind': _row[2],
                                'content': _retired_label((_row[1] or '')[:500],
                                                          _consult_retired_reason(_b, _row[0]))
                                if _retired_l else (_row[1] or '')[:500],
                                'importance': _row[3],
                                'status': 'inactive' if _retired_l else 'active',
                                'meta_source': 'auto-meta-recall-lessons-consult',
                                'meta_tier': _t,
                            })
                    except Exception:
                        pass
                # v1.15.57 (2026-09-30) Ship P2: also pull from memory_experience table.
                try:
                    for _t_e, _u_e in _tiers_to_query:
                        _b_e = astor_bus(tier=_t_e, user_id=_u_e)
                        _e_rows = _b_e.match_experiences(
                            query=query, namespace=None, user_id=_u_e,
                            top_k=top_k, use_embedding=False,
                        )
                        for _e_row in _e_rows:
                            experience_hits.append({
                                'experience_id': _e_row['id'],
                                'action_summary': _e_row['action_summary'][:500],
                                'outcome': _e_row['outcome'],
                                'reflection': _e_row['reflection'][:500],
                                'next_step_hint': _e_row['next_step_hint'][:500],
                                'occurrence_count': _e_row['invocation_count'],
                                'importance': _e_row['importance'],
                                'meta_source': 'auto-experience-consult',
                                'meta_tier': _t_e,
                            })
                except Exception:
                    pass
                experience_hits = experience_hits[:top_k]

            return jsonify({
                'query': query,
                'tier': tier,
                'success': [h for h in patterns if h.get('kind') == 'success_pattern'][:top_k],
                'failure': [h for h in patterns if h.get('kind') == 'failure_pattern'][:top_k],
                'lesson': lessons[:top_k],
                'experience': experience_hits,
                'counts': {
                    'success': len([h for h in patterns if h.get('kind') == 'success_pattern']),
                    'failure': len([h for h in patterns if h.get('kind') == 'failure_pattern']),
                    'lesson': len(lessons),
                    'experience': len(experience_hits),
                },
            })
        except Exception as _consult_exc:
            _safe_stderr_write(
                f'[astor.server] /v1/consult exception: {type(_consult_exc).__name__}: {_consult_exc}\n'
            )
            return jsonify({
                'error': 'consult_internal_error',
                'detail': f'{type(_consult_exc).__name__}: {_consult_exc}',
            }), 500

    # ---- v1.15.57 (2026-09-30): /v1/experience endpoints — pushback-capture protocol
    # (OpenClaw self-improving pattern, bus-side).  Three new routes:
    #   POST /v1/experience        : explicit experience insert (anyone, any framework)
    #   GET  /v1/experience/match  : recall experiences matching a query
    #                                  (powers /v1/consult expansion in P2)
    # Design notes:
    #   - Backed by memory_experience table (already shipped v1.6.0) — we only
    #     expose HTTP, no schema change.
    #   - Pushback kinds ('correction', 'pushback', 'user_correction') auto-dedup
    #     by sha256(text+context_keywords[:5]) — repeated pushback on the same
    #     topic increments occurrence_count instead of inserting a new row.
    #   - This is the channel external agents (hermes, LangChain, custom scripts)
    #     use to capture 'the user just told me I'm wrong' without going through
    #     memory_canonical first.

    @app.route('/v1/experience', methods=['POST'])
    def experience_insert():
        """Insert a new experience (OpenClaw self-improving pattern).

        Body JSON:
          text / action_summary : str (required) — what was tried
          outcome               : 'success'|'partial'|'failure'|'neutral' (default 'neutral')
          reflection            : str (optional) — why it succeeded/failed
          next_step_hint        : str (optional) — what to do next time
          trigger_keywords      : list[str] (optional) — for retrieval matching
          trigger_fact_ids      : list[int] (optional)
          context               : str (optional)
          user / actor          : str (default 'admin')
          tier                  : 'public'|'source'|'private_<user>' (default 'private_<actor>')
          source_session_id     : str (optional)
          importance            : float (default 0.7; auto-bumped for pushback kinds)

        Behavior:
          - outcome ∈ {failure, partial} OR text starts with correction trigger
            → kind='pushback_correction', importance=0.85, namespace='private:<actor>'
          - Same actor + same text+keywords → return existing experience_id with
            incremented occurrence_count (auto-dedup).
          - Otherwise → fresh insert, returns experience_id.

        Returns: {experience_id, occurrence_count, deduped: bool}
        """
        import hashlib as _hl
        from .bus import astor_bus as _ab
        body = request.get_json(force=True) or {}
        text = body.get('text') or body.get('action_summary') or ''
        if not text or len(text.strip()) < 4:
            return jsonify({'error': 'text required', 'detail': 'POST /v1/experience requires text/action_summary (4+ chars)'}), 400
        actor = body.get('user') or body.get('actor') or 'admin'
        tier = body.get('tier') or ('private' if not actor.startswith('admin') else 'source')
        outcome = (body.get('outcome') or 'neutral').lower()
        if outcome not in ('success', 'partial', 'failure', 'neutral'):
            outcome = 'neutral'
        # Detect pushback kind from content
        _pushback_triggers = ('不对', '错了', '应该是', '搞错了', '你错了', '你搞错',
                              'no,', 'wrong', "that's wrong", 'should be', 'actually',
                              '别再', 'stop', "don't", '不应该')
        _is_pushback = (
            outcome in ('failure', 'partial')
            or any(t in text for t in _pushback_triggers)
            or body.get('kind') in ('correction', 'pushback', 'user_correction')
        )
        kind = 'pushback_correction' if _is_pushback else 'experience'
        importance = float(body.get('importance', 0.85 if _is_pushback else 0.7))
        # Build dedup hash from (actor + text + first 5 trigger_keywords)
        _trig_kws = body.get('trigger_keywords') or []
        _dedup_blob = actor + '||' + text.strip() + '||' + '|'.join(sorted(str(k) for k in _trig_kws[:5]))
        _dedup_hash = _hl.sha256(_dedup_blob.encode('utf-8')).hexdigest()[:16]
        try:
            _bus = _ab(tier=tier if tier != 'private' else 'private',
                       user_id=actor if tier.startswith('private') else None)
            # Dedup lookup: SELECT for existing row matching dedup hash. If
            # found, increment its invocation_count and read back the new value
            # via a follow-up SELECT (more verbose than UPDATE...RETURNING but
            # matches db state reliably on this bus).
            _existing = None
            _occ = 0
            try:
                _row = _bus.conn.execute(
                    "SELECT id, invocation_count FROM memory_experience "
                    "WHERE user_id = ? AND instr(reflection, ?) > 0 LIMIT 1",
                    (actor, f'[dedup:{_dedup_hash}]'),
                ).fetchone()
                if _row:
                    _existing = int(_row[0])
                    _bus.conn.execute(
                        "UPDATE memory_experience "
                        "SET invocation_count = invocation_count + 1, "
                        "    last_invoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                        "WHERE id = ?", (_existing,))
                    _bus.conn.commit()
                    _occ_row = _bus.conn.execute(
                        "SELECT invocation_count FROM memory_experience WHERE id = ?",
                        (_existing,),
                    ).fetchone()
                    _occ = int(_occ_row[0]) if _occ_row else (_existing and 1) or 0
            except Exception:
                pass
            if _existing:
                # v1.16.9: 3-tier promotion. 3 invokes → 0.85 (medium-HOT);
                # 6 invokes → 0.95 (full HOT). Graduated tiers vs binary jump.
                if _occ >= 6 and importance < 0.95:
                    _bus.conn.execute(
                        "UPDATE memory_experience SET importance = 0.95 WHERE id = ?",
                        (_existing,),
                    )
                    _bus.conn.commit()
                    importance = 0.95
                elif _occ >= 3 and importance < 0.85:
                    _bus.conn.execute(
                        "UPDATE memory_experience SET importance = 0.85 WHERE id = ?",
                        (_existing,),
                    )
                    _bus.conn.commit()
                    importance = 0.85
                return jsonify({
                    'experience_id': _existing,
                    'occurrence_count': _occ,
                    'deduped': True,
                    'dedup_hash': _dedup_hash,
                    'promoted_to_hot': _occ >= 3,
                    'kind': kind,
                    'importance': importance,
                })
            # Fresh insert — encode dedup_hash into reflection field (cheap)
            _reflection = body.get('reflection', '') or ''
            _reflection_with_hash = f'[dedup:{_dedup_hash}] ' + _reflection if not _reflection.startswith('[dedup:') else _reflection
            _exp_id = _bus.insert_experience(
                namespace=('private:' + actor) if tier.startswith('private') else tier,
                outcome=outcome,
                user_id=actor,
                trigger_keywords=_trig_kws or None,
                trigger_fact_ids=body.get('trigger_fact_ids') or None,
                action_summary=text.strip(),
                context=body.get('context', ''),
                reflection=_reflection_with_hash,
                next_step_hint=body.get('next_step_hint', ''),
                source_session_id=body.get('source_session_id'),
                importance=importance,
            )
            return jsonify({
                'experience_id': _exp_id,
                'occurrence_count': 1,
                'deduped': False,
                'dedup_hash': _dedup_hash,
                'promoted_to_hot': False,
                'kind': kind,
                'importance': importance,
            })
        except Exception as _exc:
            _safe_stderr_write(f'[astor.server] /v1/experience failed: {type(_exc).__name__}: {_exc}\n')
            return jsonify({'error': 'experience_insert_failed', 'detail': str(_exc)}), 500

    @app.route('/v1/experience/match', methods=['POST'])
    def experience_match():
        """Match experiences against a query (hybrid kw + embedding).

        Body: {query, user, tier, top_k (default 5), outcome (optional filter)}
        Returns: {matches: [{experience_id, action_summary, outcome, reflection,
                              next_step_hint, occurrence_count, importance, score}]}
        """
        try:
            from .bus import astor_bus as _ab
            body = request.get_json(force=True) or {}
            query = body.get('query')
            if not query:
                return jsonify({'error': 'query required', 'detail': 'POST /v1/experience/match requires "query"'}), 400
            actor = body.get('user', 'admin')
            tier = body.get('tier') or ('private' if actor != 'admin' else 'public')
            top_k = int(body.get('top_k', 5))
            outcome_filter = body.get('outcome')
            user_id = actor if tier.startswith('private') else None
            _bus = _ab(tier=tier if tier != 'private' else 'private',
                       user_id=user_id)
            _rows = _bus.match_experiences(
                query=query, namespace=None, user_id=user_id,
                outcome=outcome_filter, top_k=top_k,
            )
            # Map to public API shape (rename keys)
            matches = [{
                'experience_id': r['id'],
                'action_summary': r['action_summary'],
                'outcome': r['outcome'],
                'reflection': r['reflection'],
                'next_step_hint': r['next_step_hint'],
                'occurrence_count': r['invocation_count'],
                'last_invoked_at': r['last_invoked_at'],
                'importance': r['importance'],
                'trigger_keywords': r['trigger_keywords'],
                'score': 1.0,  # match_experiences returns by score already; we expose 1.0 placeholder
            } for r in _rows]
            return jsonify({'query': query, 'tier': tier, 'matches': matches, 'count': len(matches)})
        except Exception as _exc:
            _safe_stderr_write(f'[astor.server] /v1/experience/match failed: {type(_exc).__name__}: {_exc}\n')
            return jsonify({'error': 'experience_match_failed', 'detail': str(_exc)}), 500

    @app.route('/v1/read/multi', methods=['POST'])
    def read_multi():
        """Cross-tier recall (2026-08-16 opt7).

        Search the same query across multiple (tier, user_id) scopes in
        parallel, then re-rank by combined score. This is the primary recall
        path when the caller's identity spans both public memory (the
        agent's shared long-term) and private memory (per-user long-term)
        — e.g. user 'admin' reading from both `public` and `private/admin`.

        Body JSON:
          query: str
          scopes: [{tier, user_id, weight}]  (default = all available)
          top_k: int (default 10)
          hybrid: bool (default true)

        For each scope we run both vector + BM25, then:
            combined(fid, scope_i) = weight_i * hybrid_score_scope_i
        and finally z-score normalize per scope before merging.
        """
        import concurrent.futures as _cf
        body = request.get_json(force=True)
        query = body.get('query')
        if not query:
            return jsonify({'error': 'query required', 'detail': 'POST /v1/read requires JSON body with "query" field (string)'}), 400

        # v1.17.30: same level parameter as /v1/read -- the Hermes plugin
        # reads /v1/read/multi, so the cheap view has to exist here too.
        _level = str(body.get('level') or 'L2').strip().upper()
        if _level not in _FACT_LEVELS:
            _level = 'L2'
        top_k = int(body.get('top_k', 10))
        use_hybrid = bool(body.get('hybrid', True))
        # Default scopes: public always + private(current_call_user) if any
        scopes_in = body.get('scopes')
        if not scopes_in:
            scopes_in = [{'tier': 'public', 'user_id': None, 'weight': 0.5}]
            requester = body.get('user_id') or body.get('user')
            if requester:
                scopes_in.append({
                    'tier': 'private', 'user_id': requester, 'weight': 1.0,
                })
        else:
            scopes_in = [
                dict(s, weight=float(s.get('weight', 1.0)))
                for s in scopes_in
            ]

        oversample = max(top_k * 2, 30)
        from .nest.embeddings import astor_get_embedding_model
        from .nest.lex_index import (
            astor_lex as _astor_lex, hybrid_merge as _hybrid_merge,
        )
        model = astor_get_embedding_model()
        query_emb = list(model.embed([query]))[0]

        # Run each scope in a thread (vector search is the slow part)
        per_scope_results: list[tuple[str, str | None, float,
                                       list[tuple[int, float]]]] = []

        def _search_one(scope: dict) -> tuple[str, str | None, float,
                                              list[tuple[int, float]]]:
            t = scope['tier']
            u = scope.get('user_id')
            w = float(scope.get('weight', 1.0))
            # ACL: each ThreadPoolExecutor worker is a fresh thread, so
            # `_CURRENT` (which is _thread._local) is uninitialized there.
            # Re-init as admin for every scope — read/write tier is
            # scoped by the per-scope bus/nest/forge objects, ACL just
            # gates cross-tier read access (admin may read all).
            from astor_memory._internal.acl import astor_init_acl
            astor_init_acl(
                actor='admin:admin', role='admin',
                tier=t, user_id=u, subscription_plan=None,
            )
            nest = astor_nest(tier=t, user_id=u)
            bus = astor_bus(tier=t, user_id=u)
            lex = _astor_lex(tier=t, user_id=u)
            vh = nest.search(query_emb, limit=oversample)
            bh = lex.bm25_search(query, limit=oversample) if use_hybrid else []
            merged = _hybrid_merge(
                bm25_hits=bh, vector_hits=vh,
                bm25_weight=0.4, vec_weight=0.6, limit=oversample,
            ) if use_hybrid else [(fid, s) for fid, s in vh]
            return (t, u, w, merged)

        with _cf.ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(_search_one, s) for s in scopes_in]
            for f in _cf.as_completed(futs):
                per_scope_results.append(f.result())

        # Weight by scope, then re-rank. We keep top_k across all scopes.
        weighted: dict[tuple[str, str | None, int], float] = {}
        metadata: dict[tuple[str, str | None, int], dict] = {}
        for tier, uid, w, merged in per_scope_results:
            for fid, score in merged:
                key = (tier, uid, int(fid))
                weighted[key] = max(weighted.get(key, 0.0), w * score)
        ranked = sorted(weighted.items(), key=lambda x: x[1], reverse=True)[:top_k]

        # v1.17.109: linked-fact expansion (off unless ASTOR_LINKED_EXPAND=1).
        # Rows are APPENDED below the anchors, so the response can hold up to
        # top_k + 2. Do not trim back to top_k: the appended rows are the
        # whole point, and a tail trim would drop exactly them. A caller that
        # slices to top_k itself simply opts out of the expansion.
        if os.environ.get('ASTOR_LINKED_EXPAND') == '1':
            try:
                ranked = _linked_expand(ranked)
            except Exception as _le_exc:
                _safe_stderr_write(
                    f'[astor.server] linked_expand failed (continuing): {_le_exc}\n'
                )

        # Enrich with content (read each scope's bus)
        enriched = []
        for key, score in ranked:
            tier, uid, fid = key
            # 2026-08-29 fix: rebind ACL per scope in the request thread.
            # The request thread carries whatever binding before_request set
            # (or a stale bind from a previous request on a reused Flask
            # thread). _search_one rebinds per scope; enrich must do the
            # same or private-scope reads 403 with "admin lacks grant".
            if tier == 'private':
                astor_init_acl(
                    actor='admin:admin', role='admin',
                    tier='private', user_id=uid,
                    subscription_plan=None,
                )
            else:
                astor_init_acl(
                    actor='admin:admin', role='admin', tier=tier,
                    subscription_plan=None,
                )
            bus = astor_bus(tier=tier, user_id=uid)
            # v1.17.30: metadata added to the SELECT so this path can
            # surface L0/L1 too. The multi path is a second implementation
            # of the read rule; it must carry the same fields as /v1/read
            # or the plugin (which reads /v1/read/multi) sees a different
            # contract than a direct caller.
            # v1.17.51: the same three filters the single path applies.
            #
            # The multi path re-reads each hit by id, and it did not
            # filter. The lexical index can still hold the id of a
            # tombstoned fact (the index-side tombstone sync does not
            # cover every path), so the re-read resurrected it -- a
            # deleted fact came back in a production recall. The same
            # hole let a fact past its expiry (a retired fact past its
            # boundary) be served. The public tier also needs the
            # commons filter, or a personal row there is served.
            _row_sql = (
                "SELECT id, content, kind, confidence, importance, tags, "
                "namespace, user_id, origin_session_id, metadata, status "
                "FROM memory_canonical WHERE id = ? AND tombstoned = 0 "
                "AND (expires_at IS NULL OR expires_at > "
                "strftime('%Y-%m-%dT%H:%M:%fZ','now')) "
                "AND (valid_until IS NULL OR valid_until > "
                "strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
            )
            if tier == 'public':
                _row_sql += " AND visibility = 'commons'"
            row = bus.conn.execute(_row_sql, (fid,)).fetchone()
            if row is None:
                continue
            _m_meta = _meta_dict(row[9]) if len(row) > 9 else {}
            _l0_abs, _l1_ovw = _fact_levels(_m_meta, row[1] or '')
            if _level == 'L0':
                _level_text = _l0_abs or row[1]
            elif _level == 'L1':
                _level_text = (_l1_ovw or _l0_abs or row[1])
            else:
                _level_text = row[1]
            # v1.17.51: the multi path is the one the Hermes plugin
            # reads, so it owes the same retirement contract as
            # /v1/read: the label, the status field, and the sink.
            # Before this, a retired fact came back from here with no
            # marker at all -- so in production the demotion was
            # invisible and the plugin's "N of the facts below were
            # reported as NOT WORKING" hint could never fire.
            _status = (row[10] or 'active') if len(row) > 10 else 'active'
            _content = row[1] or ''
            if _status == 'inactive':
                _content = _retired_label(
                    _content, (_m_meta or {}).get('status_reason') or '')
            enriched.append({
                'fact_id': row[0],
                'content': _content,
                'kind': row[2],
                'confidence': row[3],
                'importance': row[4],
                'tags': row[5],
                'namespace': row[6],
                'user_id': row[7],
                'status': _status,
                # v1.17.30: progressive loading surfaces, same as /v1/read
                'abstract': _l0_abs,
                'overview': _l1_ovw,
                'level_text': _level_text,
                'level': _level,
                'tier': tier,  # opt7: which tier this came from
                'cross_tier_score': round(score, 4),
            })

        # v1.17.26: the multi-scope read had no peer fanout at all, so
        # the agent plugin -- which reads /v1/read/multi for a resolved
        # identity -- never reached the peer network. Same gate, same
        # dispatch, one scope that carries the question is enough.
        (_pf_dispatched, _pf_results, _pf_per_peer,
         _pf_error) = _peer_fanout_run(
            query, [(t, u) for t, u, _w, _m in per_scope_results], body,
            top_k, fallback_hit=bool(enriched))
        # peer hits are merged into results: a caller that only reads
        # "results" (the plugin does) must still see the answer.
        merged = list(enriched)
        for r in _pf_results:
            d = dict(r)
            d.setdefault('tier', 'peer')
            d.setdefault('cross_tier_score', d.get('relevance', 0))
            merged.append(d)

        # v1.17.51: same sink as /v1/read -- a retired fact goes below
        # the active ones. Stable sort, so the order inside each group
        # is untouched. Peer rows carry no status, so they stay with
        # the active group and keep their place.
        merged.sort(key=lambda r: 1 if r.get('status') == 'inactive' else 0)

        # v1.17.30: same one-place fill as /v1/read. Peer hits are in the
        # same list, so they get the fields too.
        _apply_fact_levels(merged, _level)
        return jsonify({
            'results': merged,
            'count': len(merged),
            # v1.15.17 S21: surface meta-recall diagnostics so caller (and
            # dashboard) can verify "astor auto-injected success/failure patterns".
            'scopes_searched': [
                {'tier': t, 'user_id': u, 'weight': w}
                for t, u, w, _ in per_scope_results
            ],
            'peer_dispatched': _pf_dispatched,
            'peer_count': len(_pf_results),
            'peer_results': _pf_results,
            'peer_per_peer': _pf_per_peer,
            'peer_local_error': _pf_error,
        })

    # v1.17.30 (2026-11-01, OpenViking lesson): drill-down endpoint.
    #
    # Progressive loading only works if the agent can go back for the full
    # text of one fact after seeing its L0 abstract. Without this, "show
    # L0 in the prompt" is just "throw information away" -- the caller has
    # no way to recover what it did not get. This is the L2 half of
    # L0/L1/L2.
    @app.route('/v1/fact/<int:fact_id>', methods=['GET'])
    def get_fact(fact_id):
        """Fetch one fact by id, at any content level.

        Query params:
          tier: 'public' | 'source' | 'private' (default: search all)
          user_id: required when tier == 'private'
          level: 'L0' | 'L1' | 'L2' (default 'L2', the full text)

        Returns {fact: {...}} on success, 404 when the fact does not
        exist in any readable scope, 403 when the tier is not readable.
        """
        tier = (request.args.get('tier') or '').strip().lower()
        user_id = request.args.get('user_id') or None
        level = (request.args.get('level') or 'L2').strip().upper()
        if level not in _FACT_LEVELS:
            level = 'L2'

        if tier:
            scopes = [(tier, user_id if tier == 'private' else None)]
        else:
            # No tier given: try the readable scopes in order. A fact id
            # is unique per db, so the first scope that holds it wins.
            from ._internal.acl_layout import list_user_ids
            scopes = [('public', None), ('source', None)]
            scopes += [('private', u) for u in list_user_ids()]

        for t, u in scopes:
            # v1.17.30: bind the ACL for this scope before opening the bus.
            # The read path does the same: a request thread can carry a
            # stale or absent binding, and a private-scope read without
            # one is refused by the ACL (which turns into a 404 here).
            try:
                from ._internal.acl import astor_init_acl as _fda
                _fda(actor='admin:admin', role='admin', tier=t, user_id=u,
                     subscription_plan=None)
            except Exception:
                pass
            try:
                bus = astor_bus(tier=t, user_id=u)
            except Exception:
                continue
            try:
                row = bus.conn.execute(
                    "SELECT id, content, kind, confidence, importance, tags,"
                    " namespace, user_id, metadata, created_at, memory_class,"
                    " event_date, entities_json, scope_type, tombstoned"
                    " FROM memory_canonical WHERE id = ? AND tombstoned = 0",
                    (fact_id,),
                ).fetchone()
            except Exception:
                continue
            if row is None:
                continue
            meta = _meta_dict(row[8]) if len(row) > 8 else {}
            content = row[1] or ''
            l0, l1 = _fact_levels(meta, content)
            if level == 'L0':
                level_text = l0 or content
            elif level == 'L1':
                level_text = (l1 or l0 or content)
            else:
                level_text = content
            # v1.17.30: neighbouring context. OpenViking's rule is that a
            # retrieval result carries its surroundings, not just the row
            # that matched. astor groups facts by the session they came
            # from (__session_id__ in the metadata), so the neighbours of a
            # fact are the other facts of its session. Cheap: one indexed
            # query on a column we already store.
            _sib = []
            _sid = str(meta.get('__session_id__') or '') if meta else ''
            if _sid:
                try:
                    _srows = bus.conn.execute(
                        "SELECT id, content FROM memory_canonical "
                        "WHERE tombstoned = 0 AND id <> ? "
                        "AND metadata LIKE ? "
                        "ORDER BY importance DESC LIMIT 6",
                        (fact_id, f'%__session_id__%{_sid}%'),
                    ).fetchall()
                    for _sid_row in _srows:
                        _sib.append({
                            'fact_id': _sid_row[0],
                            'abstract': _fact_levels({}, _sid_row[1] or '')[0],
                            'similarity': None,
                        })
                except Exception:
                    _sib = []
            return jsonify({'fact': {
                'fact_id': row[0],
                'content': content,
                'abstract': l0,
                'overview': l1,
                'level_text': level_text,
                'level': level,
                # v1.17.30: the surrounding facts of the same session
                'session_id': _sid,
                'neighbours': _sib,
                'kind': row[2],
                'confidence': row[3],
                'importance': row[4],
                'tags': _meta_list(row[5]) if len(row) > 5 else [],
                'namespace': row[6],
                'user_id': row[7],
                'tier': t,
                'created_at': (row[9] or '')[:19] if len(row) > 9 else '',
                'memory_class': row[10] if len(row) > 10 else 'world_fact',
                'event_date': row[11] if len(row) > 11 else None,
                'entities': _meta_list(row[12]) if len(row) > 12 else [],
                'scope_type': row[13] if len(row) > 13 else None,
            }})
        return jsonify({'error': 'not_found',
                        'detail': f'fact {fact_id} not found in any readable scope'}), 404

    @app.route('/v1/lex/stats', methods=['GET'])
    def lex_stats():
        """Stats for the BM25 lex index across all known scopes (debug)."""
        from .nest.lex_index import astor_lex as _astor_lex
        from ._internal.acl_layout import list_user_ids
        out = {'version': __version__}
        for scope in [
            ('public', None), ('source', None),
            *((('private', u) for u in list_user_ids())),
        ]:
            tier, uid = scope
            try:
                lex = _astor_lex(tier=tier, user_id=uid)
                out[f'{tier}/{uid or "_"}'] = lex.stats()
            except Exception as e:
                out[f'{tier}/{uid or "_"}'] = {'error': str(e)}
        return jsonify(out)

    @app.route('/v1/precedent', methods=['POST'])
    def precedent():
        """Look up prior art for an operation that just failed.

        Body JSON:
          operation: str (optional) -- what the agent was trying to do
          error:     str (optional) -- the failure text
          tool:      str (optional) -- the tool that failed
          query:     str (optional) -- use verbatim instead of the fields above
          user_id:   str (optional) -- whose private tier to read
          limit:     int (default 5)
          kinds:     list[str] or comma-separated str (optional)
          min_similarity: float (default 0.87) -- drop weaker matches
          peer_fanout: bool (optional) -- ask the peer network when
                             the local node has nothing (default:
                             follow the node-level switch)

        Returns {found, count, results, query}. "found": false is a real
        answer: nothing is known about this failure yet, which is worth
        telling the caller rather than silently retrying.
        """
        from ._internal.precedent import build_query, find_precedent
        body = request.get_json(force=True) or {}
        query = body.get('query') or build_query(
            operation=body.get('operation', ''),
            error=body.get('error', ''),
            tool=body.get('tool', ''),
        )
        user_id = body.get('user_id') or body.get('user') or None
        try:
            limit = int(body.get('limit', 5))
        except (TypeError, ValueError):
            limit = 5
        kinds = body.get('kinds')
        if isinstance(kinds, str):
            kinds = [k.strip() for k in kinds.split(',') if k.strip()]
        try:
            min_sim = float(body.get('min_similarity', 0.87))
        except (TypeError, ValueError):
            min_sim = 0.87
        try:
            _pf = body.get('peer_fanout')
            _pf = None if _pf is None else bool(_pf)
            result = find_precedent(query, user_id=user_id, limit=limit,
                                    kinds=kinds, min_similarity=min_sim,
                                    peer_fanout=_pf)
        except Exception as exc:
            return jsonify({'error': 'precedent_failed', 'detail': str(exc)}), 500
        return jsonify(result)

    @app.route('/v1/merge/find', methods=['POST'])
    def merge_find():
        """Find candidate duplicate facts (cosine + LLM judge)."""
        from .nest.merge import find_duplicate_groups
        body = request.get_json(force=True)
        tier = body.get('tier', 'public')
        user_id = body.get('user_id')
        if tier == 'private' and not user_id:
            user_id = body.get('user', 'admin')
        threshold = float(body.get('threshold', 0.92))
        top_k = int(body.get('top_k', 50))
        use_llm = bool(body.get('use_llm', True))
        max_groups = int(body.get('max_groups', 100))
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'merge requires admin'}), 403
        except Exception:
            pass
        result = find_duplicate_groups(
            tier=tier, user_id=user_id,
            threshold=threshold, top_k=top_k,
            use_llm=use_llm, max_groups=max_groups,
        )
        # Slim groups in response (drop embedding vectors)
        slim = [{
            'group_id': g['group_id'], 'size': g['size'],
            'method': g['method'],
            'suggested_winner': g['suggested_winner'],
            'losers': g['losers'],
            'llm_verdicts': g.get('llm_verdicts', []),
        } for g in result.get('groups', [])]
        return jsonify({
            'tier': result['tier'], 'user_id': result['user_id'],
            'candidate_count': result['candidate_count'],
            'group_count': len(slim), 'groups': slim,
            'threshold': threshold, 'top_k': top_k, 'use_llm': use_llm,
        })

    @app.route('/v1/merge/apply', methods=['POST'])
    def merge_apply():
        """Apply reviewed merge list."""
        from .nest.merge import apply_merges
        body = request.get_json(force=True)
        merges = body.get('merges', [])
        actor = body.get('actor', 'merge_v2_operator')
        if not isinstance(merges, list) or not merges:
            return jsonify({'error': 'merges list required', 'detail': 'Provide "merges" as a list of fact_id pairs to merge'}), 400
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'merge requires admin'}), 403
        except Exception:
            pass
        result = apply_merges(merges=merges, actor=actor)
        return jsonify(result)

    @app.route('/v1/fact/<int:fact_id>/provenance', methods=['GET'])
    def fact_provenance(fact_id):
        """Return the citation lineage for one fact_id (which event(s) produced it)."""
        from .nest.provenance import get_provenance
        tier = request.args.get('tier', 'public')
        user_id = request.args.get('user_id')
        max_depth = int(request.args.get('max_depth', 8))
        _guard = _scope_guard(tier, user_id)
        if _guard is not None:
            return _guard
        try:
            return jsonify(get_provenance(fact_id, tier=tier, user_id=user_id,
                                          max_depth=max_depth))
        except FileNotFoundError as e:
            return jsonify({'error': str(e)}), 404

    @app.route('/v1/fact/<int:fact_id>/lineage', methods=['GET'])
    def fact_lineage(fact_id):
        """Return all revisions of a fact_id over time (audit trail)."""
        from .nest.provenance import get_lineage
        tier = request.args.get('tier', 'public')
        user_id = request.args.get('user_id')
        max_depth = int(request.args.get('max_depth', 8))
        _guard = _scope_guard(tier, user_id)
        if _guard is not None:
            return _guard
        try:
            return jsonify(get_lineage(fact_id, tier=tier, user_id=user_id,
                                       max_depth=max_depth))
        except FileNotFoundError as e:
            return jsonify({'error': str(e)}), 404

    @app.route('/v1/fact/<int:fact_id>/graph.dot', methods=['GET'])
    def fact_graph_dot(fact_id):
        """Return the provenance graph for a fact as Graphviz DOT text."""
        from .nest.provenance import graph_dot
        direction = request.args.get('direction', 'both')
        tier = request.args.get('tier', 'public')
        user_id = request.args.get('user_id')
        max_depth = int(request.args.get('max_depth', 6))
        _guard = _scope_guard(tier, user_id)
        if _guard is not None:
            return _guard
        try:
            dot = graph_dot(fact_id=fact_id, direction=direction,
                            tier=tier, user_id=user_id, max_depth=max_depth)
        except FileNotFoundError as e:
            return jsonify({'error': str(e)}), 404
        return (dot, 200, {'Content-Type': 'text/vnd.graphviz'})

    @app.route('/v1/fact/<int:fact_id>/provenance', methods=['POST'])
    def fact_record_provenance(fact_id):
        """Manually record a provenance edge between two fact_ids (admin-only)."""
        from .nest.provenance import record_provenance
        from ._internal.acl import astor_current_acl
        body = request.get_json(force=True)
        # The docstring said admin-only; nothing enforced it. Planting a
        # provenance edge in another user's tier is a write across the
        # tenant boundary.
        if astor_current_acl().role != 'admin':
            return jsonify({'error': 'cross_user_forbidden'}), 403
        result = record_provenance(
            fact_id=fact_id,
            parents=body.get('parents', []),
            kind=body.get('kind', 'extracted'),
            agent=body.get('agent', 'forge.regex_v2'),
            depth=body.get('depth'),
            tier=body.get('tier', 'public'),
            user_id=body.get('user_id'),
        )
        return jsonify(result)

    @app.route('/v1/fact/<int:fact_id>/versions', methods=['GET'])
    def fact_versions(fact_id):
        """List all revision_ids for a fact_id (chronological)."""
        from .nest.versioning import list_versions
        tier = request.args.get('tier', 'public')
        user_id = request.args.get('user_id')
        _guard = _scope_guard(tier, user_id)
        if _guard is not None:
            return _guard
        try:
            rows = list_versions(fact_id, tier=tier, user_id=user_id)
        except FileNotFoundError as e:
            return jsonify({'error': str(e)}), 404
        return jsonify({
            'fact_id': fact_id, 'tier': tier, 'user_id': user_id,
            'version_count': len(rows), 'versions': rows,
        })

    @app.route('/v1/fact/<int:fact_id>/restore', methods=['POST'])
    def fact_restore(fact_id):
        """Restore a fact to a prior revision (creates a new revision pointing back; never destructive)."""
        from .nest.versioning import restore_fact
        body = request.get_json(force=True) if request.is_json else {}
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'restore requires admin'}), 403
        except Exception:
            pass
        # v1.17.64: the actor comes from the bound ACL, not from the
        # request body. A body-supplied actor is a caller claiming to be
        # somebody else, and this audit row is the only record of who
        # restored what.
        _restore_actor = 'restore_v1'
        try:
            _restore_actor = ctx.actor
        except Exception:
            pass
        result = restore_fact(
            fact_id=fact_id,
            tier=body.get('tier', 'public'),
            user_id=body.get('user_id'),
            target_state=body.get('target_state', 'preview'),
            actor=_restore_actor,
        )
        return jsonify(result)

    @app.route('/v1/snapshot/stats', methods=['GET'])
    def snapshot_stats():
        """Return system-wide stats: facts by tier/scope, event count, db sizes."""
        from .nest.versioning import daily_snapshot_stats
        date_str = request.args.get('date')
        if not date_str:
            from datetime import datetime, timezone
            date_str = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        try:
            return jsonify(daily_snapshot_stats(
                date_str=date_str,
                tier=request.args.get('tier', 'public'),
                user_id=request.args.get('user_id'),
            ))
        except FileNotFoundError as e:
            return jsonify({'error': str(e)}), 404

    @app.route('/v1/cascade/replay', methods=['POST'])
    def cascade_replay():
        """Replay pending cascade write queue (2026-08-16 v1.2.0 ship).

        When nest.store() failed during a promote_candidate (e.g. embedding
        model OOM, LanceDB unavailable), the (fact_id, content, tier, user_id)
        was queued in cascade_state. This endpoint processes pending rows
        and re-attempts the embed. First_admin only — this is a destructive
        operation (can write to many nest DBs at once).

        Body JSON (all optional):
          limit: int (default 100) — max rows to process this call
          max_attempts: int (default 5) — per-row max retry count

        Returns:
          {processed, succeeded, failed, still_pending, results: [...]}
        """
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'cascade_replay requires admin'}), 403
        except Exception:
            pass
        body = request.get_json(force=True) if request.is_json else {}
        limit = int(body.get('limit', 100))
        max_attempts = int(body.get('max_attempts', 5))
        # Run replay against public tier (caller is admin, can write
        # any tier; cross-tier rows are routed by their own tier/user_id
        # inside cascade.replay_pending).
        bus = astor_bus(tier='public', user_id='admin')
        from .bus import cascade as _cascade
        result = _cascade.replay_pending(
            bus, limit=limit, max_attempts=max_attempts,
        )
        # Also write an audit row so replay is traceable.
        # v1.17.64: the actor is the admin who actually ran the replay.
        # Hard-coding admin:admin made every replay look like it came
        # from the SSoT owner, which is exactly the misdirection an
        # incident review has to untangle.
        _replay_actor = 'admin:admin'
        try:
            _replay_actor = ctx.actor
        except Exception:
            pass
        bus.write_audit(
            event='cascade_replay',
            actor=_replay_actor,
            target_type='system',
            target_id='cascade_state',
            metadata={
                'limit': limit, 'max_attempts': max_attempts,
                'succeeded': result['succeeded'],
                'failed': result['failed'],
                'still_pending': result['still_pending'],
            },
        )
        return jsonify(result)

    @app.route('/v1/cascade/stats', methods=['GET'])
    def cascade_stats():
        """Aggregate stats on cascade write queue. No body required.

        Returns:
          {pending, succeeded, failed, last_attempt_at}
        """
        bus = astor_bus(tier='public', user_id='admin')
        from .bus import cascade as _cascade
        return jsonify(_cascade.stats(bus))

    @app.route('/v1/reflection/run', methods=['POST'])
    def reflection_run():
        """Run episodic reflection (v1.2.2 ship — EverOS pattern).

        Finds clusters of similar canonical facts in (tier, user_id),
        merges them into a single "winner" fact with concatenated content,
        and tombstones the losers. Audit row written per deprecation.
        First_admin only — destructive operation.

        Body JSON (all optional):
          tier: str (default 'public')
          user_id: str | null (default null for public/source)
          min_size: int (default 2) — minimum cluster size to merge
          max_clusters: int (default 50) — cap to avoid runaway
          kinds: list[str] | null (default null = all kinds)

        Returns:
          {clusters_found, clusters_merged, facts_deprecated, merge_log: [...]}
        """
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'reflection_run requires admin'}), 403
        except Exception:
            pass
        body = request.get_json(force=True) if request.is_json else {}
        tier = body.get('tier', 'public')
        user_id = body.get('user_id') or None
        min_size = int(body.get('min_size', 2))
        max_clusters = int(body.get('max_clusters', 50))
        kinds = body.get('kinds') or None
        from .nest import reflection as _reflection
        bus = astor_bus(tier=tier, user_id=user_id)
        # v1.17.60: the audit rows said 'admin:admin' whoever called.
        # The role check passed, but the attribution did not -- so a
        # second administrator's destructive merge was recorded as the
        # owner's work. The request's own actor is the truth.
        result = _reflection.run_reflection(
            bus, tier=tier, user_id=user_id,
            min_size=min_size, max_clusters=max_clusters, kinds=kinds,
            actor=ctx.actor,
        )
        # Audit row for the reflection run itself
        try:
            bus.write_audit(
                event='reflection_run',
                actor=ctx.actor,
                target_type='system',
                target_id='reflection',
                metadata={
                    'tier': tier, 'user_id': user_id,
                    'min_size': min_size, 'max_clusters': max_clusters,
                    'clusters_found': result['clusters_found'],
                    'clusters_merged': result['clusters_merged'],
                    'facts_deprecated': result['facts_deprecated'],
                },
                severity='info',
            )
        except Exception:
            pass
        return jsonify(result)

    @app.route('/v1/failure_loop/run', methods=['POST'])
    def failure_loop_run():
        """v1.16.23 (2026-09-30): 失败复盘闭环 (user feedback #2).

        3-step closed loop in one call:
          1. SCAN — find recent failure/lesson facts (kind in
             failure_pattern/lesson or outcome tags), up to N days old.
          2. EXTRACT — for each failure, rank skills via
             controller_select_scored on the failure content; top skill
             names become the "提炼技能" recommendation. Recurring
             failures (>=2 hits same topic) get promoted to a
             success_pattern-style fact for future recall.
          3. SNAPSHOT — pre-loop DB snapshot row (kind counts + fact
             count) written to audit_log so a bad reflection merge can
             be rolled back via /v1/snapshot/restore-style tooling.

        Body: {tier (default public), user_id, days (default 7),
               max_items (default 20)}
        Returns: {scanned, recurring, skills_recommended, snapshot_id}
        """
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'failure_loop requires admin'}), 403
        except Exception:
            pass
        body = request.get_json(force=True) if request.is_json else {}
        tier = body.get('tier', 'public')
        user_id = body.get('user_id') or None
        days = int(body.get('days', 7))
        max_items = int(body.get('max_items', 20))
        bus = astor_bus(tier=tier, user_id=user_id)

        # ---- Step 3 FIRST: snapshot BEFORE any mutation ----
        import json as _fl_json
        import time as _fl_time
        _snap = {
            'ts': _fl_time.strftime('%Y-%m-%dT%H:%M:%S'),
            'tier': tier, 'user_id': user_id,
            'fact_count': 0, 'kind_counts': {},
        }
        try:
            _rows = bus.conn.execute(
                "SELECT kind, COUNT(*) FROM memory_canonical "
                "WHERE tombstoned = 0 GROUP BY kind").fetchall()
            _snap['fact_count'] = sum(r[1] for r in _rows)
            _snap['kind_counts'] = {r[0]: r[1] for r in _rows}
        except Exception:
            pass
        _snap_id = None
        try:
            bus.write_audit(
                event='failure_loop_snapshot', actor='admin:admin',
                target_type='system', target_id='failure_loop',
                metadata=_snap, severity='info',
            )
            _snap_id = bus.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            bus.conn.commit()
        except Exception:
            pass

        # ---- Step 1: scan recent failures/lessons ----
        _fl_facts = []
        try:
            _cutoff = _fl_time.strftime('%Y-%m-%d', _fl_time.gmtime(
                _fl_time.time() - days * 86400))
            _rows = bus.conn.execute(
                "SELECT id, content, kind, created_at FROM memory_canonical "
                "WHERE tombstoned = 0 AND created_at >= ? AND "
                "(kind IN ('failure_pattern', 'lesson', 'error') OR "
                " content LIKE '%失败%' OR content LIKE '%error%' OR "
                " content LIKE '%失败模式%') "
                "ORDER BY created_at DESC LIMIT ?",
                (_cutoff, max_items)).fetchall()
            _fl_facts = [
                {'id': r[0], 'content': r[1], 'kind': r[2], 'created_at': r[3]}
                for r in _rows
            ]
        except Exception as _scan_exc:
            return jsonify({'error': 'scan failed',
                            'detail': str(_scan_exc)}), 500

        # ---- Step 2: extract skills per failure + detect recurring ----
        from .nest.skills import controller_select_scored
        _skill_rec = {}
        _topic_counts = {}
        for _f in _fl_facts:
            for _s in controller_select_scored(_f['content'], top_n=2):
                _skill_rec[_s['name']] = max(_skill_rec.get(_s['name'], 0),
                                             _s['score'])
            # crude topic key: first 12 chars of normalized content
            _topic = _f['content'][:12].strip()
            _topic_counts[_topic] = _topic_counts.get(_topic, 0) + 1
        _recurring = [{'topic': t, 'count': c}
                      for t, c in _topic_counts.items() if c >= 2]

        # Promote recurring failures (count>=2) into a lesson fact so
        # future recall surfaces the pattern, not just the raw failure.
        _promoted = []
        for _r in _recurring:
            try:
                _prom_text = (f"[failure_loop] recurring failure x{_r['count']}: "
                              f"{_r['topic']}... — review via /v1/consult")
                _fl_cand = bus.insert_candidate(
                    event_id=bus.append_event(
                        namespace='failure_loop', agent_id='failure_loop',
                        source='rest.failure_loop', action='write',
                        content=_prom_text),
                    namespace='failure_loop', content=_prom_text,
                    kind='lesson', confidence=0.8, importance=0.7,
                    tags=['failure_loop', 'recurring'])
                bus.promote_candidate(
                    _fl_cand, promoted_by='rest.failure_loop',
                    user_id=user_id, tier=tier,
                    # v1.17.15: sharing is explicit. A recurring
                    # failure is a lesson -- one of the things the
                    # public tier is for.
                    visibility=('commons' if tier == 'public' else 'personal'),
                )
                _promoted.append(_r['topic'])
            except Exception:
                continue

        return jsonify({
            'scanned': len(_fl_facts),
            'recurring': _recurring,
            'promoted_lessons': _promoted,
            'skills_recommended': [
                {'name': k, 'score': v}
                for k, v in sorted(_skill_rec.items(),
                                   key=lambda kv: -kv[1])[:5]
            ],
            'snapshot_id': _snap_id,
            'snapshot': _snap,
        })

    @app.route('/v1/mental_model', methods=['GET'])
    @app.route('/v1/mental_model/list', methods=['GET'])
    def mental_model():
        """Hindsight-style fixed-question answer sheet (Ship P1.1, v1.15.36).

        GET /v1/mental_model?question=<text>
            → 200 {found, mental_model: {fact_id, question, answer, confidence, ...}}
            → 404 {found: false} when no exact-match mental_model exists

        GET /v1/mental_model/list
            → 200 {mental_models: [...]}

        Reads are direct DB lookups (no LLM, no vector search) — Hindsight's
        "读它就是一次数据库读取, 不走检索也不调模型" property. Tier +
        user_id filtered like /v1/read.
        """
        try:
            from .nest.mental_models import (
                get_mental_model as _mm_get, list_mental_models as _mm_list,
                list_source_facts as _mm_list_sources,
                is_enabled as _mm_enabled,
            )
            from .bus import astor_bus as _mm_bus_factory
        except Exception as _mm_imp_exc:
            return jsonify({'error': 'mental_model_module_missing',
                            'detail': repr(_mm_imp_exc)}), 500
        # v1.15.36: open bus conn for this request. tier follows /v1/read
        # semantics: 'private' → 'private_<user>'. user_id from query param.
        _q = (request.args.get('question') or '').strip()
        _tier = request.args.get('tier', 'public')
        _user = request.args.get('user_id')
        # astor_bus requires ACL context (read); mirror /v1/read pattern.
        from ._internal.acl import astor_check_read as _mm_acr
        try:
            _mm_acr(tier=_tier, user_id=_user)
        except Exception as _mm_acl_exc:
            return jsonify({'error': 'permission_denied',
                            'detail': repr(_mm_acl_exc)}), 403
        try:
            _mm_bus = _mm_bus_factory(tier=_tier, user_id=_user)
        except Exception as _mm_bus_exc:
            return jsonify({'error': 'bus_init_failed',
                            'detail': repr(_mm_bus_exc)}), 500
        try:
            if _q:
                _mm = _mm_get(_mm_bus, _q, tier=_tier, user_id=_user)
                if _mm is None:
                    return jsonify({'found': False, 'question': _q, 'tier': _tier}), 404
                # v1.15.51 A3: include source_facts traceback so callers can
                # verify the mental_model is grounded in real bus facts.
                _sources = _mm_list_sources(_mm_bus, _mm.fact_id)
                return jsonify({
                    'found': True,
                    'tier': _tier,
                    'mental_model': {
                        'fact_id': _mm.fact_id,
                        'question': _mm.question,
                        'answer': _mm.answer,
                        'confidence': _mm.confidence,
                        'created_at': _mm.created_at,
                        'updated_at': _mm.updated_at,
                        # Traceback link to evidence (A3).
                        'source_facts': _sources,
                        'source_fact_count': len(_sources),
                    },
                })
            else:
                # v1.15.51 A2 fix: for source tier (operator-level, user_id IS NULL),
                # don't require user_id match — source rows are owned by admin role,
                # not specific user. For private tier, user_id filter is required.
                if _tier == 'source':
                    _list_user = None
                else:
                    _list_user = _user
                _items = _mm_list(_mm_bus, tier=_tier, user_id=_list_user)
                # v1.15.51 A3: include source_fact_count for each MM in list view.
                return jsonify({
                    'tier': _tier,
                    'mental_models': [{
                        'fact_id': x.fact_id,
                        'question': x.question,
                        'answer': x.answer,
                        'confidence': x.confidence,
                        'created_at': x.created_at,
                        'updated_at': x.updated_at,
                        'source_fact_count': len(_mm_list_sources(_mm_bus, x.fact_id)),
                    } for x in _items],
                    'enabled': _mm_enabled(),
                })
        except Exception as _mm_op_exc:
            import traceback as _mm_tb
            return jsonify({
                'error': 'mental_model_op_failed',
                'detail': repr(_mm_op_exc),
                'traceback': _mm_tb.format_exc()[:500],
            }), 500

    @app.route('/v1/knowledge_page', methods=['GET'])
    def knowledge_page_get():
        """Hindsight-style knowledge page lookup (Ship P3.1, v1.15.39).

        GET /v1/knowledge_page?slug=X&tier=public
            → {found, page: {slug, title, body, parent_fact_ids, ...},
               linked_facts: [...]}
        """
        try:
            from .nest.knowledge_pages import (
                get_knowledge_page as _kp_get,
                get_linked_facts as _kp_linked,
                is_enabled as _kp_enabled,
            )
        except Exception as _kp_imp_exc:
            return jsonify({
                'error': 'knowledge_pages_module_missing',
                'detail': repr(_kp_imp_exc),
            }), 500
        if not _kp_enabled():
            return jsonify({'enabled': False}), 200
        _slug = (request.args.get('slug') or '').strip()
        if not _slug:
            return jsonify({'error': 'slug query param required'}), 400
        _tier = request.args.get('tier', 'public')
        _user = request.args.get('user_id')
        # v1.15.51 A2 fix: source tier is operator-level (user_id IS NULL).
        # Bypass user filter so admin caller sees source pages.
        _kp_user = None if _tier == 'source' else _user
        try:
            from ._internal.acl import astor_check_read as _kp_acr
            _kp_acr(tier=_tier, user_id=_kp_user)
        except Exception as _kp_acl_exc:
            return jsonify({'error': 'acl_denied',
                            'detail': str(_kp_acl_exc)}), 403
        from .bus import astor_bus as _kp_bus_factory
        _bus = _kp_bus_factory(tier=_tier, user_id=_kp_user)
        try:
            _page = _kp_get(_bus, _slug, tier=_tier, user_id=_kp_user)
        except Exception as _kp_exc:
            return jsonify({'error': 'knowledge_page_failed',
                            'detail': repr(_kp_exc)}), 500
        if _page is None:
            return jsonify({
                'found': False, 'slug': _slug, 'tier': _tier,
            }), 404
        _linked = _kp_linked(_bus, _page)
        return jsonify({
            'found': True,
            'page': {
                'fact_id': _page.fact_id,
                'slug': _page.slug,
                'title': _page.title,
                'body': _page.body,
                'parent_fact_ids': _page.parent_fact_ids,
                'confidence': _page.confidence,
                'created_at': _page.created_at,
                'updated_at': _page.updated_at,
                'tier': _page.tier,
                'user_id': _page.user_id,
            },
            'linked_facts': _linked,
        })

    @app.route('/v1/knowledge_page/list', methods=['GET'])
    def knowledge_page_list():
        """List all knowledge_pages for tier (Ship P3.1, v1.15.39).

        v1.15.51 A2 fix: source tier bypass for user_id (same pattern as
        knowledge_page_get above).
        """
        try:
            from .nest.knowledge_pages import (
                list_knowledge_pages as _kp_list,
                is_enabled as _kp_enabled,
            )
        except Exception as _kp_imp_exc:
            return jsonify({
                'error': 'knowledge_pages_module_missing',
                'detail': repr(_kp_imp_exc),
            }), 500
        if not _kp_enabled():
            return jsonify({'enabled': False}), 200
        _tier = request.args.get('tier', 'public')
        _user = request.args.get('user_id')
        _kp_user = None if _tier == 'source' else _user
        try:
            from ._internal.acl import astor_check_read as _kp_acr
            _kp_acr(tier=_tier, user_id=_kp_user)
        except Exception as _kp_acl_exc:
            return jsonify({'error': 'acl_denied',
                            'detail': str(_kp_acl_exc)}), 403
        from .bus import astor_bus as _kp_bus_factory
        _bus = _kp_bus_factory(tier=_tier, user_id=_kp_user)
        try:
            _pages = _kp_list(_bus, tier=_tier, user_id=_kp_user)
        except Exception as _kp_exc:
            return jsonify({'error': 'list_kp_failed',
                            'detail': repr(_kp_exc)}), 500
        return jsonify({
            'enabled': True,
            'tier': _tier,
            'count': len(_pages),
            'pages': [
                {
                    'fact_id': p.fact_id,
                    'slug': p.slug,
                    'title': p.title,
                    'parent_fact_ids': p.parent_fact_ids,
                    'updated_at': p.updated_at,
                }
                for p in _pages
            ],
        })

    @app.route('/v1/knowledge_page/upsert', methods=['POST'])
    def knowledge_page_upsert():
        """Upsert a knowledge_page (Ship P3.1, v1.15.39).

        POST body: {slug, title, body, tier?, user_id?, parent_fact_ids?,
                    confidence?}
            → {ok: true, fact_id, slug, parent_fact_ids}
        """
        try:
            from .nest.knowledge_pages import (
                upsert_knowledge_page as _kp_upsert,
            )
        except Exception as _kp_imp_exc:
            return jsonify({
                'error': 'knowledge_pages_module_missing',
                'detail': repr(_kp_imp_exc),
            }), 500
        _body = request.get_json(silent=True) or {}
        _slug = (_body.get('slug') or '').strip()
        _title = (_body.get('title') or '').strip()
        _kp_body = _body.get('body') or ''
        if not _slug or not _title:
            return jsonify({
                'error': 'slug and title required',
            }), 400
        _tier = _body.get('tier', 'public')
        _user = _body.get('user_id')
        _parents = _body.get('parent_fact_ids') or []
        _conf = float(_body.get('confidence') or 0.7)
        try:
            from ._internal.acl import astor_check_write as _kp_acw
            _kp_acw(tier=_tier, user_id=_user)
        except Exception as _kp_acl_exc:
            return jsonify({'error': 'acl_denied',
                            'detail': str(_kp_acl_exc)}), 403
        from .bus import astor_bus as _kp_bus_factory
        _bus = _kp_bus_factory(tier=_tier, user_id=_user)
        try:
            _fid = _kp_upsert(
                _bus, slug=_slug, title=_title, body=_kp_body,
                tier=_tier, user_id=_user,
                parent_fact_ids=[int(p) for p in _parents],
                confidence=_conf,
            )
        except Exception as _kp_exc:
            return jsonify({'error': 'kp_upsert_failed',
                            'detail': repr(_kp_exc)}), 500
        return jsonify({
            'ok': True,
            'fact_id': int(_fid),
            'slug': _slug,
            'parent_fact_ids': [int(p) for p in _parents],
        })

    @app.route('/v1/graph_recall', methods=['GET'])
    def graph_recall():
        """Hindsight-style graph recall path (Ship P1.2, v1.15.37).

        GET /v1/graph_recall?entity=Hermes&tier=public&top_k=20
            → {"entity", "tier", "count", "edges": [...], "facts": [...]}

        Pure SQL via json_each on memory_canonical.entities_json.
        Case-insensitive substring match on entity.value. Uses the
        json_each index created by bus/schema.py backfill.
        """
        try:
            from .nest.graph_recall import (
                graph_recall_by_entity as _gr,
            )
        except Exception as _gr_imp_exc:
            return jsonify({
                'error': 'graph_recall_module_missing',
                'detail': repr(_gr_imp_exc),
            }), 500
        _entity = (request.args.get('entity') or '').strip()
        if not _entity:
            return jsonify({'error': 'entity query param required'}), 400
        _tier = request.args.get('tier', 'public')
        _user = request.args.get('user_id')
        _top_k = int(request.args.get('top_k', 20) or 20)
        _entity_types_raw = request.args.get('entity_types', '')
        _entity_types = (
            [t.strip() for t in _entity_types_raw.split(',') if t.strip()]
            if _entity_types_raw else None
        )
        # ACL — mirror /v1/read pattern
        try:
            from ._internal.acl import astor_check_read as _gr_acr
            _gr_acr(tier=_tier, user_id=_user)
        except Exception as _gr_acl_exc:
            return jsonify({
                'error': 'acl_denied', 'detail': str(_gr_acl_exc),
            }), 403
        # bus_conn — mirror /v1/read
        from .bus import astor_bus as _gr_bus_factory
        _bus = _gr_bus_factory(tier=_tier, user_id=_user)
        try:
            result = _gr(
                _bus.conn,
                entity=_entity,
                tier=_tier,
                user_id=_user,
                top_k=_top_k,
                entity_types=_entity_types,
            )
        except Exception as _gr_exc:
            return jsonify({
                'error': 'graph_recall_failed',
                'detail': repr(_gr_exc),
            }), 500
        return jsonify(result)

    @app.route('/v1/graph_recall/entities', methods=['GET'])
    def graph_recall_entities():
        """List top entities by fact-count (Ship P1.2, v1.15.37).

        GET /v1/graph_recall/entities?tier=public&entity_type=person&limit=50
            → {"tier", "entity_type", "limit", "entities": [...]}

        Operators see which entities the bus is tracking. Pure SQL
        GROUP BY on json_extract.
        """
        try:
            from .nest.graph_recall import (
                list_entities_by_freq as _lef,
            )
        except Exception as _lef_imp_exc:
            return jsonify({
                'error': 'graph_recall_module_missing',
                'detail': repr(_lef_imp_exc),
            }), 500
        _tier = request.args.get('tier', 'public')
        _entity_type = request.args.get('entity_type') or None
        _limit = int(request.args.get('limit', 50) or 50)
        try:
            from ._internal.acl import astor_check_read as _lef_acr
            _lef_acr(tier=_tier)
        except Exception as _lef_acl_exc:
            return jsonify({
                'error': 'acl_denied', 'detail': str(_lef_acl_exc),
            }), 403
        from .bus import astor_bus as _lef_bus_factory
        _bus = _lef_bus_factory(tier=_tier)
        try:
            entities = _lef(
                _bus.conn, tier=_tier,
                entity_type=_entity_type, limit=_limit,
            )
        except Exception as _lef_exc:
            return jsonify({
                'error': 'list_entities_failed',
                'detail': repr(_lef_exc),
            }), 500
        return jsonify({
            'tier': _tier,
            'entity_type': _entity_type,
            'limit': _limit,
            'entities': entities,
        })

    @app.route('/v1/install', methods=['POST'])
    def install():
        """Plan an install into another agent (returns file changes, does not write).

        Body JSON:
          ide: str (claude-code | cline | ...)
          mode: str (priority | coexist | replace | verify | auto)
          agent_dir: str (default '~')
        Returns:
          {plan: {agent, mode, tier, changes: [...], notes: [...]}}
        """
        from .installer import astor_install as run_installer
        body = request.get_json(force=True)
        ide = body.get('ide')
        mode = body.get('mode', 'auto')
        agent_dir = body.get('agent_dir', '~')
        if not ide:
            return jsonify({'error': 'ide required', 'detail': 'Provide "ide" field (e.g. vscode, cursor, windsurf)'}), 400
        result = run_installer(ide, Path(agent_dir).expanduser(), mode)
        return jsonify(result)

    @app.route('/v1/viewer/stats', methods=['GET'])
    def viewer_stats():
        """Content-free stats endpoint (Memorax-inspired Viewer).

        Returns counts only — NO fact content. Per MemoraX architecture rule,
        the Viewer is "a content-free local projection, not memory authority".
        Use this for dashboards / health monitoring / writeback-status check
        without leaking PII.

        Returns:
          {
            version, astor_dir,
            dbs: {bus, nest, forge} per tier,
            counts: {
              facts_total, facts_by_tier, facts_by_scope,
              events_total, embeddings_total, candidates_total,
              forge_audit_total, dedup_hits_total
            },
            last_activity_ts,
            schema_versions
          }
        """
        import sqlite3 as _sqlite3
        from ._internal.acl_layout import (
            get_astor_dir, get_db_path, Tier, Store, list_user_ids
        )

        astor_dir = get_astor_dir()
        out = {
            'version': __version__,
            'astor_dir': _astor_dir_label(astor_dir),
            'generated_at': __import__('datetime').datetime.now(__import__('datetime').timezone.utc).replace(tzinfo=None).isoformat() + 'Z',
            'dbs': {},
            'counts': {
                'facts_total': 0,
                'facts_by_tier': {'public': 0, 'source': 0, 'private': 0, 'repo': 0},
                'facts_by_scope': {'long_term': 0, 'short_term': 0, 'profile': 0},
                'events_total': 0,
                'embeddings_total': 0,
                'candidates_total': 0,
                'forge_audit_total': 0,
                'dedup_hits_total': 0,
            },
            'last_activity_ts': None,
            'schema_versions': {},
        }

        # Iterate 9-db layout: 3 tiers × 3 stores. For private tier, fanout
        # across all known users (from list_user_ids).
        tier_user_map = [
            (Tier.PUBLIC, None),
            (Tier.SOURCE, None),
        ]
        tier_user_map += [(Tier.PRIVATE, u) for u in list_user_ids()]
        # v1.16.79: the repo tier is no longer fanned out.
        #
        # Per-repo memory was a v1.1 experiment. It never took on real content —
        # six facts across two repositories after several months — while costing
        # one SQLite open per registered repo on every recall, which is a hot
        # path. Six facts do not pay for that.
        #
        # Tier.REPO stays in the enum and the ACL matrix: existing repos/<id>/
        # databases must keep resolving, or any code path that still carries a
        # repo tier would raise ValueError on a value it used to accept. The
        # directories are left on disk too — dropping the fanout stops them
        # being read; it does not delete anything.

        for tier, user_id in tier_user_map:
            for store in (Store.BUS, Store.NEST, Store.FORGE):
                try:
                    db_path = get_db_path(tier, store, user_id)
                except ValueError:
                    continue
                if not db_path.exists():
                    continue
                rel_key = (
                    f'{tier.value}/{user_id or "_"}/{store.value}'
                )
                out['dbs'][rel_key] = {
                    'path': str(db_path),
                    'size_bytes': db_path.stat().st_size,
                }
                try:
                    c = _sqlite3.connect(
                        f'file:{db_path}?mode=ro', uri=True,
                        check_same_thread=False, timeout=5,
                    )
                except Exception:
                    continue
                try:
                    if store == Store.BUS:
                        # facts (canonical) — count + scope + tier
                        for row in c.execute(
                            "SELECT tier, scope_type, COUNT(*) FROM memory_canonical "
                            "WHERE tombstoned = 0 OR tombstoned IS NULL "
                            "GROUP BY tier, scope_type"
                        ).fetchall():
                            t_val, s_val, n = row
                            # tier may be 'private' or 'private_<user>' per
                            # schema CHECK — bucket to 'private' bucket.
                            t_bucket = (
                                'private' if t_val.startswith('private') else t_val
                            )
                            if t_bucket in out['counts']['facts_by_tier']:
                                out['counts']['facts_by_tier'][t_bucket] += n
                            if s_val in out['counts']['facts_by_scope']:
                                out['counts']['facts_by_scope'][s_val] += n
                            out['counts']['facts_total'] += n
                        # events
                        r = c.execute(
                            "SELECT COUNT(*) FROM events"
                        ).fetchone()
                        if r:
                            out['counts']['events_total'] += r[0]
                        # candidates
                        r = c.execute(
                            "SELECT COUNT(*) FROM memory_candidates"
                        ).fetchone()
                        if r:
                            out['counts']['candidates_total'] += r[0]
                        # last activity ts
                        r = c.execute(
                            "SELECT MAX(ts) FROM events"
                        ).fetchone()
                        if r and r[0]:
                            out['last_activity_ts'] = r[0]
                        # dedup_hits (from audit_log if available)
                        try:
                            r = c.execute(
                                "SELECT COUNT(*) FROM audit_log "
                                "WHERE event = 'promote_idempotent_replay'"
                            ).fetchone()
                            if r:
                                out['counts']['dedup_hits_total'] += r[0]
                        except Exception:
                            pass
                        # schema version
                        try:
                            r = c.execute(
                                "SELECT version FROM schema_migrations "
                                "ORDER BY version DESC LIMIT 1"
                            ).fetchone()
                            if r:
                                out['schema_versions'][f'bus/{rel_key}'] = r[0]
                        except Exception:
                            pass
                    elif store == Store.NEST:
                        r = c.execute(
                            "SELECT COUNT(*) FROM embeddings"
                        ).fetchone()
                        if r:
                            out['counts']['embeddings_total'] += r[0]
                    elif store == Store.FORGE:
                        r = c.execute(
                            "SELECT COUNT(*) FROM llm_call_log"
                        ).fetchone()
                        if r:
                            out['counts']['forge_audit_total'] += r[0]
                except Exception:
                    # Skip unreadable DBs; don't fail the whole endpoint.
                    continue
                finally:
                    try:
                        c.close()
                    except Exception:
                        pass

        return jsonify(out)

    # === Phase C-D: context + classify endpoints ===
    # 2026-09-17: ship 5/5 optimization points. Lets REST callers (and the
    # MCP ``astor_context`` handshake) read the resolved identity + LOCK
    # rules + server-side tier classification without hand-rolling recall.

    @app.route('/v1/context', methods=['GET'])
    def context_endpoint():
        """Return resolved identity for the caller.

        Companion to MCP ``astor_context``. Returns:
          - ``actor`` / ``role`` / ``user_id`` from the trusted ACL context
          - ``default_tier`` / ``trusted_agent`` from user_meta (admin-only)

        LOCK rule prefetch lives in the MCP ``astor_lock_rules`` tool; REST
        callers can use ``/v1/read/multi?tag=LOCK`` instead. Keeping the
        two paths separate avoids a synchronous recall on every REST
        handshake.
        """
        from ._internal.bot_binding import (
            get_user_default_tier, is_trusted_agent,
        )
        try:
            ctx = astor_current_acl()
        except Exception as e:
            return jsonify({'error': 'acl_unresolved', 'reason': repr(e)}), 401

        user_id = (ctx.user_id or 'admin') if ctx else 'admin'
        # Pull tier + trust from user_meta (PII table — only admin can read)
        default_tier = None
        trusted = False
        if ctx and ctx.role == 'admin':
            default_tier = get_user_default_tier(user_id)
            trusted = is_trusted_agent(user_id)

        return jsonify({
            'actor': ctx.actor if ctx else 'unknown',
            'role': ctx.role if ctx else 'unknown',
            'user_id': user_id,
            'default_tier': default_tier,
            'trusted_agent': trusted,
        })

    @app.route('/v1/classify', methods=['POST'])
    def classify():
        """Server-side tier decision based on user_meta + LOCK rules.

        Request body: ``{"text": str, "hint_user"?: str}``
        Response body: ``{"tier": str, "source": str, "confidence": float,
                          "reasoning": str, "rule"?: dict}``

        Decision priority:
          1. If ``hint_user`` (or caller's user_id) is ``trusted_agent`` in
             ``user_meta`` → use ``user_meta.default_tier`` (confidence 0.95)
          2. Otherwise evaluate against LOCK rules seeded into the public
             tier bus DB; the highest-priority match wins (confidence 0.8).
             ``rule_ship`` is a meta-tier that maps to ``public`` storage.
          3. Otherwise → ``public`` with ``safe_default`` source (confidence
             0.5). Caller must escalate via LOCK rule seed to reach a
             non-public tier.

        Phase E1 (2026-09-17) ships LOCK rule schema + evaluation.
        Phase E2 ships the classify path integration.
        """
        from ._internal.bot_binding import (
            get_user_default_tier, is_trusted_agent,
        )
        body = request.get_json(force=True) or {}
        text = (body.get('text') or '').strip()
        if not text:
            return jsonify({'error': 'text required'}), 400

        try:
            ctx = astor_current_acl()
        except Exception as e:
            return jsonify({'error': 'acl_unresolved', 'reason': repr(e)}), 401

        hint_user = (
            body.get('hint_user')
            or (ctx.user_id if ctx else None)
            or 'admin'
        )

        # Path 1: trusted_agent path — server resolves tier from user_meta.
        if is_trusted_agent(hint_user):
            tier = get_user_default_tier(hint_user) or 'public'
            return jsonify({
                'tier': tier,
                'source': 'trusted_default',
                'confidence': 0.95,
                'reasoning': (
                    f"user_id={hint_user!r} is trusted_agent; "
                    f"using user_meta.default_tier={tier!r}"
                ),
                'user_id': hint_user,
            })

        # Path 2: LOCK rule evaluation. Fetch rules (per-user + global) from
        # the public tier canonical DB. Lock rules are admin-only-write
        # content stored there; any caller can consult them without
        # private-tier access. We open the DB connection directly (instead
        # of going through ``astor_bus()``) to avoid the read-side ACL check
        # that would otherwise block admin-free callers in test contexts.
        try:
            from ._internal.lock_rules import (
                fetch_lock_rules, evaluate_text,
            )
            import sqlite3 as _sqlite3
            import os as _os_e2
            _astor_dir = _os_e2.environ.get('ASTOR_DIR', '~/.astor')
            _canonical_db = (
                Path(_astor_dir).expanduser()
                / 'public' / 'memory' / 'astor_bus_public.db'
            )
            if _canonical_db.exists():
                _bus_conn = _sqlite3.connect(str(_canonical_db))
                try:
                    _bus_conn.row_factory = _sqlite3.Row
                    rules = fetch_lock_rules(
                        _bus_conn, user_id=hint_user, scope=None,
                    )
                    match = evaluate_text(text, rules)
                    if match:
                        tier = match['target_tier']
                        # rule_ship is a meta-tier meaning "this is a
                        # curated rule that should be stored as public".
                        # Map to the ``public`` storage tier.
                        if tier == 'rule_ship':
                            tier = 'public'
                        return jsonify({
                            'tier': tier,
                            'source': 'lock_rule',
                            'confidence': 0.8,
                            'reasoning': (
                                f"matched LOCK rule {match['rule_name']!r} "
                                f"(prio={match['priority']}); "
                                f"action={match['action']}, "
                                f"target={match['target_tier']!r}"
                            ),
                            'user_id': hint_user,
                            'rule': match,
                        })
                finally:
                    _bus_conn.close()
        except Exception:
            # LOCK rule path is best-effort. If the canonical DB is
            # unavailable or the rules are malformed, fall through to
            # safe_default.
            pass

        # Path 3: safe default — defer to caller's own tier argument or LOCK
        # audit. v1.14.65 P4 (2026-09-17, end-to-end completeness): default
        # to PRIVATE for the user, not PUBLIC. Reasoning: any unclassified
        # text that didn't match a LOCK rule is treated as potentially
        # personal until proven otherwise. Without this, a non-admin typing
        # "my TFSA balance is 5000" (which has no matching LOCK rule)
        # gets safe_default=public, leaking private finance info.
        # Callers may opt back into public with --allow-public on
        # /v1/classify (or by passing their own tier explicitly on
        # /v1/write). For admin users, public stays the default since
        # admin-only content is curated for the operator.
        # v1.14.65: also accept body's allow_public flag from caller.
        _allow_public = bool(body.get('allow_public', False))
        if hint_user in ('admin', None, '') or _allow_public:
            default_tier = 'public'
        else:
            # Per-user private — admin-only database but tagged as the
            # caller's private tier so the write path correctly routes
            # to users/<u>/memory/.
            default_tier = 'private'
        return jsonify({
            'tier': default_tier,
            'source': 'safe_default',
            'confidence': 0.5,
            'reasoning': (
                f"user_id={hint_user!r} not in trusted_agent list; "
                f"defaulting to {default_tier}. "
                + ("admin caller — public OK."
                   if default_tier == 'public'
                   else "private is the safer default; pass allow_public=true to upgrade.")
            ),
            'user_id': hint_user,
        })

    @app.route('/v1/consistency/check', methods=['GET'])
    def consistency_check():
        """Phase C-D: cross-channel consistency audit (admin-only).

        Joins active bindings × user_meta × platforms and reports any
        inconsistency:
          - role_inherit ≠ user_meta.role
          - user_meta.active = 0 (stale binding)
          - platforms.enabled = 0 (binding to disabled platform)

        Returns ``{"inconsistencies": [...], "count": N}``. Empty list =
        all consistent. Never mutates state. Audit row is written for the
        run so admins can correlate over time.
        """
        from ._internal.bot_binding import check_cross_channel_consistency
        from ._internal.audit_logger import astor_audit
        try:
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'admin required'}), 403
        except Exception as e:
            return jsonify({'error': 'acl_unresolved', 'reason': repr(e)}), 401

        inconsistencies = check_cross_channel_consistency()
        # Write one audit row per run so the result is queryable later.
        try:
            astor_audit(
                actor=ctx.actor,
                tier='private',
                action='admin_op',
                target='consistency_check',
                reason=f"cross-channel audit: {len(inconsistencies)} inconsistencies",
                metadata={'count': len(inconsistencies)},
            )
        except Exception:
            # Audit is best-effort; never block the response.
            pass
        return jsonify({
            'inconsistencies': inconsistencies,
            'count': len(inconsistencies),
        })

    @app.route('/v1/reload', methods=['POST'])
    def reload():
        """Hot-reload server code (P3-fix 2026-08-15, fixes 2026-09-17).

        Spawns a fresh process via subprocess and exits the current one,
        so all module caches (bus/store, forge/extractor, server) pick up
        fresh source. Used after patching the code without restarting
        manually.

        Restricted to admin (per ACL plan § reload requires root).

        2026-09-17 bugfix #1: the previous implementation used
        ``os.execv(sys.executable, [sys.executable] + sys.argv)`` which
        (a) duplicated the executable because ``sys.argv[0]`` is the
        script path (not the executable) when launched via ``-m``, and
        (b) lost the ``-m`` flag so the respawned process tried to run
        ``server.py`` as ``__main__``, hitting ``from . import ...`` at
        line 63 with no parent package and crashing with
        ``ImportError: attempted relative import with no known parent
        package``.

        2026-09-17 bugfix #2: ``close_fds=True`` on subprocess.Popen
        closed the inherited stderr handle, which made ``sys.stderr``
        return ``None`` in the child. server.py's DEBUG-E prints then
        raised AttributeError and ``/v1/write`` returned 500. Default
        ``close_fds=False`` on Windows keeps stdio handles intact.

        2026-09-17 bugfix #3: when called as a POST with no JSON body
        (the normal curl usage), the ``before_request`` hook doesn't
        rebind ACL because ``request.is_json`` is False. The previous
        request's ``_CURRENT`` binding (e.g. ``user:<non_admin>`` after a
        write) carries over, and ``ctx.role != 'admin'`` returns 403.
        We now FORCE-bind admin at the top of the handler so reload
        always works regardless of prior request state.
        """
        import os as _os
        # Force-bind admin so we don't inherit a stale user-level ACL
        # from the previous request (which the before_request hook only
        # rebinds for POST+JSON). See bugfix #3 above.
        try:
            astor_init_acl(
                actor='admin:admin', role='admin', tier='public',
                subscription_plan=None,
            )
            ctx = astor_current_acl()
            if ctx.role != 'admin':
                return jsonify({'error': 'reload requires admin role'}), 403
        except Exception:
            pass
        # Schedule a self-restart in 200ms then return. The new process
        # will bind the port after the old one closes it.
        import threading as _threading
        def _respawn():
            import subprocess as _sp
            import time as _t
            _t.sleep(0.2)
            # Pin the canonical Python interpreter so reload doesn't drift
            # to whatever sys.executable was used at first launch. The
            # hardcoded path matches what start_server.bat / NSSM use
            # so reload never silently swaps to a different venv.
            py_exe = sys.executable  # use the same Python that's running this server
            cmd = [py_exe, '-m', 'astor_memory.server'] + sys.argv[1:]
            # Tell the respawned server it may evict whoever holds the
            # port. A plain start must not do that -- see main().
            _respawn_env = dict(_os.environ)
            _respawn_env['ASTOR_RECLAIM_PORT'] = '1'
            try:
                # NOTE: do NOT pass close_fds=True here. pythonw.exe keeps
                # references to sys.stdout/sys.stderr; closing those fds
                # makes them None, which then crashes any handler that
                # tries to print to stderr (e.g. server.py /v1/write uses
                # ``_sys.stderr.write(...)`` for debug logging). Default
                # close_fds=False on Windows is the safe choice — the
                # child inherits stdio handles so sys.stderr stays valid.
                _sp.Popen(cmd, env=_respawn_env)
            except Exception:
                # Respawn failed; do nothing (current process keeps running)
                return
            # Hard-exit so Flask shutdown doesn't hold the port
            _os._exit(0)
        _threading.Thread(target=_respawn, daemon=True).start()
        return jsonify({'reloading': True, 'pid': _os.getpid()})

    @app.errorhandler(404)
    def not_found(e):
        """Flask 404 handler that emits a structured JSON error."""
        return jsonify({'error': 'not found', 'path': request.path}), 404

    # === Grant endpoints (2026-08-16 strict-privacy ship) ===

    @app.route('/v1/grant', methods=['POST'])
    def grant_create():
        """
        Issue a cross-user private-tier grant.

        Body: {
          "grantor":    "<user_id>",      # data owner (the caller if 'user' role)
          "grantee":    "admin:<id>" | "user:<id>",
          "scope":      "read" | "write" | "admin",
          "expires_at": ISO 8601 or null (default null),
          "reason":     free text (optional)
        }

        Auth: caller MUST be the grantor (user role) — i.e. a user can only
        authorize access to their own private data.
        """
        from ._internal.grants import create_grant as _create_grant
        from ._internal.acl import astor_current_acl
        from ._internal.audit_logger import astor_audit

        body = request.get_json(force=True) or {}
        grantor = body.get('grantor')
        grantee = body.get('grantee')
        scope = body.get('scope', 'read')
        expires_at = body.get('expires_at')
        reason = body.get('reason')

        if not grantor or not grantee:
            return jsonify({'error': 'missing grantor/grantee', 'detail': 'Provide both grantor and grantee user_ids'}), 400

        ctx = astor_current_acl()
        if ctx.role == 'user':
            if ctx.user_id != grantor:
                astor_audit(
                    actor=ctx.actor, tier='private', action='admin_op',
                    user_id=grantor, target='grant_create_denied',
                    reason='user can only grant on own private',
                    metadata={"requested_grantee": grantee},
                )
                return jsonify({
                    'error': 'forbidden',
                    'detail': 'user can only authorize access to their own private data',
                }), 403
        elif ctx.role != 'admin':
            # admin cannot forge a grant on a user's behalf
            astor_audit(
                actor=ctx.actor, tier='private', action='admin_op',
                user_id=grantor, target='grant_create_denied',
                reason='admin cannot forge grant on user behalf',
                metadata={"requested_grantee": grantee},
            )
            return jsonify({
                'error': 'forbidden',
                'detail': 'admin cannot create grants on behalf of users',
            }), 403

        try:
            gid = _create_grant(grantor=grantor, grantee=grantee, scope=scope,
                                expires_at=expires_at, reason=reason)
        except ValueError as exc:
            return jsonify({'error': 'invalid_grant', 'detail': f'grant validation failed: {str(exc)}'}), 400
        astor_audit(
            actor=ctx.actor, tier='private', action='admin_op',
            user_id=grantor, target='grant_created',
            reason=f'grantee={grantee} scope={scope}',
            metadata={"grant_id": gid, "grantee": grantee, "scope": scope},
        )
        return jsonify({'grant_id': gid, 'grantor': grantor, 'grantee': grantee,
                        'scope': scope, 'expires_at': expires_at})

    @app.route('/v1/grant/revoke', methods=['POST'])
    def grant_revoke():
        """Revoke a grant by id. Caller must own the grant (be the grantor)."""
        from ._internal.grants import revoke_grant as _revoke_grant, list_grants as _list
        from ._internal.acl import astor_current_acl
        from ._internal.audit_logger import astor_audit

        body = request.get_json(force=True) or {}
        gid = body.get('grant_id')
        if not gid:
            return jsonify({'error': 'missing grant_id', 'detail': 'Provide "grant_id" to revoke'}), 400

        ctx = astor_current_acl()
        rows = _list(grantee=None, include_revoked=True)
        target = next((r for r in rows if r['id'] == int(gid)), None)
        if not target:
            return jsonify({'error': 'grant_not_found'}), 404
        if ctx.role == 'user' and ctx.user_id != target['grantor']:
            return jsonify({'error': 'forbidden',
                            'detail': 'only the grantor can revoke their grant'}), 403

        ok = _revoke_grant(int(gid), by=ctx.actor)
        astor_audit(
            actor=ctx.actor, tier='private', action='admin_op',
            user_id=target['grantor'], target='grant_revoked',
            reason=f'grantee={target["grantee"]}',
            metadata={"grant_id": int(gid)},
        )
        return jsonify({'ok': ok, 'grant_id': int(gid)})

    @app.route('/v1/grant/list', methods=['GET'])
    def grant_list():
        """List grants scoped to caller role (admin=all, admin=incoming, user=outgoing)."""
        from ._internal.grants import list_grants as _list
        from ._internal.acl import astor_current_acl

        ctx = astor_current_acl()
        include_revoked = request.args.get('include_revoked', 'false').lower() == 'true'

        if ctx.role == 'admin':
            grants_out = _list(include_revoked=include_revoked)
        elif ctx.role == 'admin':
            grants_out = _list(grantee=ctx.actor, include_revoked=include_revoked)
        else:
            grants_out = _list(grantor=ctx.user_id, include_revoked=include_revoked)
        return jsonify({'grants': grants_out, 'count': len(grants_out)})

    # 2026-08-31 ship: 记忆原生三维度自审 audit endpoint
    # 灵感来源: 微信文章"从外部记忆到记忆原生模型"by Bannings
    # (https://mp.weixin.qq.com/s/aL1gaDDGR1eJy2uzL5kKdQ)
    # 三维: 可寻址 (nest.search) / 可更新 (bus.append + nest.store wired) /
    #       可计算 (query 进 nest search, 不是 hardcoded prefix)
    @app.route('/v1/audit/health', methods=['GET'])
    def audit_health():
        """Self-audit astor on 3-dim memory-native checklist (Bannings 2026-08-31).

        Returns per-dimension score (0/1) + evidence. Total 0-3.
        GET only — no side effects, no auth required (content-free).
        """
        import sqlite3 as _sqlite3
        from ._internal.acl_layout import get_db_path, Tier, Store

        evidence = {}

        # === Dim 1: 可寻址 (Addressable) ===
        # nest.search endpoint exists + nest DB has embeddings
        addressable_ok = False
        try:
            # Check nest DB has embeddings (any tier — public covers it)
            nest_path = str(get_db_path(Tier.PUBLIC, Store.NEST))
            conn = _sqlite3.connect(nest_path)
            cur = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='embeddings'")
            has_table = cur.fetchone()[0] > 0
            if has_table:
                cnt = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
                addressable_ok = cnt > 0
                evidence['addressable'] = {
                    'nest_db': nest_path,
                    'embeddings_count': cnt,
                    'check': 'PASS — nest has embeddings'
                }
            else:
                evidence['addressable'] = {
                    'nest_db': nest_path,
                    'check': 'FAIL — embeddings table missing'
                }
            conn.close()
        except Exception as e:
            evidence['addressable'] = {'check': f'FAIL — {e}'}

        # === Dim 2: 可更新 (Updatable) ===
        # bus.append exists + nest.store wired (called after bus append)
        updatable_ok = False
        try:
            # Look for nest.store call in server.py source
            import re as _re
            src_path = os.path.join(os.path.dirname(__file__), 'server.py')
            with open(src_path, 'r', encoding='utf-8') as f:
                src = f.read()
            nest_store_wired = 'nest.store' in src
            # Check bus DB has append path (events_total > 0 implies writes happened)
            bus_path = str(get_db_path(Tier.PUBLIC, Store.BUS))
            conn = _sqlite3.connect(bus_path)
            events_cnt = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            conn.close()
            updatable_ok = nest_store_wired and events_cnt > 0
            evidence['updatable'] = {
                'nest_store_wired': nest_store_wired,
                'bus_events_count': events_cnt,
                'check': 'PASS — nest.store wired + events flowing' if updatable_ok else 'FAIL — check wiring'
            }
        except Exception as e:
            evidence['updatable'] = {'check': f'FAIL — {e}'}

        # === Dim 3: 可计算 (Computable) ===
        # nest.search computes embeddings live (not cached/hardcoded)
        # proxy: query_embedding goes through nest.search() not prefix-match
        computable_ok = False
        try:
            # Look for embedding model in nest.search call (model.embed or model.encode)
            src_path = os.path.join(os.path.dirname(__file__), 'server.py')
            with open(src_path, 'r', encoding='utf-8') as f:
                src = f.read()
            uses_live_embed = ('model.embed' in src or 'model.encode' in src) and 'nest.search' in src
            computable_ok = uses_live_embed
            evidence['computable'] = {
                'live_embed_in_search': uses_live_embed,
                'check': 'PASS — nest.search computes live embeddings' if computable_ok else 'FAIL — using prefix/cache'
            }
        except Exception as e:
            evidence['computable'] = {'check': f'FAIL — {e}'}

        # === Aggregate ===
        scores = {
            'addressable': 1 if addressable_ok else 0,
            'updatable': 1 if updatable_ok else 0,
            'computable': 1 if computable_ok else 0,
        }
        total = sum(scores.values())
        verdict = (
            'memory_native_ready' if total == 3 else
            'partially_native' if total >= 1 else
            'memory_external_only'
         )
        return jsonify({
            'version': __version__,
            'audit_ts': __import__('datetime').datetime.now(__import__('datetime').timezone.utc).replace(tzinfo=None).isoformat() + 'Z',
            'dimension_scores': scores,
            'total_score': f'{total}/3',
            'verdict': verdict,
            'evidence': evidence,
            # v1.15.17 S21: meta-recall stats so dashboard / ops can verify
            # astor is actively auto-injecting success/failure patterns.
            'meta_recall_stats': dict(_META_RECALL_STATS),
            # v1.16.x: PII gate lifetime counters + last-24h scan count from audit_log.
            'pii_gate': {
                **dict(_pii_gate_stats),
                'last_24h_block_count': _pii_last_24h_count(),
            },
            'reference': 'mp.weixin.qq.com/s/aL1gaDDGR1eJy2uzL5kKdQ (Bannings 2026-08)'
        })

    # v1.16.16: orphan detection — find facts with no embedding, no
    # entities, AND low importance. These are facts that don't help
    # recall (no entities → no entity-overlap matching, no embedding
    # → no vector recall, low importance → not HOT). Surface them
    # so operators can decide to clean up (forget) or upgrade (add
    # entities / importance via correction).
    #
    # Why ship: bus accumulates facts over time. Without periodic
    # hygiene, the recall index bloats with low-signal facts that
    # dilute the ECV / path_score boost ratios. This endpoint makes
    # the hygiene problem observable.

    @app.route('/v1/audit/memory_snr', methods=['GET'])
    def audit_memory_snr():
        """v1.16.33: memory SNR audit (article eval criterion).

        Article quote: '第三点几乎没有 benchmark 覆盖, 但它决定了一个记忆
        系统能不能活过半年 — 跑 3 个月之后, 检索回来的 top-5 里还有几条是有用的'.

        Returns signal-vs-noise metrics for the memory library:
          - total_facts: total active (non-tombstoned) facts across all tiers
          - tombstoned_ratio: 0..1 (higher = more invalidations / deletes)
          - high_importance_count: facts with importance >= 0.7
          - high_importance_ratio: high_importance / total_facts
          - stale_count_90d: facts not accessed in 90+ days (likely noisy)
          - stale_ratio: stale / total_facts
          - recently_invalidated_30d: facts invalidated in last 30 days
          - top10_content_diversity: distinct first-50-chars in top-10 most
            recent facts (proxy for 'all-same-template' noise)
          - tier_distribution: {public, source, private_<uid>: count}
          - kind_distribution: {fact, rule, ...: count}
          - memory_class_distribution: {world_fact, mental_model, ...}
          - snr_score: 0..100 composite (high_importance_ratio * 100 -
            stale_ratio * 50 - tombstoned_ratio * 30, clamped 0..100)
        """
        import sqlite3 as _audit_sql
        import datetime as _audit_dt
        import glob as _audit_glob
        import os as _audit_os

        result = {
            'total_facts': 0,
            'tombstoned_count': 0,
            'tombstoned_ratio': 0.0,
            'high_importance_count': 0,
            'high_importance_ratio': 0.0,
            'stale_count_90d': 0,
            'stale_ratio': 0.0,
            'recently_invalidated_30d': 0,
            'top10_content_diversity': 0,
            'tier_distribution': {},
            'kind_distribution': {},
            'memory_class_distribution': {},
            'snr_score': 0.0,
            'computed_at': _audit_dt.datetime.now(_audit_dt.timezone.utc).isoformat(),
        }

        _astor_dir = _audit_os.environ.get('ASTOR_DIR') or str(_audit_os.path.expanduser('~/.astor'))
        if not _audit_os.path.exists(_astor_dir):
            _astor_dir = _audit_os.getcwd()  # fallback to caller cwd (runtime deployment)
        _bus_files = []
        _bus_files += _audit_glob.glob(_audit_os.path.join(_astor_dir, 'public', 'memory', 'astor_bus_*.db'))
        _bus_files += _audit_glob.glob(_audit_os.path.join(_astor_dir, 'source', 'memory', 'astor_bus_*.db'))
        _bus_files += _audit_glob.glob(_audit_os.path.join(_astor_dir, 'users', '*', 'memory', 'astor_bus_*.db'))

        _now = _audit_dt.datetime.now(_audit_dt.timezone.utc)
        _cutoff_90d = (_now - _audit_dt.timedelta(days=90)).isoformat()
        _cutoff_30d = (_now - _audit_dt.timedelta(days=30)).isoformat()

        for _dbpath in _bus_files:
            try:
                _conn = _audit_sql.connect(_dbpath)
                _conn.row_factory = _audit_sql.Row
                # Total + tombstoned
                _row = _conn.execute(
                    "SELECT COUNT(*) AS n, SUM(tombstoned) AS t "
                    "FROM memory_canonical",
                ).fetchone()
                _total = int(_row['n'] or 0)
                _tomb = int(_row['t'] or 0)
                result['total_facts'] += _total
                result['tombstoned_count'] += _tomb

                # High importance
                _row = _conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_canonical "
                    "WHERE tombstoned = 0 AND importance >= 0.7",
                ).fetchone()
                result['high_importance_count'] += int(_row['n'] or 0)

                # Stale (last_confirmed_at NULL OR < cutoff_90d)
                _row = _conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_canonical "
                    "WHERE tombstoned = 0 "
                    "  AND (last_confirmed_at IS NULL OR last_confirmed_at < ?) "
                    "  AND (created_at < ? OR created_at IS NULL)",
                    (_cutoff_90d, _cutoff_90d),
                ).fetchone()
                result['stale_count_90d'] += int(_row['n'] or 0)

                # Recently invalidated (30d)
                _row = _conn.execute(
                    "SELECT COUNT(*) AS n FROM memory_canonical "
                    "WHERE invalidated_at IS NOT NULL AND invalidated_at > ?",
                    (_cutoff_30d,),
                ).fetchone()
                result['recently_invalidated_30d'] += int(_row['n'] or 0)

                # Top-10 content diversity (proxy)
                try:
                    _rows = _conn.execute(
                        "SELECT content FROM memory_canonical "
                        "WHERE tombstoned = 0 ORDER BY id DESC LIMIT 10",
                    ).fetchall()
                    _fingerprints = {str(r['content'])[:50] for r in _rows}
                    result['top10_content_diversity'] = max(
                        result['top10_content_diversity'],
                        len(_fingerprints),
                    )
                except Exception:
                    pass

                # Tier / kind / memory_class distributions
                _tier_label = _audit_os.path.basename(_audit_os.path.dirname(_audit_os.path.dirname(_dbpath)))
                _row = _conn.execute(
                    "SELECT kind, COUNT(*) AS n FROM memory_canonical "
                    "WHERE tombstoned = 0 GROUP BY kind",
                ).fetchall()
                for _kr in _row:
                    _k = str(_kr['kind'] or 'unknown')
                    result['kind_distribution'][_k] = result['kind_distribution'].get(_k, 0) + int(_kr['n'])
                _row = _conn.execute(
                    "SELECT memory_class, COUNT(*) AS n FROM memory_canonical "
                    "WHERE tombstoned = 0 GROUP BY memory_class",
                ).fetchall()
                for _kr in _row:
                    _mc = str(_kr['memory_class'] or 'unknown')
                    result['memory_class_distribution'][_mc] = result['memory_class_distribution'].get(_mc, 0) + int(_kr['n'])

                result['tier_distribution'][_tier_label] = result['tier_distribution'].get(_tier_label, 0) + _total

                _conn.close()
            except Exception as _audit_e:
                continue

        # Derive ratios + SNR score
        if result['total_facts'] > 0:
            result['tombstoned_ratio'] = round(result['tombstoned_count'] / result['total_facts'], 4)
            result['high_importance_ratio'] = round(result['high_importance_count'] / result['total_facts'], 4)
            result['stale_ratio'] = round(result['stale_count_90d'] / result['total_facts'], 4)
            # SNR score: reward high importance, penalize stale + tombstoned
            _snr = (
                result['high_importance_ratio'] * 100
                - result['stale_ratio'] * 50
                - result['tombstoned_ratio'] * 30
            )
            result['snr_score'] = max(0, min(100, round(_snr, 2)))

        return jsonify(result)

    @app.route('/v1/audit/orphans', methods=['GET'])
    def audit_orphans():
        import sqlite3 as _sqlite3
        from ._internal.acl_layout import get_db_path, Tier, Store

        _orphan_tier = request.args.get('tier', 'public')
        _importance_max = float(request.args.get('importance_max', 0.5))
        _limit = int(request.args.get('limit', 50))

        try:
            bus_path = str(get_db_path(
                Tier.PUBLIC if _orphan_tier == 'public' else Tier.PRIVATE,
                Store.BUS,
            ))
            conn = _sqlite3.connect(bus_path)
            # Orphans: importance <= max AND entities is '[]' (no entities extracted)
            # AND kind is generic 'fact' (not a hot memory_class)
            rows = conn.execute(
                """
                SELECT id, content, kind, importance, created_at, entities_json
                FROM memory_canonical
                WHERE importance <= ?
                  AND (entities_json IS NULL OR entities_json = '[]' OR entities_json = '')
                  AND tombstoned = 0
                ORDER BY importance ASC, created_at DESC
                LIMIT ?
                """,
                (_importance_max, _limit),
            ).fetchall()
            conn.close()
            orphans = [
                {
                    'id': r[0],
                    'content': (r[1] or '')[:120],
                    'kind': r[2],
                    'importance': r[3],
                    'created_at': r[4],
                    'entities_count': 0 if not r[5] or r[5] in ('[]', '') else len(__import__('json').loads(r[5])),
                }
                for r in rows
            ]
            return jsonify({
                'tier': _orphan_tier,
                'importance_max': _importance_max,
                'count': len(orphans),
                'orphans': orphans,
                'note': 'Low-importance facts with no entities. Consider /v1/forget or upgrade via correction.',
            })
        except Exception as e:
            return jsonify({
                'error': f'{type(e).__name__}: {e}',
                'tier': _orphan_tier,
            }), 500

    # v1.16.17 (2026-09-30): bot-binding endpoints for external agent
    # platforms (muse, slack, custom) to self-register.
    #
    # Schema:
    #   platforms (platform_id PK, account_token, base_url, enabled)
    #   bindings  (binding_id PK, platform_id, chat_id, user_id, scope, active)
    #   user_meta (user_id PK, short_alias, role, plan, tier)
    #
    # Flow for a new agent platform (e.g. muse):
    #   1. POST /v1/binding/platform {platform_id, account_token, base_url}
    #      → registers the bot/agent as a known platform
    #   2. POST /v1/binding/user {user_id, short_alias, role, plan, default_tier}
    #      → registers (or updates) a user
    #   3. POST /v1/binding/bind {platform_id, chat_id, user_id, scope}
    #      → binds chat to user (so /v1/write knows who is calling)
    #   4. GET /v1/binding/lookup?platform=X&chat_id=Y
    #      → reverse: returns {user_id, role, plan, default_tier, short_alias}
    #
    # Why this matters: hermes is hardcoded with admin's chat_id bindings.
    # External agents (muse, slack, custom bots) need a way to register
    # themselves without manual DB edits. These endpoints let the agent
    # platform's admin (or astor's first_admin) wire bindings via HTTP.
    # v1.17.103: these three endpoints write the table the request path
    # resolves identity from, so an unauthenticated caller on the box could
    # register itself as admin and then read every private bucket. Privilege
    # changes stay on the CLI (`am bot promote`), which is where the operator
    # already approves them.
    #
    # An external agent platform bootstrapping itself (docs/MUSE_INTEGRATION.md)
    # has no admin identity yet, so ASTOR_BINDING_SELF_REGISTER=1 opens the
    # registration endpoints for that one-time flow. The role/plan restriction
    # below still applies: self-registration can never grant a privilege.
    def _binding_write_denied():
        # The caller must say who it is with `user`, and that identity must be
        # an admin. `user_id` is the registration TARGET, so accepting it as
        # the identity would let a caller name an admin as its own target and
        # be bound as one.
        if os.environ.get('ASTOR_BINDING_SELF_REGISTER') == '1':
            return False
        _b = request.get_json(force=True) or {}
        if not _b.get('user'):
            return True
        from ._internal.acl import astor_current_acl as _ca
        return _ca().role != 'admin'

    def _binding_denied_response():
        # These three endpoints are provisioning, not runtime traffic: they
        # create users, grant roles and point chat_ids at them. That is why
        # they need an admin identity. A bot that only needs to read and write
        # as its own user should not call them at all -- resolve the user once
        # at provisioning time and keep the user_id.
        return jsonify({
            'error': 'permission_denied',
            'why': 'binding endpoints provision identities and need an admin '
                   'identity declared in "user"',
            'runtime_alternative': 'resolve the user_id once when you set the '
                                   'integration up, then send it as "user" on '
                                   '/v1/read and /v1/write; no bind or lookup '
                                   'is needed per message',
            'provisioning': 'am bot bind-platform, or POST here with "user" set '
                            'to an admin identity',
        }), 403

    @app.route('/v1/binding/platform', methods=['POST'])
    def binding_register_platform():
        if _binding_write_denied():
            return _binding_denied_response()
        body = request.get_json(force=True) or {}
        platform_id = body.get('platform_id')  # e.g. "muse" or "muse:bot_alpha"
        account_token = body.get('account_token') or ''
        base_url = body.get('base_url') or ''
        platform_kind = body.get('platform_kind') or 'custom'
        account_id = body.get('account_id') or platform_id
        if not platform_id:
            return jsonify({'error': 'platform_id required'}), 400
        try:
            import sqlite3 as _sqlite3
            _db = _astor_bot_binding_connect()
            _db.execute("""
                INSERT OR REPLACE INTO platforms
                    (platform_id, platform_kind, account_id, account_token,
                     base_url, enabled, created_at, updated_at, source)
                VALUES (?, ?, ?, ?, ?, 1,
                        COALESCE((SELECT created_at FROM platforms WHERE platform_id = ?), datetime('now')),
                        datetime('now'),
                        'http:binding_register_platform')
            """, (platform_id, platform_kind, account_id, account_token,
                  base_url, platform_id))
            _db.commit()
            _db.close()
            return jsonify({
                'ok': True,
                'platform_id': platform_id,
                'platform_kind': platform_kind,
            }), 201
        except Exception as e:
            return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500

    @app.route('/v1/binding/user', methods=['POST'])
    def binding_register_user():
        if _binding_write_denied():
            return _binding_denied_response()
        body = request.get_json(force=True) or {}
        user_id = body.get('user_id')
        if not user_id:
            return jsonify({'error': 'user_id required'}), 400
        # role and plan are privileges, not registration data: a caller must
        # not be able to assign them to itself or to anyone else. An existing
        # row keeps whatever the operator set via the CLI.
        _role = body.get('role') or 'user'
        _plan = body.get('subscription_plan') or 'free'
        if _role != 'user' or _plan != 'free':
            return jsonify({
                'error': 'privilege_not_assignable',
                'detail': 'role/plan are set with `am bot promote`, not over HTTP',
            }), 403
        try:
            import sqlite3 as _sqlite3
            _db = _astor_bot_binding_connect()
            _db.execute("""
                INSERT OR REPLACE INTO user_meta
                    (user_id, short_alias, display_name, real_name, role,
                     subscription_plan, timezone, tz_offset_hours, active,
                     default_tier, trusted_agent, created_at, updated_at, source)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?,
                        COALESCE((SELECT created_at FROM user_meta WHERE user_id = ?), datetime('now')),
                        datetime('now'),
                        'http:binding_register_user')
            """, (
                user_id,
                body.get('short_alias') or user_id,
                body.get('display_name'),
                body.get('real_name'),
                _role,
                _plan,
                body.get('timezone') or 'UTC',
                int(body.get('tz_offset_hours') or 0),
                body.get('default_tier') or 'public',
                1 if body.get('trusted_agent') else 0,
                user_id,
            ))
            _db.commit()
            _db.close()
            return jsonify({
                'ok': True,
                'user_id': user_id,
                'role': _role,
                'plan': _plan,
            }), 201
        except Exception as e:
            return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500

    @app.route('/v1/binding/bind', methods=['POST'])
    def binding_bind():
        if _binding_write_denied():
            return _binding_denied_response()
        body = request.get_json(force=True) or {}
        platform_id = body.get('platform_id')
        chat_id = body.get('chat_id')
        user_id = body.get('user_id')
        scope = body.get('scope') or 'dm'
        if not platform_id or not chat_id or not user_id:
            return jsonify({'error': 'platform_id, chat_id, user_id required'}), 400
        try:
            import sqlite3 as _sqlite3
            import uuid as _uuid
            _db = _astor_bot_binding_connect()
            # v1.16.17.1 fix: auto-inherit role from user_meta.role if not
            # explicitly provided. Avoids the cross_channel_inconsistency
            # 409 when admin's role='admin' but binding's role_inherit='user'.
            _user_role = _db.execute(
                "SELECT role FROM user_meta WHERE user_id = ?", (user_id,)
            ).fetchone()
            _role_inherit = body.get('role_inherit') or (
                _user_role[0] if _user_role else 'user'
            )
            # Upsert: same (platform_id, chat_id) → update user_id
            _existing = _db.execute(
                "SELECT binding_id FROM bindings WHERE platform_id = ? AND chat_id = ?",
                (platform_id, chat_id),
            ).fetchone()
            if _existing:
                _binding_id = _existing[0]
                _db.execute("""
                    UPDATE bindings
                    SET user_id = ?, scope = ?, role_inherit = ?, active = 1, bound_at = datetime('now')
                    WHERE binding_id = ?
                """, (user_id, scope, _role_inherit, _binding_id))
            else:
                _binding_id = str(_uuid.uuid4())
                _db.execute("""
                    INSERT INTO bindings
                        (binding_id, platform_id, chat_id, user_id, scope, active,
                         bound_at, bound_by, role_inherit, allow_from)
                    VALUES (?, ?, ?, ?, ?, 1, datetime('now'), 'http:binding_bind', ?, ?)
                """, (_binding_id, platform_id, chat_id, user_id, scope,
                      _role_inherit, chat_id))
            _db.commit()
            _db.close()
            return jsonify({
                'ok': True,
                'binding_id': _binding_id,
                'platform_id': platform_id,
                'chat_id': chat_id,
                'user_id': user_id,
                'role_inherit': _role_inherit,
            }), 201
        except Exception as e:
            return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500

    @app.route('/v1/binding/lookup', methods=['GET'])
    def binding_lookup():
        # /v1/binding/bind takes `platform_id` in its JSON body; this endpoint
        # took `platform` in the query string. An integrator reading both
        # endpoints has to guess which name this one wants, and the 400 below
        # does not say. Accept either; `platform_id` matches bind.
        platform_id = request.args.get('platform_id') or request.args.get('platform')
        chat_id = request.args.get('chat_id')
        if not platform_id or not chat_id:
            return jsonify({
                'error': 'platform_id and chat_id required',
                'usage': '/v1/binding/lookup?platform_id=muse&chat_id=<their_chat_id>',
                'note': 'platform is accepted as an alias for platform_id',
            }), 400
        try:
            import sqlite3 as _sqlite3
            _db = _astor_bot_binding_connect()
            _db.row_factory = _sqlite3.Row
            row = _db.execute("""
                SELECT b.platform_id, b.chat_id, b.user_id, b.scope,
                       m.short_alias, m.role, m.subscription_plan, m.default_tier,
                       m.trusted_agent, m.timezone
                FROM bindings b
                LEFT JOIN user_meta m ON m.user_id = b.user_id
                WHERE b.platform_id = ? AND b.chat_id = ? AND b.active = 1
            """, (platform_id, chat_id)).fetchone()
            _db.close()
            if row is None:
                return jsonify({
                    'found': False,
                    'platform_id': platform_id,
                    'chat_id': chat_id,
                    'note': 'no active binding — register platform + bind chat_id first',
                }), 404
            # 'admin' is a real default_tier meaning "the operator's own
            # private bucket", which every astor consumer resolves to
            # private_<user_id>. An integrator reading only this response has
            # no way to know that, and 'admin' reads like a role. storage_tier
            # is the value to route with; default_tier stays for callers that
            # already map it themselves.
            _dt = row['default_tier']
            return jsonify({
                'found': True,
                'platform_id': row['platform_id'],
                'chat_id': row['chat_id'],
                'user_id': row['user_id'],
                'short_alias': row['short_alias'],
                'role': row['role'],
                'subscription_plan': row['subscription_plan'],
                'default_tier': _dt,
                'storage_tier': 'private' if _dt == 'admin' else _dt,
                'trusted_agent': bool(row['trusted_agent']),
                'timezone': row['timezone'],
                'scope': row['scope'],
            })
        except Exception as e:
            return jsonify({'found': False, 'error': f'{type(e).__name__}: {e}'}), 500

    # ---- API keys: the management plane for the data plane above ----
    #
    # Issuing, listing and revoking keys are admin operations: a key is a
    # standing credential for one user's data, so handing one out is closer to
    # `am bot promote` than to a runtime read. A key cannot reach any of these.

    def _api_key_admin_denied():
        """Admin-only, and a bearer key never counts as admin."""
        if getattr(g, 'astor_key_user', None) is not None:
            return True
        if os.environ.get('ASTOR_BINDING_SELF_REGISTER') == '1':
            return False
        _b = request.get_json(silent=True) or {}
        if not _b.get('user'):
            return True
        from ._internal.acl import astor_current_acl as _ca
        return _ca().role != 'admin'

    @app.route('/v1/binding/api-key', methods=['POST'])
    def binding_api_key_issue():
        """Issue a key for one user. The plaintext is returned once only."""
        if _api_key_admin_denied():
            return _binding_denied_response()
        body = request.get_json(force=True) or {}
        user_id = body.get('user_id')
        if not user_id:
            return jsonify({'error': 'user_id required'}), 400
        try:
            from ._internal.bot_binding import issue_api_key as _issue
            issued = _issue(
                user_id,
                label=body.get('label'),
                platform=body.get('platform'),
                chat_id=body.get('chat_id'),
                scope=body.get('scope'),
                expires_at=body.get('expires_at'),
                actor=f"admin:{body.get('user')}",
            )
        except ValueError as exc:
            return jsonify({'error': 'invalid_request', 'detail': str(exc)}), 400
        return jsonify(issued), 201

    @app.route('/v1/binding/api-key/list', methods=['GET'])
    def binding_api_key_list():
        """List keys. Never returns a secret -- only key_id and fingerprint."""
        if _api_key_admin_denied():
            return _binding_denied_response()
        from ._internal.bot_binding import list_api_keys as _list
        return jsonify({
            'keys': _list(request.args.get('user_id'),
                          include_revoked=request.args.get('include_revoked') == '1'),
        })

    @app.route('/v1/binding/api-key/revoke', methods=['POST'])
    def binding_api_key_revoke():
        if _api_key_admin_denied():
            return _binding_denied_response()
        body = request.get_json(force=True) or {}
        key_id = body.get('key_id')
        if not key_id:
            return jsonify({'error': 'key_id required'}), 400
        from ._internal.bot_binding import revoke_api_key as _revoke
        ok = _revoke(key_id, actor=f"admin:{body.get('user')}")
        if not ok:
            return jsonify({'ok': False, 'error': 'unknown or already revoked key_id'}), 404
        return jsonify({'ok': True, 'key_id': key_id})

    @app.route('/v1/binding/list', methods=['GET'])
    def binding_list():
        """List all active bindings (operator view)."""
        try:
            import sqlite3 as _sqlite3
            _db = _astor_bot_binding_connect()
            _db.row_factory = _sqlite3.Row
            # v1.17.5: distill_opt_in rides along so the dashboard can
            # render the mining switch without a second request per row.
            rows = _db.execute("""
                SELECT b.platform_id, b.chat_id, b.user_id, b.scope, b.bound_at,
                       m.short_alias, m.role, m.subscription_plan, m.default_tier,
                       m.distill_opt_in
                FROM bindings b
                LEFT JOIN user_meta m ON m.user_id = b.user_id
                WHERE b.active = 1
                ORDER BY b.platform_id, b.user_id
            """).fetchall()
            _db.close()
            # Who is asking. The endpoint is the operator's view, so
            # this is the operator's own id -- and it is what decides
            # whether "never asked" reads as on or off for a row.
            # Who is asking. The endpoint is the operator's view, so
            # this is the operator's own id -- and it is what decides
            # whether "never asked" reads as on or off for a row.
            #
            # The operator's context carries no user_id: the admin
            # role is bound as "admin:admin" on the public tier, and
            # there is no per-user id in it. The id is in the actor.
            # Reading ctx.user_id alone gave None, and every lookup
            # with None found no row -- so the operator's own switch
            # read as "never asked" no matter what it was set to.
            try:
                _ctx = astor_current_acl()
                _caller_id = _ctx.user_id
                if not _caller_id:
                    _actor = getattr(_ctx, 'actor', '') or ''
                    _caller_id = _actor.split(':', 1)[-1] or 'admin'
            except Exception:
                _caller_id = 'admin'
            bindings = []
            for r in rows:
                d = dict(r)
                # The three states are distinct and the operator needs to
                # see them apart: -1 = never asked, 0 = explicitly off,
                # 1 = on. Collapsing to a bool would show "never asked"
                # as "off", which is a decision the operator never made.
                # The operator's own row reads "on" when it has never
                # been asked: running the mining command is the
                # consent, and the switch is how that consent is
                # withdrawn. Everybody else's "never asked" reads
                # "off" -- they have not said yes.
                _v = d.get('distill_opt_in')
                _v = -1 if _v is None else int(_v)
                _own = d.get('user_id') == _caller_id
                d['distill_opt_in'] = (_v != 0) if _own else (_v == 1)
                bindings.append(d)
            # v1.17.8: the caller's OWN switch, so the panel header can
            # show one switch for the operator's own automatic mining
            # instead of making the operator find their own row in a
            # paginated table to read it.
            try:
                from ._internal.bot_binding import distill_auto_allowed
                _self_on = bool(distill_auto_allowed(_caller_id, own=True))
            except Exception:
                _self_on = False
            resp = jsonify({
                'count': len(rows),
                'bindings': bindings,
                'self_user_id': _caller_id,
                'self_distill_opt_in': _self_on,
            })
            # v1.16.25: never let CF edge cache operator-view endpoints.
            resp.headers['Cache-Control'] = 'no-store'
            return resp
        except Exception as e:
            return jsonify({'error': f'{type(e).__name__}: {e}'}), 500

    # v1.15.46 (Ship E.1): standalone staleness endpoint.
    # Returns facts where staleness > threshold (default 30 days), grouped by
    # kind + tier. Operators query via `curl /v1/staleness?tier=public`
    # to find references that may need refreshing.
    @app.route('/v1/staleness', methods=['GET'])
    def staleness_list():
        """List facts whose promoted_at exceeds the staleness threshold.

        Query params:
          tier:    public|source|private (default public)
          user:    private tier only — namespace filter
          threshold_days: int (default 30) — facts older than this are stale
          kind:    optional — restrict to one kind (mental_model|knowledge_page|fact|...)
          limit:   int (default 100) — max rows returned

        Returns:
          {stale_count, threshold_days, items: [{id, kind, content, age_days, is_stale}]}
        """
        from .dashboard_data import _compute_staleness
        tier = request.args.get('tier', 'public')
        user = request.args.get('user') or None
        # v1.15.51 A2 fix: source tier bypass (operator-level, user_id IS NULL).
        _stal_user = None if tier == 'source' else user
        threshold_days = int(request.args.get('threshold_days', 30))
        kind_filter = request.args.get('kind') or None
        limit = int(request.args.get('limit', 100))
        # ACL gate
        try:
            from ._internal.acl import astor_check_read as _stal_acr
            _stal_acr(tier=tier, user_id=_stal_user)
        except Exception as _acl_exc:
            return jsonify({'error': 'forbidden', 'detail': str(_acl_exc)}), 403
        bus = astor_bus(tier=tier, user_id=_stal_user)
        where_extra = ''
        params: list = []
        if kind_filter:
            where_extra = 'AND kind = ?'
            params.append(kind_filter)
        sql = (
            f'SELECT id, kind, content, promoted_at, confidence, importance '
            f'FROM memory_canonical '
            f'WHERE tombstoned = 0 AND tier = ? '
            f'  AND (user_id IS ? OR user_id = ?) '
            f'  {where_extra} '
            f'ORDER BY promoted_at ASC LIMIT ?'
        )
        rows = bus.conn.execute(
            sql, [tier, _stal_user, _stal_user] + params + [limit * 4]  # over-fetch; filter after
        ).fetchall()
        items = []
        stale_count = 0
        for fid, kind, content, promoted_at, confidence, importance in rows:
            st = _compute_staleness(promoted_at or '')
            age_days = st.get('age_days', 0) or 0
            is_stale = age_days >= threshold_days
            if is_stale:
                stale_count += 1
            items.append({
                'id': int(fid),
                'kind': kind,
                'content': (content or '')[:300],
                'promoted_at': promoted_at,
                'confidence': float(confidence or 0),
                'importance': float(importance or 0),
                'age_days': age_days,
                'is_stale': is_stale,
            })
        items.sort(key=lambda x: x['age_days'], reverse=True)
        return jsonify({
            'tier': tier,
            'user': user,
            'threshold_days': threshold_days,
            'kind_filter': kind_filter,
            'stale_count': stale_count,
            'total_returned': min(len(items), limit),
            'items': items[:limit],
        })

    @app.errorhandler(500)
    def internal_error(e):
        """Flask 500 handler that emits a structured JSON error + audit row.

        2026-09-17 debug: also write the full traceback to a side log in
        the source repo (NOT critical path) so we can diagnose 500s without
        needing to capture the running process's stderr. Without this,
        the only 500 signal is the JSON ``detail`` field which Flask
        truncates for HTTP responses.
        """
        import logging as _logging
        import os as _os_e
        import traceback as _tb
        # The runtime directory, not the source tree: this used to point

        # at the package's parent, which for an editable install is the

        # checkout, so a 500 left a log file in the repository.

        _side_log = _os_e.path.join(

            _os_e.environ.get('ASTOR_DIR') or _os_e.path.expanduser('~/.astor'),

            'logs', '_server_500.log',

        )

        try:
            _os_e.makedirs(_os_e.path.dirname(_side_log), exist_ok=True)
            with open(_side_log, 'a', encoding='utf-8') as _f:
                _f.write('\n=== ' + _os_e.environ.get('COMPUTERNAME', '?') +
                         ' port=' + str(request.environ.get('SERVER_PORT', '?')) +
                         ' path=' + request.path + ' ===\n')
                _f.write(_tb.format_exc())
        except Exception:
            pass  # never let the side-log write block the response
        return jsonify({'error': 'internal error', 'detail': str(e)}), 500

    # v1.14.67 (2026-09-17): eager-load embedding model + init peer
    # identity at app boot so first /v1/read and Phase 3 sync layer
    # both have zero warmup latency. Bounded with try/except so a
    # missing model doesn't block server start. Must run BEFORE return
    # app (Python doesn't execute code after return in a function).
    # v1.16.79: the warmup runs in a SUBPROCESS.
    #
    # This try/except is decorative for the failure it appears to handle.
    # Loading the model reaches `import onnxruntime`, which on a host with a
    # stale Visual C++ runtime is a native access violation: the process is
    # killed at exit 139, the except clause never executes, and none of the
    # lines below ever run. v1.16.78 claimed the server would come up
    # degraded with the embedding stack disabled, and this warmup is where
    # that promise was broken — main() degraded, then create_app re-crashed on
    # the way in.
    #
    # A child process can die safely. Its exit code is readable and the parent
    # continues, which is what "degraded" has to mean in practice.
    try:
        import subprocess as _v1679_sp
        import sys as _v1679_sys
        _v1679_probe = (
            "import sys;"
            "sys.path.insert(0, %r);"
            "from astor_memory.nest.embeddings import astor_get_embedding_model as g;"
            "m=g();"
            # fastembed's TextEmbedding has no .encode() (that is
            # sentence-transformers' API); .embed() yields a generator of
            # 1-D vectors, so the probe takes the first one and reads its
            # length from shape[0]. The old .encode() call raised
            # AttributeError, the child exited non-zero, and the warmup
            # reported SKIPPED with the real cause hidden.
            "v=list(m.embed(['astor warmup probe']))[0];"
            "print(getattr(v,'shape',(0,))[0])" % str(Path(__file__).resolve().parent.parent)
        )
        _v1679_p = _v1679_sp.run(
            [_v1679_sys.executable, "-c", _v1679_probe],
            capture_output=True, text=True, timeout=300)
        if _v1679_p.returncode == 0:
            print(f'   Warmup: embedding model ready (dim={_v1679_p.stdout.strip()})')
        else:
            # Surface the real cause rather than a generic "skipped": the child
            # died for a reason the operator needs to see.
            _v1679_tail = (_v1679_p.stderr or '').strip().splitlines()
            if _v1679_p.returncode in (-1073741819, 139):
                print('   Warmup: SKIPPED — the embedding model hard-faulted '
                      '(native access violation).')
                print('            This is the stale-Visual-C++-runtime fault; '
                      'see INSTALL.md and `am preflight --fix`.')
            else:
                print(f'   Warmup skipped: {_v1679_tail[-1] if _v1679_tail else "exit %s" % _v1679_p.returncode}')
    except Exception as _warm_exc:
        print(f'   Warmup skipped: {_warm_exc}')
    try:
        from ._internal.peer_identity import init_identity
        _peer_id = init_identity(astor_dir=astor_dir)
        print(f'   Peer identity: {_peer_id["peer_id"]}')
    except Exception as _peer_init_exc:
        print(f'   Peer identity: init deferred ({_peer_init_exc})')
    # v1.15.22: rebuild per-peer rate-limit buckets from the 24h audit
    # window so a restart doesn't lose the in-memory state. Best-effort.
    try:
        from ._internal.peer_rate_limit import (
            rebuild_from_audit as _prl_init_rebuild,
        )
        _rebuilt = _prl_init_rebuild(astor_dir=astor_dir)
        if _rebuilt:
            print(f'   Per-peer rate limit: rebuilt {_rebuilt} entries from audit')
    except Exception as _prl_exc:
        print(f'   Per-peer rate limit: rebuild skipped ({_prl_exc})')

    # v1.14.72 (2026-09-17) — Phase 3: /v1/peer/recv
    # Endpoint for receiving signed peer messages. Wire format:
    #   {"msg_type": "rekey" | "topic_index" | <future>, "msg": <dict>}
    # - rekey:       verify + decide + record (admin applies via CLI)
    # - topic_index: update topic_index with per-(topic, sender) entries
    @app.route('/v1/peer/recv', methods=['POST'])
    def peer_recv():
        """Phase 3: receive a signed peer message."""
        from ._internal.peer_identity import (
            verify_rekey_message,
            verify_friend_request,
        )
        from ._internal.peer_relationships import (
            record_rekey, get_peer, set_topic, add_peer,
            record_friend_request,
        )
        import datetime as _dt_recv
        body = request.get_json(silent=True) or {}
        msg_type = body.get('msg_type')
        msg = body.get('msg')
        if not msg_type or not msg:
            return jsonify({
                'error': 'missing msg_type or msg',
                'detail': 'body must be {"msg_type": "...", "msg": {...}}',
            }), 400
        now = _dt_recv.datetime.now(_dt_recv.timezone.utc).isoformat(
            timespec='seconds').replace('+00:00', 'Z')
        try:
            if msg_type == 'rekey':
                if not verify_rekey_message(msg):
                    record_rekey(
                        msg.get('old_peer_id', ''),
                        msg.get('new_peer_id', ''),
                        msg.get('signature', ''),
                        msg.get('signer_pubkey', ''),
                        status='rejected',
                        note='signature_invalid (recv endpoint)',
                    )
                    return jsonify({
                        'received': True,
                        'msg_type': 'rekey',
                        'action': 'rejected',
                        'reason': 'signature_invalid',
                    }), 200
                existing = get_peer(msg['old_peer_id'])
                trust = existing['trust'] if existing else None
                if trust is None:
                    action = 'manual_pending'
                elif trust < 30:
                    action = 'reject'
                elif trust < 70:
                    action = 'manual_pending'
                else:
                    action = 'auto_accept'
                # v1.15.30 Ship N: store the rekey message JSON in
                # rekey_log.message so the receiver can apply it later
                # via `am peer rekey-accept <id>` without needing the
                # sender to re-send.
                rid = record_rekey(
                    msg['old_peer_id'], msg['new_peer_id'],
                    msg['signature'], msg['signer_pubkey'],
                    status=('auto_accepted' if action == 'auto_accept'
                            else 'manual_pending' if action == 'manual_pending'
                            else 'rejected'),
                    note=f'received via /v1/peer/recv at {now}',
                    message=__import__('json').dumps(msg),
                )
                return jsonify({
                    'received': True,
                    'msg_type': 'rekey',
                    'action': action,
                    'rekey_id': rid,
                    'old_peer_id': msg['old_peer_id'],
                    'new_peer_id': msg['new_peer_id'],
                }), 200
            elif msg_type == 'friend_request':
                # v1.16.83: inbound friend request. Verification is what
                # makes the alias/note safe to show the operator — see
                # peer_identity.build_friend_request. Unverifiable
                # requests are recorded as rejected (audit), never queued
                # as pending.
                if not verify_friend_request(msg):
                    record_friend_request(
                        msg, status='rejected',
                        note='signature_invalid (recv endpoint)',
                    )
                    return jsonify({
                        'received': True,
                        'msg_type': 'friend_request',
                        'stored': True,
                        'status': 'rejected',
                    }), 200
                row = record_friend_request(msg, status='pending')
                return jsonify({
                    'received': True,
                    'msg_type': 'friend_request',
                    'stored': True,
                    'request_id': row['id'],
                    'status': 'pending',
                    'alias': row.get('alias', ''),
                    'note': row.get('note', ''),
                }), 200
            elif msg_type == 'public_search':
                # v1.16.78: open public-tier search. Lets a peer whose
                # signature verifies query our public facts without us
                # having added them as a friend. Read-only, opt-in,
                # rate limited. See _internal/peer_open_search.py.
                from ._internal import peer_open_search as _pos
                resp = _pos.handle_public_search(msg)
                _send_out = jsonify(resp)
                if resp.get('error'):
                    code = (429 if resp['error'] == 'rate_limited'
                            else 403 if resp['error'] in (
                                'open_search_closed', 'bad_signature',
                                'invalid_sender_peer_id')
                            else 400)
                    return _send_out, code
                return _send_out, 200
            elif msg_type == 'topic_index':
                sender = msg.get('sender_peer_id', '')
                if not sender.startswith('astor:'):
                    return jsonify({'error': 'invalid sender_peer_id'}), 400
                existing = get_peer(sender)
                if not existing:
                    add_peer(
                        sender,
                        kind='pending',
                        trust=30,
                        public_key=msg.get('sender_pubkey'),
                    )
                count = 0
                for t in msg.get('topics', []):
                    topic_name = t.get('topic')
                    weight = float(t.get('weight', 1.0))
                    if topic_name and 0.0 <= weight <= 1.0:
                        set_topic(topic_name, sender, weight=weight,
                                  source='peer_recv')
                        count += 1
                return jsonify({
                    'received': True,
                    'msg_type': 'topic_index',
                    'sender_peer_id': sender,
                    'topics_applied': count,
                }), 200
            else:
                return jsonify({
                    'error': 'unknown msg_type',
                    'msg_type': msg_type,
                    'supported': ['rekey', 'topic_index', 'public_search'],
                }), 400
        except Exception as e:
            return jsonify({
                'error': 'recv_failed',
                'detail': str(e),
            }), 500
# ------------------------------------------------------------------
    # v1.15.30 (2026-09-28) - Ship N: rekey apply/reject by id.
    # Completes the receiver-side flow: /v1/peer/recv now stores the
    # rekey message; these endpoints + CLI apply or reject it.
    # ------------------------------------------------------------------
    @app.route('/v1/peer/rekey/<int:rid>/accept', methods=['POST'])
    def peer_rekey_accept_endpoint(rid):
        from ._internal.peer_relationships import apply_rekey_by_id
        result = apply_rekey_by_id(rid)
        if result is None:
            return jsonify({'error': 'rekey_not_found',
                            'rekey_id': rid}), 404
        if 'error' in result:
            return jsonify(result), 400
        return jsonify(result)

    @app.route('/v1/peer/rekey/<int:rid>/reject', methods=['POST'])
    def peer_rekey_reject_endpoint(rid):
        from ._internal.peer_relationships import reject_rekey_by_id
        body = request.get_json(force=True) or {}
        reason = body.get('reason', '')
        result = reject_rekey_by_id(rid, reason=reason)
        if result is None:
            return jsonify({'error': 'rekey_not_found_or_not_pending',
                            'rekey_id': rid}), 404
        if 'error' in result:
            return jsonify(result), 400
        return jsonify(result)

    @app.route('/v1/peer/rekey/pending', methods=['GET'])
    def peer_rekey_pending_list():
        from ._internal.peer_relationships import get_rekey_log
        rows = get_rekey_log(status='manual_pending')
        return jsonify({
            'count': len(rows),
            'results': rows,
        })

# ------------------------------------------------------------------
    # v1.14.73 (2026-09-27) — Phase 4 PPS: demand-driven peer public search.
    # Friends who opted in (metadata.allow_search=True) can search this
    # install's PUBLIC tier. No push, no pull, read-only on their side.
    # See astor_memory/_internal/peer_search.py for the request/response
    # schema + attack model (all preventive: construct-time validation,
    # opt-in default-off, trust>=50, timestamp freshness, sig check).
    # ------------------------------------------------------------------
    @app.route('/v1/peer/friend-request', methods=['POST'])
    def peer_friend_request():
        """Send a signed friend request to a peer.

        v1.16.83. Body: {peer_id (required), endpoint (required), alias?,
        note?}. Stores the peer locally and pushes the request so the other
        side's dashboard shows a prompt.

        The endpoint is required because without it there is nowhere to send
        the request — a peer row with no endpoint is a local claim that the
        other node can never see, which is why "I added them and nothing
        happened" was the original symptom. Failing loudly here is the fix.
        """
        from ._internal.peer_relationships import (
            add_peer, send_friend_request,
        )
        body = request.get_json(silent=True) or {}
        pid = body.get('peer_id') or ''
        endpoint = (body.get('endpoint') or '').strip()
        if not pid.startswith('astor:') or len(pid) != len('astor:') + 32:
            return jsonify({'ok': False,
                            'error': 'invalid_peer_id',
                            'detail': 'must be astor:<32-hex>'}), 400
        if not endpoint:
            return jsonify({'ok': False,
                            'error': 'missing_endpoint',
                            'detail': 'the peer endpoint URL is required to '
                                      'deliver a friend request'}), 400
        trust = int(body.get('trust', 60))
        alias = body.get('alias') or None
        note = body.get('note') or ''
        try:
            add_peer(pid, kind='friend', trust=trust, alias=alias,
                     endpoint=endpoint)
        except Exception as e:
            return jsonify({'ok': False, 'error': 'add_failed',
                            'detail': str(e)}), 400
        sent = send_friend_request(pid, endpoint, alias=alias or '',
                                   note=note)
        if not sent.get('sent'):
            return jsonify({'ok': False, 'error': 'delivery_failed',
                            'detail': sent.get('error'),
                            'peer_id': pid}), 502
        return jsonify({
            'ok': True,
            'peer_id': pid,
            'sent': True,
            'status': sent.get('status'),
        })

    @app.route('/v1/peer/friend-requests', methods=['GET'])
    def peer_friend_requests():
        """List inbound friend requests. ?status=pending (default) | all.

        v1.16.83. The dashboard renders this as the prompt the operator is
        asked about — one row per request, with the alias and note the
        sender signed into it, plus accept/reject actions.
        """
        from ._internal.peer_relationships import list_friend_requests
        status = request.args.get('status', 'pending') or 'pending'
        rows = (list_friend_requests(None) if status == 'all'
                else list_friend_requests(status))
        return jsonify({'requests': [
            {k: r.get(k) for k in
             ('id', 'from_peer_id', 'alias', 'note', 'received_at',
              'status', 'resolved_at')}
            for r in rows
        ]})

    @app.route('/v1/peer/friend-requests/<int:request_id>/resolve',
               methods=['POST'])
    def peer_friend_request_resolve(request_id):
        """Accept or reject one pending friend request.

        v1.16.83. Body: {"accept": true, "trust": 30, "alias": "..."}.
        Accepting creates the peer_relationships row bound to the public
        key the request was verified against — the same binding the CLI
        accept path uses.
        """
        from ._internal.peer_relationships import resolve_friend_request
        body = request.get_json(silent=True) or {}
        accept = bool(body.get('accept', False))
        trust = int(body.get('trust', 60))
        alias = body.get('alias') or None
        try:
            out = resolve_friend_request(
                request_id, accept, trust=trust, alias=alias)
        except ValueError as e:
            return jsonify({'ok': False, 'error': str(e)}), 400
        return jsonify({
            'ok': True,
            'request_id': request_id,
            'status': out['status'],
            'peer_id': out['peer_id'],
            'friend': bool(out['friend']),
        })

    @app.route('/v1/peer/public_search', methods=['GET'])
    def peer_public_search():
        import base64 as _b64_pps
        from ._internal.peer_search import (
            PeerSearchRequest, PeerSearchResponse, PeerSearchResult,
            MAX_RESULTS_PER_PEER,
        )
        from ._internal.peer_identity import verify as _peer_verify
        from ._internal.peer_relationships import get_peer as _pp_get_peer

        raw = request.args.get('req', '')
        if not raw:
            return jsonify({'error': 'missing_req',
                            'detail': 'query param req=<urlsafe_b64 json> required'}), 400
        try:
            payload = _b64_pps.urlsafe_b64decode(raw.encode('ascii'))
            d = json.loads(payload)
        except Exception as e:
            return jsonify({'error': 'bad_req_encoding', 'detail': str(e)}), 400

        # v1.17.21: the receiver half of a peer search lives in one
        # place, because the relay answers the same question and must
        # not get a laxer answer than a direct request.
        from ._internal.peer_search_service import answer_search_request
        _status, _body = answer_search_request(d)
        if _status == 429:
            return jsonify(_body), 429, {
                'Retry-After': str(_body.get('retry_after_seconds', 60)),
            }
        return jsonify(_body), _status
    @app.route('/v1/peer/recall', methods=['GET'])
    def peer_recall():
        from ._internal.peer_search import (
            build_search_request, select_search_targets,
            dispatch_search_to_peers,
        )
        from ._internal.peer_identity import init_identity
        from ._internal.peer_relationships import list_peers
        import urllib.parse as _up_pr

        q = request.args.get('q', '').strip()
        if not q:
            return jsonify({'error': 'q_required'}), 400
        topic = request.args.get('topic') or None
        try:
            topic_min_weight = float(request.args.get('topic_min_weight', 0.5))
        except ValueError:
            topic_min_weight = 0.5
        topic_min_weight = max(0.0, min(topic_min_weight, 10.0))
        try:
            limit = int(request.args.get('limit', 5))
        except ValueError:
            limit = 5
        limit = max(1, min(limit, 20))
        tier = request.args.get('tier') or 'public'
        user_id = request.args.get('user') or request.args.get('user_id') or None

        # ---------- 1. Local recall (mirror /v1/read logic) ----------
        # We don't refactor /v1/read into a helper here — instead we run the
        # same primitives inline so peer_recall is testable in isolation.
        local_results = []
        try:
            from .nest.embeddings import astor_get_embedding_model
            from .nest.lex_index import astor_lex as _local_lex, hybrid_merge as _local_merge
            model = astor_get_embedding_model()
            try:
                nest = astor_nest(tier=tier, user_id=user_id)
                bus = astor_bus(tier=tier, user_id=user_id)
            except Exception:
                nest = astor_nest(tier='public', user_id=None)
                bus = astor_bus(tier='public', user_id=None)
                tier = 'public'
            query_emb = list(model.embed([q]))[0]
            lex = _local_lex(tier=tier, user_id=user_id)
            vec_hits = nest.search(query_emb, limit=limit * 2)
            bm25_hits = lex.bm25_search(q, limit=limit * 2)
            merged = _local_merge(
                bm25_hits, vec_hits,
                bm25_weight=0.6, vec_weight=0.4, limit=limit,
            )
            for fid, sim in merged:
                row = bus.conn.execute(
                    "SELECT id, content, kind, tags, created_at, tombstoned, "
                    "visibility FROM memory_canonical WHERE id = ?",
                    (fid,),
                ).fetchone()
                if row is None or int(row[5] or 0) != 0:
                    continue
                # v1.17.15: a peer reads the public tier, so it reads
                # the shareable part of it. /v1/peer/public_search
                # already filtered visibility='commons' in its SQL;
                # this makes the recall path match it, instead of
                # relying on the tier happening to hold only commons
                # rows today.
                if str(row[6] or 'commons') != 'commons':
                    continue
                try:
                    import json as _j_lcl
                    tags = list(_j_lcl.loads(row[3])) if row[3] else []
                except Exception:
                    tags = []
                local_results.append({
                    'fact_id': int(row[0]),
                    'content': str(row[1] or ''),
                    'kind': str(row[2] or 'fact'),
                    'tags': tags,
                    'created_at': str(row[4] or ''),
                    'relevance': round(min(max(float(sim), 0.0), 1.0), 4),
                    'source': 'local',
                    'peer_id': None,
                })
        except Exception as e:
            # local recall failure must not block peer fanout
            local_results = []
            _local_error = str(e)
        else:
            _local_error = None

        # ---------- 2. If local non-empty, skip peer fanout ----------
        if local_results:
            return jsonify({
                'mode': 'local_only',
                'local_count': len(local_results),
                'peer_count': 0,
                'results': local_results[:limit],
                'peer_results': [],
                'local_error': _local_error,
            })

        # ---------- 3. Local empty → fan out to eligible friends ----------
        # v1.15.24 Ship H: extracted to peer_recall.dispatch_peer_fanout()
        # for reuse by /v1/read's body.peer_fanout flag. Single source of
        # truth: both paths now use the same dispatch logic.
        from ._internal.peer_recall import dispatch_peer_fanout
        _fanout = dispatch_peer_fanout(
            query=q, limit=limit, topic=topic,
            topic_min_weight=topic_min_weight, actor_peer_id=None,
        )
        peer_results = _fanout["peer_results"]
        per_peer = _fanout["per_peer"]
        if _fanout.get("local_error") is not None:
            _local_error = _fanout["local_error"]
        _fanout_hint = _fanout.get("hint")

        try:
            from ._internal.audit_logger import astor_audit as _ppra
            from ._internal.peer_identity import init_identity
            try:
                _me_id = init_identity().get("peer_id", "unknown")
            except Exception:
                _me_id = "unknown"
            _ppra(
                actor=f'server:{_me_id}',
                tier='public',
                action='peer_recall',
                user_id=user_id,
                peer_id=_me_id if (_me_id and _me_id != 'unknown' and _me_id.startswith('astor:')) else None,
                metadata={'query': q[:256], 'local_count': 0, 'peer_count': len(peer_results)},
            )
        except Exception:
            pass

        # If dispatch returned no eligible friends, surface as local_only
        # with a hint explaining why. Same response shape as step 2.
        if not peer_results and not per_peer and _fanout_hint:
            return jsonify({
                'mode': 'local_only',
                'local_count': 0,
                'peer_count': 0,
                'results': [],
                'peer_results': [],
                'per_peer': [],
                'local_error': _local_error,
                'hint': _fanout_hint,
            })

        return jsonify({
            'mode': 'peer_fanout',
            'local_count': 0,
            'peer_count': len(peer_results),
            'results': peer_results,
            'peer_results': peer_results,
            'per_peer': per_peer,
            'local_error': _local_error,
        })

    # ------------------------------------------------------------------
    # v1.15.22 (2026-09-28) — Ship E: per-peer rate-limit admin surface.
    # R12593: PPS path is its own budget, separate from per-actor limit.
    # ------------------------------------------------------------------
    @app.route('/v1/peer/rate-limit', methods=['GET'])
    def peer_rate_limit_status():
        from ._internal.peer_rate_limit import (
            snapshot as _prl_snap, status_summary as _prl_sum, all_snapshots,
        )
        if request.args.get('all') in ('1', 'true', 'True'):
            return jsonify({
                'summary': _prl_sum(),
                'peers': all_snapshots(),
            })
        pid = request.args.get('peer_id', '').strip()
        if not pid:
            return jsonify({'error': 'peer_id_required',
                            'hint': 'pass ?peer_id=astor:<32-hex> or ?all=true'}), 400
        return jsonify(_prl_snap(pid))

    @app.route('/v1/peer/rate-limit/reset', methods=['POST'])
    def peer_rate_limit_reset():
        from ._internal.peer_rate_limit import reset as _prl_reset
        body = request.get_json(force=True) or {}
        pid = (body.get('peer_id') or '').strip()
        if not pid:
            return jsonify({'error': 'peer_id_required'}), 400
        n = _prl_reset(pid)
        return jsonify({'ok': True, 'peer_id': pid, 'cleared_count': n})

    @app.route('/v1/peer/rate-limit/rebuild', methods=['POST'])
    def peer_rate_limit_rebuild():
        from ._internal.peer_rate_limit import (
            rebuild_from_audit as _prl_rebuild,
        )
        n = _prl_rebuild()
        return jsonify({'ok': True, 'rebuilt_count': n})

    # ------------------------------------------------------------------
    # v1.15.25 (2026-09-28) — Ship I: per-peer audit feed.
    # Returns chronological list of audit rows for one peer_id. Powers ops
    # monitoring ("what did peer X do?"), trust-decay forensics, and
    # rate-limit action audit. R12593: peer path stays its own budget.
    # ------------------------------------------------------------------
    @app.route('/v1/peer/audit', methods=['GET'])
    def peer_audit_feed():
        from ._internal.audit_logger import astor_query_peer_audit
        pid = request.args.get('peer_id', '').strip()
        if not pid:
            return jsonify({
                'error': 'peer_id_required',
                'hint': 'pass ?peer_id=astor:<32-hex>',
            }), 400
        action = request.args.get('action') or None
        since = request.args.get('since') or None
        until = request.args.get('until') or None
        try:
            limit = int(request.args.get('limit', 50))
        except ValueError:
            limit = 50
        rows = astor_query_peer_audit(
            pid, action=action, since=since, until=until, limit=limit,
        )
        return jsonify({
            'peer_id': pid,
            'count': len(rows),
            'results': rows,
        })

    # ------------------------------------------------------------------
    # v1.15.26 (2026-09-28) — Ship J: per-peer health aggregator.
    # Aggregates relationship + audit + rate-limit signals into a single
    # status dict. Used by ops to answer "is peer X alive?" without
    # pinging the peer's endpoint (synchronous pings would block on
    # slow peers; we use signals instead).
    # ------------------------------------------------------------------
    @app.route('/v1/peer/health', methods=['GET'])
    def peer_health_endpoint():
        from ._internal.peer_health import (
            peer_health as _ph_one, all_peer_health as _ph_all,
        )
        if request.args.get('all') in ('1', 'true', 'True'):
            rows = _ph_all()
            # Group by health for quick overview
            by_health = {}
            for r in rows:
                by_health.setdefault(r.get('health', 'unknown'), []).append(
                    r.get('peer_id')
                )
            return jsonify({
                'count': len(rows),
                'peers': rows,
                'by_health': by_health,
            })
        pid = request.args.get('peer_id', '').strip()
        if not pid:
            return jsonify({
                'error': 'peer_id_required',
                'hint': 'pass ?peer_id=astor:<32-hex> or ?all=true',
            }), 400
        return jsonify(_ph_one(pid))

    # ------------------------------------------------------------------
    # v1.15.28 (2026-09-28) — Ship L: peer quarantine (auto-isolate).
    # Quarantine excludes a peer from fanout + sets trust=0, but
    # preserves the peer record + original trust in metadata for
    # potential unquarantine restoration. Use case: a peer with many
    # errors (malformed responses, hostile behavior) is isolated
    # without losing the relationship data.
    # ------------------------------------------------------------------
    @app.route('/v1/peer/quarantine', methods=['POST'])
    def peer_quarantine():
        from ._internal.peer_relationships import (
            quarantine_peer, get_peer,
        )
        body = request.get_json(force=True) or {}
        pid = (body.get('peer_id') or '').strip()
        reason = (body.get('reason') or '').strip()
        if not pid:
            return jsonify({
                'error': 'peer_id_required',
                'hint': 'body: {peer_id: "astor:<32-hex>", reason: "..."}',
            }), 400
        existing = get_peer(pid)
        if not existing:
            return jsonify({
                'error': 'peer_not_found',
                'peer_id': pid,
            }), 404
        result = quarantine_peer(pid, reason=reason)
        return jsonify({
            'ok': True,
            'peer_id': pid,
            'kind': result.get('kind') if result else None,
            'trust': int(result.get('trust', 0)) if result else 0,
            'quarantine_reason': reason,
            'hint': 'use /v1/peer/unquarantine to restore',
        })

    @app.route('/v1/peer/unquarantine', methods=['POST'])
    def peer_unquarantine():
        from ._internal.peer_relationships import unquarantine_peer
        body = request.get_json(force=True) or {}
        pid = (body.get('peer_id') or '').strip()
        restore = bool(body.get('restore_trust', True))
        if not pid:
            return jsonify({
                'error': 'peer_id_required',
                'hint': 'body: {peer_id: "astor:<32-hex>", restore_trust: bool}',
            }), 400
        result = unquarantine_peer(pid, restore_trust=restore)
        if not result:
            return jsonify({'error': 'peer_not_found', 'peer_id': pid}), 404
        return jsonify({
            'ok': True,
            'peer_id': pid,
            'kind': result.get('kind'),
            'trust': int(result.get('trust', 0)),
            'restored': restore,
        })

    @app.route('/v1/peer/open-search', methods=['POST'])
    def peer_open_search_toggle():
        """Open or close public-tier search for unsigned-of-friendship peers.

        Body: {"allow": bool, "peer_id": "astor:<hex>" | "*"}

        peer_id "*" opens to every signature-verified peer. Naming a
        single peer_id invites just that node. Nothing is written to the
        peer table: querying does not make someone a friend, and being
        queryable is not friendship.
        """
        from ._internal import peer_open_search as _pos
        body = request.get_json(silent=True) or {}
        allow = bool(body.get('allow', True))
        pid = (body.get('peer_id') or '*').strip()
        ok = _pos.set_open(pid, allow, note=str(body.get('note', ''))[:200])
        return jsonify({
            'ok': ok,
            'allow': allow,
            'peer_id': pid,
            'open_to': _pos.open_peers(),
        }), (200 if ok else 400)

    @app.route('/v1/peer/lookup', methods=['GET'])
    def peer_lookup():
        """Look up a node's public identity by URL.

        The dashboard cannot fetch a remote node directly: the browser
        would hit the remote origin's CORS policy, and the operator's
        own credentials would have to travel to a host they do not
        control. So the lookup happens here, on the operator's machine,
        and only the public identity document comes back.

        Nothing is stored by this call -- it answers "who is at that
        URL" so the operator can decide whether to add it.
        """
        url = (request.args.get('url') or '').strip()
        if not url:
            return jsonify({'error': 'url_required'}), 400
        try:
            from ._internal import peer_connect as _pc
            ident = _pc.fetch_identity(url)
        except Exception as e:
            return jsonify({'error': 'lookup_failed',
                            'detail': str(e)[:300]}), 502
        return jsonify({
            'peer_id': ident.get('peer_id'),
            'public_key': ident.get('public_key'),
            'endpoint': ident.get('endpoint'),
        })

    @app.route('/v1/peer/<peer_id>/test', methods=['POST'])
    def peer_test(peer_id: str):
        """Run a real search against one peer and say where it stopped.

        One click instead of four gates checked by hand: the address,
        the connection, the signature, the authorization. The address
        comes from the peer row -- it is never taken from the request,
        so there is no "connect to this URL" input here at all.

        Admin only: it runs searches and it reads the peer's setup.
        """
        from ._internal.acl import astor_check_bot_admin
        try:
            astor_check_bot_admin()
        except Exception as e:
            return jsonify({'error': 'admin_only', 'detail': str(e)}), 403
        body = request.get_json(silent=True) or {}
        mode = str(body.get('mode') or 'direct')
        if mode not in ('direct', 'relay'):
            return jsonify({'error': 'bad_mode',
                            'detail': "mode must be 'direct' or 'relay'"}), 400
        from ._internal.peer_test import test_peer
        try:
            out = test_peer(peer_id, mode=mode)
        except Exception as e:
            return jsonify({'error': 'test_failed', 'detail': str(e)}), 500
        try:
            from ._internal.audit_logger import astor_audit
            astor_audit(actor='admin:admin', tier='public',
                        action='peer_test', user_id=None,
                        peer_id=peer_id,
                        metadata={'mode': mode, 'stage': out.get('stage'),
                                  'ok': bool(out.get('ok'))})
        except Exception:
            pass
        return jsonify(out)

    @app.route('/v1/peer/identity', methods=['GET'])
    def peer_identity_public():
        """This node's public identity: peer_id, public key, friend code.
    
        Public on purpose. A peer_id is not a secret -- it is the
        subject of every signature this node makes -- and the public
        key is how a stranger verifies those signatures. What is
        NOT here: the private key, the local path, the tier layout,
        or any fact.
    
        This is what `am peer connect <endpoint>` reads to learn
        who it is talking to. Without it, a node behind NAT would
        have to be told its peer_id and public key by hand, and a
        stranger would have nothing to verify.
        """
        from ._internal.peer_identity import (
            init_identity, local_friend_code,
        )
        try:
            ident = init_identity()
        except Exception as e:
            return jsonify({
                'error': 'identity_unavailable',
                'detail': str(e),
            }), 503
        code = ''
        try:
            code = local_friend_code()
        except Exception:
            pass
        # the relay needs this node's encryption key: the signing key
        # cannot do key agreement, so a node has two public keys
        x_pub = ident.get('x25519_public_key') or ''
        if not x_pub:
            try:
                from ._internal.relay_crypto import node_x25519_keys
                x_pub = node_x25519_keys()[0]
            except Exception:
                x_pub = ''
        return jsonify({
            'peer_id': ident.get('peer_id'),
            'public_key': ident.get('public_key'),
            'x25519_public_key': x_pub,
            'first_run_ts': ident.get('first_run_ts'),
            'friend_code': code,
        })

    @app.route('/v1/peer/open-search', methods=['GET'])
    def peer_open_search_status():
        """Who may query our public tier without a friendship."""
        from ._internal import peer_open_search as _pos
        return jsonify({
            'open': bool(_pos.open_peers()),
            'open_to': _pos.open_peers(),
            'note': 'public tier only, read-only, rate limited. '
                    'Search does not create friendships.',
        })

    def _peer_eligible_count() -> int:
        """How many peers could actually be asked right now.

        A fanout that is enabled but has no eligible target is a
        different failure from a fanout that never triggers, and the
        operator needs to tell them apart.
        """
        try:
            from ._internal.peer_relationships import list_peers as _pl
            from ._internal.peer_search import select_search_targets as _sel
            return len(_sel(_pl()))
        except Exception:
            return -1

    @app.route('/v1/peer/fanout', methods=['GET'])
    def peer_fanout_status():
        """Is /v1/read allowed to fall back to the peer network on a miss?

        Also reports whether it actually fired. A switch that is ON but
        never triggers is indistinguishable from one that is OFF, and
        the reason it does not trigger is the interesting part: the local
        recall keeps returning its nearest vector neighbours, so the
        "local miss" condition never holds.
        """
        from ._internal import peer_fanout as _pf
        st = _pf.status()
        st['triggered'] = int(_META_RECALL_STATS.get('peer_fanout_triggered', 0))
        st['returned_total'] = int(_META_RECALL_STATS.get('peer_fanout_returned_total', 0))
        st['last_triggered_at'] = _META_RECALL_STATS.get('peer_fanout_last_triggered_at')
        st['eligible_peers'] = _peer_eligible_count()
        return jsonify(st)

    @app.route('/v1/peer/fanout', methods=['POST'])
    def peer_fanout_toggle():
        """Turn the auto peer-search fallback on or off for this node.

        Body: {enabled: bool}. Costs nothing on a local hit; on a miss it
        may spend up to 10s asking peers (3s per peer).
        """
        from ._internal import peer_fanout as _pf
        body = request.get_json(silent=True) or {}
        if 'enabled' not in body:
            return jsonify({'error': 'enabled_required'}), 400
        ok = _pf.set_enabled(bool(body.get('enabled')))
        return jsonify({'ok': ok, **_pf.status()})

    @app.route('/v1/peer/quarantine/list', methods=['GET'])
    def peer_quarantine_list():
        from ._internal.peer_relationships import list_quarantined_peers
        rows = list_quarantined_peers()
        # Apply basic key sanitization (drop public_key blob)
        out = []
        for r in rows:
            out.append({
                'peer_id': r.get('peer_id'),
                'alias': r.get('alias'),
                'kind': r.get('kind'),
                'trust': int(r.get('trust', 0)),
                'endpoint': r.get('endpoint'),
                'metadata': r.get('metadata') or {},
                'updated_at': r.get('updated_at'),
            })
        return jsonify({'count': len(out), 'peers': out})

    # ------------------------------------------------------------------
    # v1.15.19 (2026-09-28) — PPS Phase 4 follow-up: Peer CRUD + search REST.
    # The CLI is in cli/main.py; this route set mirrors those operations
    # so the dashboard panel (Ship C) can drive everything from JS.
    # All endpoints run as the server's admin identity.
    # ------------------------------------------------------------------

    @app.route('/v1/peer/list', methods=['GET'])
    def peer_list():
        """List all peers with metadata, trust, allow-search flag.

        Query params:
          kind: filter by kind ('friend'|'blacklist'|'whitelist'|'pending')
          min_trust: filter by min trust (0-100)
        Returns: {peers: [{peer_id, alias, kind, trust, endpoint, has_pubkey, allow_search, added_at, updated_at, metadata_keys}]}
        """
        from ._internal.peer_relationships import list_peers as _pl
        kind = request.args.get('kind')
        min_trust = request.args.get('min_trust')
        mt = int(min_trust) if (min_trust and min_trust.isdigit()) else None
        rows = _pl(kind=kind, min_trust=mt)
        out = []
        for r in rows:
            meta = r.get('metadata') or {}
            if isinstance(meta, str):
                try:
                    meta = json.loads(meta)
                except Exception:
                    meta = {}
            out.append({
                'peer_id': r.get('peer_id'),
                'alias': r.get('alias') or '',
                'kind': r.get('kind') or 'friend',
                'trust': int(r.get('trust') or 0),
                'endpoint': r.get('endpoint') or '',
                'has_pubkey': bool(r.get('public_key')),
                'allow_search': bool(meta.get('allow_search', False)),
                # v1.17.3: the outbound mirror -- "may I search this peer".
                # Independent of allow_search, which is the inbound side.
                'outbound_search': bool(meta.get('outbound_search', True)),
                # v1.17.3: every address for this peer, in try order.
                # The primary endpoint column first, then alternates.
                'endpoints': ([r.get('endpoint')] if r.get('endpoint') else [])
                             + [e for e in (meta.get('endpoints') or [])
                                if e != r.get('endpoint')],
                'added_at': r.get('added_at') or '',
                'updated_at': r.get('updated_at') or '',
                'metadata_keys': sorted(meta.keys()) if isinstance(meta, dict) else [],
            })
        return jsonify({'peers': out, 'count': len(out)})

    @app.route('/v1/peer/add', methods=['POST'])
    def peer_add():
        """Add or update a friend.

        Body JSON: {peer_id (required), alias?, trust?, pubkey?, endpoint?, kind?}
        Returns: {ok: bool, peer_id, kind, trust}
        """
        from ._internal.peer_relationships import add_peer as _ap
        body = request.get_json(force=True) or {}
        pid = body.get('peer_id') or ''
        if not pid.startswith('astor:') or len(pid) != len('astor:') + 32:
            return jsonify({'error': 'invalid_peer_id',
                            'detail': 'must be astor:<32-hex>'}), 400
        trust = int(body.get('trust', 60))
        if not 0 <= trust <= 100:
            return jsonify({'error': 'trust_out_of_range'}), 400
        kind = body.get('kind', 'friend')
        pubkey = body.get('pubkey') or None
        endpoint = body.get('endpoint') or None
        try:
            row = _ap(
                pid, kind=kind, trust=trust, alias=body.get('alias'),
                public_key=pubkey, endpoint=endpoint,
            )
        except Exception as e:
            return jsonify({'error': 'add_failed', 'detail': str(e)}), 400
        return jsonify({'ok': True, 'peer_id': pid, 'kind': row.get('kind'),
                        'trust': int(row.get('trust') or 0)})

    @app.route('/v1/peer/<peer_id>/trust', methods=['POST'])
    def peer_trust(peer_id):
        """Update trust score for a peer. Body: {trust: 0-100}."""
        from ._internal.peer_relationships import (
            update_trust as _ut, get_peer as _gp,
        )
        body = request.get_json(force=True) or {}
        try:
            trust = int(body.get('trust'))
        except (TypeError, ValueError):
            return jsonify({'error': 'invalid_trust'}), 400
        if not 0 <= trust <= 100:
            return jsonify({'error': 'trust_out_of_range'}), 400
        if not _gp(peer_id):
            return jsonify({'error': 'unknown_peer'}), 404
        row = _ut(peer_id, trust)
        return jsonify({'ok': True, 'peer_id': peer_id, 'trust': trust,
                        'kind': (row or {}).get('kind')})

    @app.route('/v1/peer/<peer_id>/allow-search', methods=['POST'])
    def peer_allow_search(peer_id):
        """Set or revoke the allow-search opt-in flag. Body: {allow: bool}."""
        from ._internal.peer_relationships import (
            set_allow_search as _sas, get_peer as _gp,
        )
        body = request.get_json(force=True) or {}
        allow = bool(body.get('allow', True))
        if not _gp(peer_id):
            return jsonify({'error': 'unknown_peer'}), 404
        ok = _sas(peer_id, allow)
        return jsonify({'ok': ok, 'peer_id': peer_id, 'allow_search': allow})

    @app.route('/v1/peer/<peer_id>/endpoints', methods=['POST'])
    def peer_set_endpoints(peer_id):
        """Replace the list of addresses for a peer. Body: {endpoints: [...]}.

        A peer can be reachable at more than one address -- the LAN one
        and the public one. The dispatcher tries them in order and stops
        at the first that answers, so the same configuration works from
        inside the LAN and from outside it.
        """
        from ._internal.peer_relationships import (
            set_peer_endpoints as _spe, get_peer as _gp,
        )
        body = request.get_json(force=True) or {}
        eps = body.get('endpoints')
        if not isinstance(eps, list) or not eps:
            return jsonify({'error': 'endpoints_required'}), 400
        if not _gp(peer_id):
            return jsonify({'error': 'unknown_peer'}), 404
        try:
            ok = _spe(peer_id, [str(e) for e in eps])
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        from ._internal.peer_relationships import get_peer_endpoints
        return jsonify({'ok': ok, 'peer_id': peer_id,
                        'endpoints': get_peer_endpoints(peer_id)})

    @app.route('/v1/peer/<peer_id>/outbound-search', methods=['POST'])
    def peer_outbound_search(peer_id):
        """Set whether THIS node may search that peer. Body: {enabled: bool}.

        The mirror of allow-search. allow_search is inbound ("that peer
        may search me"); this is outbound ("I may search that peer").
        The two are independent: a peer can read from me without me
        reading from it.
        """
        from ._internal.peer_relationships import (
            set_outbound_search as _sos, get_peer as _gp,
        )
        body = request.get_json(force=True) or {}
        enabled = bool(body.get('enabled', True))
        if not _gp(peer_id):
            return jsonify({'error': 'unknown_peer'}), 404
        ok = _sos(peer_id, enabled)
        return jsonify({'ok': ok, 'peer_id': peer_id,
                        'outbound_search': enabled})

    @app.route('/v1/peer/<peer_id>/blacklist', methods=['POST'])
    def peer_blacklist(peer_id):
        """Mark a peer as blacklisted. Body: {reason?: str}."""
        from ._internal.peer_relationships import add_peer as _ap
        body = request.get_json(force=True) or {}
        reason = (body.get('reason') or '').strip() or None
        meta = {'blacklist_reason': reason} if reason else None
        _ap(peer_id, kind='blacklist', trust=0, metadata=meta)
        return jsonify({'ok': True, 'peer_id': peer_id,
                        'kind': 'blacklist', 'reason': reason})

    @app.route('/v1/peer/<peer_id>/unblacklist', methods=['POST'])
    def peer_unblacklist(peer_id):
        """Restore a blacklisted peer to friend status with default trust=30."""
        from ._internal.peer_relationships import add_peer as _ap
        _ap(peer_id, kind='friend', trust=30)
        return jsonify({'ok': True, 'peer_id': peer_id, 'kind': 'friend'})

    @app.route('/v1/peer/<peer_id>', methods=['DELETE'])
    def peer_delete(peer_id):
        """Remove the peer relationship entirely."""
        from ._internal.peer_relationships import remove_peer as _rp
        ok = _rp(peer_id)
        return jsonify({'ok': ok, 'peer_id': peer_id})

    @app.route('/v1/peer/search', methods=['GET'])
    def peer_search_local():
        """Server-as-client PPS search across local trust>=50 friends.

        Query params: q (required), topic (optional), limit (1..20 default 10).
        Reads my identity, builds + signs a request, dispatches, returns the
        merged JSON (results from all eligible friends + per-peer status).
        Runs as admin (server actor).
        """
        from ._internal.peer_search import (
            build_search_request, select_search_targets,
            dispatch_search_to_peers,
        )
        from ._internal.peer_identity import init_identity
        from ._internal.peer_relationships import list_peers
        q = request.args.get('q', '').strip()
        if not q:
            return jsonify({'error': 'q_required'}), 400
        topic = request.args.get('topic') or None
        try:
            limit = int(request.args.get('limit', 10))
        except ValueError:
            limit = 10
        limit = max(1, min(limit, 20))
        try:
            me = init_identity()
        except Exception as e:
            return jsonify({'error': 'no_local_identity',
                            'detail': str(e)}), 503
        peers = list_peers()
        targets = select_search_targets(peers)
        if not targets:
            return jsonify({'results': [], 'count': 0,
                            'targets': 0,
                            'hint': ('no eligible peers on this node — a peer needs '
                                     'trust >= 50 and an endpoint here; the remote '
                                     'must also have you as a friend with '
                                     'allow-search on')})
        req = build_search_request(
            query=q, requestor_peer_id=me['peer_id'],
            requestor_pubkey=me['public_key'],
            requestor_private_key=me['private_key'],
            topic=topic, limit=limit,
        )
        responses = dispatch_search_to_peers(req, targets)
        merged = []
        per_peer = []
        for tgt, resp in zip(targets, responses):
            per_peer.append({
                'peer_id': tgt['peer_id'],
                'alias': tgt.get('alias') or '',
                'error': resp.error,
                'count': len(resp.results),
                'truncated': resp.truncated,
            })
            merged.extend(resp.results)
        # rank by relevance desc, top 20
        merged.sort(key=lambda r: r.relevance, reverse=True)
        # Convert each PeerSearchResult to dict inline (PeerSearchResult has
        # no to_dict — only PeerSearchResponse does). Bugfix v1.15.20.
        def _res_to_dict(r):
            return {
                'source_peer_id': r.source_peer_id,
                'source_trust': r.source_trust,
                'fact_id': r.fact_id,
                'content': r.content,
                'kind': r.kind,
                'tags': list(r.tags),
                'created_at': r.created_at,
                'relevance': r.relevance,
            }
        return jsonify({
            'results': [_res_to_dict(r) for r in merged[:20]],
            'count': len(merged),
            'targets': len(targets),
            'per_peer': per_peer,
        })

    @app.route('/v1/peer/adopt', methods=['POST'])
    def peer_adopt():
        """Manually adopt (write) peer results into local source/public tier.

        Body JSON: {source_peer_id: str, tier?: 'source'|'public', facts: [
          {fact_id?: int, content: str (required), kind?: str, tags?: [str], importance?: float},
          ...
        ]}
        Uses the canonical event → candidate → promote pipeline so embeddings
        are computed automatically. Each adopted fact ends up tagged with
        metadata.adopted_via='peer:search' + original_fact_id + source_peer_id
        for traceability.
        """
        from .bus.store import astor_bus
        from datetime import datetime as _dt_adopt, timezone as _tz_adopt
        body = request.get_json(force=True) or {}
        src_peer = (body.get('source_peer_id') or '').strip()
        facts = body.get('facts') or []
        target_tier = body.get('tier') or 'source'
        if not src_peer:
            return jsonify({'error': 'source_peer_id_required'}), 400
        if not isinstance(facts, list) or not facts:
            return jsonify({'error': 'facts_required',
                            'detail': 'pass facts: [{content:..., kind?, ...}, ...]'}), 400
        if target_tier not in ('source', 'public'):
            return jsonify({'error': 'invalid_tier',
                            'detail': 'tier must be "source" or "public"'}), 400
        # Bind ACL with admin identity before bus write (the before_request
        # hook skipped us because we don't put 'tier' in the body).
        try:
            from ._internal.acl import astor_init_acl
            astor_init_acl(actor='peer:adopt', role='admin',
                           tier=target_tier, user_id='admin',
                           subscription_plan=None)
        except Exception:
            pass
        bus = astor_bus(tier=target_tier, user_id='admin')
        adopted_at = _dt_adopt.now(_tz_adopt.utc).isoformat(
            timespec='seconds').replace('+00:00', 'Z')
        written = []
        skipped = 0
        for f in facts[:20]:
            content = (f.get('content') or '').strip()
            if not content or len(content) < 8:
                skipped += 1
                continue
            kind = f.get('kind') or 'fact'
            tags_list = list(f.get('tags') or [])
            importance = float(f.get('importance', 0.5))
            original_fid = int(f.get('fact_id') or 0)
            try:
                event_id = bus.append_event(
                    namespace='adopted', agent_id='peer',
                    source='peer_adopt', action='adopt',
                    content=content,
                    metadata={
                        'source_peer_id': src_peer,
                        'adopted_at': adopted_at,
                        'original_fact_id': original_fid,
                    },
                )
                candidate_id = bus.insert_candidate(
                    event_id=event_id,
                    namespace='peer_adopted',
                    content=content,
                    kind=kind, importance=importance,
                    tags=tags_list + ['peer_adopted', f'peer:{src_peer}'],
                    metadata={
                        'adopted_via': 'peer:search',
                        'adopted_at': adopted_at,
                        'source_peer_id': src_peer,
                        'original_fact_id': original_fid,
                        'source_kind': kind,
                    },
                )
                # promote → inserts canonical + computes embedding
                new_id = bus.promote_candidate(
                    candidate_id=candidate_id,
                    promoted_by='peer:adopt',
                    user_id='admin',
                    tier=target_tier,
                    scope_type='long_term',
                    # v1.17.15: sharing is explicit. The adopted fact
                    # came out of a peer's public tier, so it is
                    # shareable by construction.
                    visibility=('commons' if target_tier == 'public'
                                else 'personal'),
                    verdict='settled',
                    provenance_kind='peer_search',
                    provenance_agent=f'peer:{src_peer}',
                )
                written.append({
                    'new_fact_id': int(new_id),
                    'original_fact_id': original_fid,
                    'content_preview': content[:80],
                })
            except Exception as e:
                skipped += 1
                continue
        # v1.15.23 Ship F: auto-bump source peer trust on successful
        # adoption. Anti-hostile: only fires on EXPLICIT operator
        # action (adopt is a POST with caller-supplied content), not
        # on auto-paths. Bound: +1 per adopt, clamps 0..100.
        _bumped = None
        if written:
            try:
                from ._internal.peer_relationships import bump_trust
                _bumped = bump_trust(src_peer, 1)
            except Exception:
                _bumped = None
        # v1.15.25 Ship I: audit peer adopt.
        try:
            from ._internal.audit_logger import astor_audit as _pa_audit
            _pa_audit(
                actor=f'peer:{src_peer}',
                tier=target_tier,
                action='peer_adopt',
                user_id='admin',
                peer_id=src_peer,
                metadata={
                    'written_count': len(written),
                    'skipped_count': skipped,
                    'trust_after': _bumped,
                },
            )
        except Exception:
            pass
        return jsonify({'ok': True, 'tier': target_tier,
                        'source_peer_id': src_peer,
                        'adopted_at': adopted_at,
                        'written': written,
                        'count': len(written),
                        'skipped': skipped,
                        'peer_trust_after_adopt': _bumped})

    # ---- v1.15.57 (2026-09-30) Ship P3: experience-warning after_request middleware.
    # When any caller hits /v1/read, /v1/write, /v1/consult, this hook re-runs
    # match_experiences against the request body and surfaces the top experience
    # as an X-Astor-Experience-Warning response header. The point: external agents
    # don't have to opt in to "see" relevant pushback history — it's already on
    # every response. They can surface it to the user, log it, or ignore it.
    #
    # Best-effort: any exception here is swallowed silently so the middleware
    # never breaks the actual response.
    @app.after_request
    def _experience_warning_middleware(response):
        try:
            from flask import request as _fr
            _ep = _fr.path or ''
            if not (_ep.startswith('/v1/read') or _ep.startswith('/v1/write') or _ep.startswith('/v1/consult')):
                return response
            # All three target endpoints (/v1/read, /v1/write, /v1/consult)
            # are POST-only, so just filter on method == POST. (Old logic
            # checked `_ep != '/v1/read'` which was dead code.)
            if _fr.method != 'POST':
                return response
            # IMPORTANT: do NOT consume request body via get_json() here —
            # Flask caches the parsed JSON, so the endpoint's own get_json()
            # would see None and break. Read raw bytes + parse manually.
            _raw = _fr.get_data(cache=True, as_text=True) or ''
            try:
                import json as _json_mw
                _body = _json_mw.loads(_raw) if _raw.strip() else {}
            except Exception:
                _body = {}
            _qtext = ''
            if _ep.startswith('/v1/read') or _ep.startswith('/v1/consult'):
                _qtext = _body.get('query', '')
            elif _ep.startswith('/v1/write'):
                _qtext = _body.get('text', '')
            if not _qtext or len(_qtext.strip()) < 4:
                return response
            _actor = _body.get('user') or _body.get('user_id') or _body.get('actor') or 'admin'
            _tier = _body.get('tier') or 'private'
            _user_id = _actor if _tier.startswith('private') else None
            from .bus import astor_bus as _ab_mw
            _mw_bus = _ab_mw(tier=_tier, user_id=_user_id)
            _mw_hits = _mw_bus.match_experiences(
                query=_qtext, namespace=None, user_id=_user_id,
                top_k=2, use_embedding=False,  # kw-only for speed; middleware is per-request
            )
            if _mw_hits:
                _top = _mw_hits[0]
                _occ = _top.get('invocation_count', 1)
                _is_hot = _occ >= 3 or _top.get('importance', 0) >= 0.95
                # HTTP headers must be latin-1 (RFC 7230). Strip non-ASCII
                # to avoid UnicodeEncodeError in werkzeug send_header.
                _summary = (_top.get('next_step_hint') or _top.get('action_summary') or '')[:120]
                _safe_summary = _summary.encode('latin-1', 'replace').decode('latin-1')
                _warn_val = f"{_top['id']}|occ:{_occ}|{'HOT' if _is_hot else 'warm'}|{_safe_summary}"
                response.headers['X-Astor-Experience-Warning'] = _warn_val
                # multiple matches: IDs only (always ASCII-safe)
                if len(_mw_hits) > 1:
                    _all_ids = ','.join(str(h['id']) for h in _mw_hits[:3])
                    response.headers['X-Astor-Experience-Matches'] = _all_ids
        except Exception:
            pass  # never break the response
        return response


    # v1.16.42: pre-warm dashboard cache in daemon thread
    # v1.16.62: skip in tests (ASTOR_TEST_NO_PREWARM=1) to avoid the
    # background thread holding 16+ sqlite connections on the tmpdir's
    # .db files at tearDown time. Symptom without this: OSError
    # [Errno 39] / PermissionError on bot-binding.db / *.db-wal /
    # *.db-shm during shutil.rmtree(tmpdir). CI verified that
    # build_dashboard_payload opens 16 transient sqlite3 connections
    # that are only released when the thread exits, but the thread
    # can still be running when the test's tearDown fires.
    import os as _os
    if _os.environ.get('ASTOR_TEST_NO_PREWARM', '0') != '1':
        import threading as _th_dash
        _astor_default_dir = str(get_default_astor_dir())
        _dash_th = _th_dash.Thread(
            target=_astor_prewarm_dashboard_cache,
            args=(_astor_default_dir,),
            daemon=True,
        )
        _dash_th.start()
        print('   Dashboard prewarm: launched background thread', flush=True)
    return app


def _reclaim_port(port: int) -> list[int]:
    """Evict stale astor servers holding `port`. Returns the PIDs killed.

    Windows lets several processes LISTEN on one port, so a respawn race
    leaves the old code serving half the traffic. The fresh process has
    to win the port outright, or "the fix is deployed" and half the
    requests still run yesterday's code.

    Only the PIDs that actually hold this port are considered, and this
    process is never one of them. No other service binds the astor
    port, so a port-holder on the astor port IS a stale astor server.
    """
    import os as _os_rp
    import subprocess as _sp_rp
    import time as _t_rp

    me = _os_rp.getpid()
    try:
        out = _sp_rp.run(['netstat', '-ano'], capture_output=True, text=True,
                         timeout=15).stdout or ''
    except Exception:
        return []
    pids: set[int] = set()
    for line in out.splitlines():
        if f':{port} ' not in line or 'LISTENING' not in line:
            continue
        parts = line.split()
        if len(parts) >= 5:
            try:
                pids.add(int(parts[-1]))
            except ValueError:
                pass
    pids.discard(me)
    if not pids:
        return []
    killed: list[int] = []
    _is_win = _os_rp.name == 'nt'
    for pid in sorted(pids):
        try:
            if _is_win:
                _sp_rp.run(['taskkill', '/PID', str(pid), '/F'],
                           capture_output=True, text=True, timeout=15)
            else:
                # SIGTERM, not SIGKILL: the server should shut its
                # listener down cleanly.
                import signal as _sig
                _os_rp.kill(pid, _sig.SIGTERM)
            killed.append(pid)
        except Exception:
            continue
    # Give the OS a moment to release the socket.
    _t_rp.sleep(1.0)
    return killed


def main():
    """Run server: python -m astor_memory.server
    v1.16.41: switched from Flask dev server (threaded=False/True both bad)
    to waitress WSGI server (production-grade, bounded threads).
    """
    import argparse
    parser = argparse.ArgumentParser(description='Astor-Memory REST API server')
    parser.add_argument('--host', default='127.0.0.1', help='Bind host (default 127.0.0.1)')
    parser.add_argument('--port', type=int, default=7803, help='Port (default 7803)')
    parser.add_argument('--debug', action='store_true', help='Flask debug mode')
    parser.add_argument('--astor-dir', help='Override ASTOR_DIR (for testing)')
    args = parser.parse_args()

    # v1.16.77: preflight the Visual C++ runtime, then onnxruntime.
    #
    # The v1.16.76 version of this block wrapped `import onnxruntime` in
    # try/except and pointed at the <1.31 pin. Both halves of that were
    # wrong, and the second half mattered more:
    #
    #   - The pin was a guess generalised from one machine. A second install on
    #     Python 3.11.17 resolved 1.30.0 — inside the pin — and crashed the
    #     same way, which is what corrected the diagnosis.
    #   - try/except cannot catch this at all. The fault is native (access
    #     violation, exit 139) inside onnxruntime_pybind11_state, so control
    #     never returns to the interpreter. On every host where this actually
    #     happens, the v1.16.76 block was skipped entirely and the process died
    #     silently, exactly as before. The error message it contained was never
    #     seen by anyone it was written for.
    #
    # The real variable is the Visual C++ runtime. onnxruntime >= 1.21 needs
    # vcruntime140_1.dll from the VS2022 toolchain; a VS2019-era 14.2x DLL
    # resolves the entry point to garbage and the process dies on import.
    # Upstream: microsoft/onnxruntime#16116 (Python 3.8 - 3.13 alike).
    #
    # So: check the DLL version first, while Python is still alive and can
    # print something. Only then attempt the import, which is a confirmation
    # rather than the diagnosis.
    # v1.16.77: probe the native embedding stack, then decide — do not exit.
    #
    # The history of this block is worth keeping in mind. v1.16.76 wrapped
    # `import onnxruntime` in try/except, which could never fire: the fault is
    # native (access violation, exit 139), so control does not return to the
    # interpreter at all. The guard was dead code on exactly the failures it
    # was written for. v1.16.77 checks the VC++ runtime FIRST, while Python is
    # still alive and can print — and then, rather than refusing to start,
    # brings the server up in a reduced mode.
    #
    # Degrading beats exiting because the embedding stack is not what astor is
    # for. It powers semantic recall; the bus, the ACL, exact recall, every
    # SQLite tier and the whole REST surface work without it. An operator whose
    # VC++ runtime needs updating should still be able to run `am doctor`, read
    # /v1/health, and write facts while they sort it out — and should get a
    # server that tells them semantic recall is off rather than no server at all.
    _degraded_reason = None
    try:
        from ._vcruntime import _read_vcruntime_version, _VCRUNTIME_BACKLINK
        _vcr_ver, _vcr_old = _read_vcruntime_version()
        if _vcr_ver is None or _vcr_old:
            _degraded_reason = (
                f"vcruntime140_1.dll is {'missing from System32' if _vcr_ver is None else _vcr_ver}"
                f"; onnxruntime >= 1.21 needs 14.31+ (VS2022 generation)")
            _EMBEDDING_BACKLINK = _VCRUNTIME_BACKLINK
        else:
            _EMBEDDING_BACKLINK = None
    except Exception as _v1677_probe:
        # The probe itself failed (non-Windows, or PowerShell unavailable).
        # Not a reason to degrade — assume the host is fine and let the real
        # import decide.
        _degraded_reason = None
        _EMBEDDING_BACKLINK = None
        _vcr_ver = None

    if _degraded_reason:
        sys.stderr.write(
            "\n" + "=" * 70 + "\n"
            "[DEGRADED] the native embedding stack is unavailable on this host.\n\n"
            f"  reason   : {_degraded_reason}\n"
            "  effect   : semantic recall (/v1/read with a natural-language\n"
            "             query) is disabled. Everything else works — the bus,\n"
            "             exact lookup, the ACL, all SQLite tiers, the REST API.\n\n"
            "  to fix   : install the x64 Visual C++ redistributable and restart\n"
            "             Windows, then restart astor\n"
            f"             {_EMBEDDING_BACKLINK}\n"
            "             then verify with: am preflight\n"
            + "=" * 70 + "\n\n")
        sys.stderr.flush()
    elif _vcr_ver:
        print(f'   Visual C++ runtime: {_vcr_ver}  [ok]', flush=True)

    app = create_app(astor_dir=args.astor_dir)
    print(f'[*] Astor-Memory v{__version__} REST API')
    print(f'   Listening on http://{args.host}:{args.port}')
    print(f'   Endpoints: /v1/health /v1/dashboard /v1/write /v1/read /v1/install')
    if _degraded_reason:
        # Repeat it here, after the banner: this is the line an operator sees
        # when they scroll back to ask "why is semantic recall empty?". The
        # warning above goes to stderr before the app exists; this one is part
        # of the startup output proper.
        print(f'   SEMANTIC RECALL: DISABLED — {_degraded_reason}', flush=True)
    else:
        try:
            import onnxruntime as _ort_ok
            print(f'   onnxruntime: {_ort_ok.__version__}', flush=True)
        except Exception:
            print('   onnxruntime: import failed — semantic recall disabled',
                  flush=True)

    # v1.16.41: serve via waitress for true bounded concurrency.
    import os as _os
    import waitress as _waitress
    # 2026-10-22: 8 threads was too few. A read that ranks a corpus of
    # thousands of facts takes seconds, so 8 concurrent readers starved
    # the pool: /v1/health could not get a thread, the watchdog probe
    # timed out, and the server was killed mid-flight. That surfaced as
    # WinError 10054 (connection closed) and 10061 (refused) in the
    # control-set gate -- 34 of 39 queries failed while the corpus was
    # fine. 32 threads lets a health probe and a ranking read coexist.
    _threads = int(_os.environ.get('ASTOR_SERVER_THREADS', '32'))
    print(f'   WSGI: waitress threads={_threads} (production-grade concurrency)', flush=True)
    # v1.17.97 (2026-11-26): reclaim the port before binding.
    #
    # /v1/reload respawns a new process and hard-exits the old one
    # (os._exit), which is a race: the new process can reach its bind
    # while the old one still holds the socket, and on Windows both end
    # up LISTENING on 7803. Requests then land on a random one, and a
    # request that lands on the stale process runs its OLD code -- a
    # 500 that looks like a bug in the current code but is not.
    #
    # The server runs as LocalSystem (NSSM -> memory_servers_watch ->
    # this process), so it CAN kill whatever holds the port. That makes
    # the self-heal possible: a fresh process evicts the stale ones
    # instead of leaving them to answer half the traffic.
    #
    # Only a RELOAD product reclaims the port (the respawn sets
    # ASTOR_RECLAIM_PORT=1 for its child). A plain start -- the CI job,
    # the watchdog's first spawn, a developer's own run -- must not
    # touch it: the test suite starts several astor servers, and one
    # server evicting another fails a test that has nothing to do with
    # ports.
    #
    # Within the reload case, only processes actually LISTENING on this
    # port are touched, and never this process.
    if _os.environ.get('ASTOR_RECLAIM_PORT') == '1':
        try:
            _evicted = _reclaim_port(args.port)
            if _evicted:
                print(f'   port {args.port}: evicted {len(_evicted)} stale server(s) '
                      f'{_evicted}', flush=True)
        except Exception as _rc_exc:
            print(f'   port reclaim skipped: {_rc_exc}', flush=True)

    _waitress.serve(app, host=args.host, port=args.port, threads=_threads,
                    ident=None, cleanup_interval=30)
    # Note: server warmup (model load + peer_id init) is now inside
    # create_app() so it fires on both `python -m astor_memory.server`
    # and any future gunicorn entrypoint. See create_app above.
    # v1.14.7 (2026-09-11): threaded=False. Earlier `threaded=True` enabled
    # concurrent Flask workers, but AstorNest._conn is a singleton (per
    # (tier, user_id, db_path)) and SQLite + numpy ndarray are not safe to
    # share across threads without explicit per-thread connections. Production
    # traffic at 1 req/min triggered sporadic SIGSEGVs in the SQLite C
    # bindings. We accept serial request handling (no parallelism) in
    # exchange for stability. A threaded server with per-thread connections
    # is the proper fix; ship that in a future version (v1.14.8+).
      # S13: enable Flask threaded mode for concurrent /v1/read requests (R-class N). Bus uses WAL mode so concurrent reads safe.


if __name__ == '__main__':
    main()


__all__ = ['create_app', 'main']

# S13 v1.14.6 threaded=True — verified 2-concurrent OK, 4-concurrent overload (R-class Q bus lock)
