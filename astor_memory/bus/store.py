from __future__ import annotations

"""
Bus: SQLite-based event log + canonical fact store.

Provides:
- Bus class with append_event / insert_candidate / promote_candidate
- Transaction context for atomic multi-insert (Plan § Crash recovery)
- Default connection with WAL + foreign keys + busy_timeout (Plan § Memory <-> concurrency)

v1.0 simple install: single file ~/.astor/astor.db
"""

# v1.15.49 S23 (2026-09-29): kind → memory_class auto-mapping.
# Before S23: promote_candidate never wrote memory_class; all 4979 active
# facts defaulted to 'world_fact' (taxonomy slot existed since v1.14.74 but
# was only used by mental_models.py / knowledge_pages.py / meta-recall
# response builders). Result: dashboard memory_class_distribution showed
# 100% world_fact — no actual usage of experience / observation / mental_model
# buckets, blocking future Ship-S24 work that depends on knowing which
# facts are subjective experience vs objective world_fact.
#
# Mapping rule (locked 2026-09-29):
#   mental_model    ← rule / decision / user_preference
#   experience      ← success_pattern / failure_pattern / lesson / experience
#   observation     ← 'observation' kind or content starts with '[observation]'
#   world_fact      ← default (kind='fact' or anything else)
#
# Apply at promote_candidate INSERT time AND backfill existing rows via
# _backfill_memory_class() so dashboard distribution becomes accurate
# immediately. Backfill is idempotent (re-runnable).
def _derive_memory_class(
    kind: str | None,
    tags: str | None = None,
    content: str | None = None,
) -> str:
    """v1.15.49 S23: derive memory_class from kind (+ tags + content sniff).

    Returns one of 'mental_model' / 'experience' / 'observation' /
    'world_fact'. CHECK constraint in schema.py allows these 4 only.
    """
    if not kind:
        return 'world_fact'
    k = str(kind).strip().lower()
    if k in ('rule', 'decision', 'user_preference'):
        return 'mental_model'
    # v1.17.38: 'procedure' is a shape, not a new class -- a procedure
    # (trigger -> diagnose -> act -> verify) is an experience.
    if k in ('success_pattern', 'failure_pattern', 'lesson', 'experience',
             'procedure'):
        return 'experience'
    if k == 'observation':
        return 'observation'
    # content sniff: facts marked with [observation] prefix become observations
    if content and isinstance(content, str) and content.lstrip().startswith('[observation]'):
        return 'observation'
    # tags sniff: explicit taxonomy tag overrides
    if tags:
        for t in ('mental_model', 'experience', 'observation', 'world_fact'):
            if t in str(tags).lower():
                return t
    return 'world_fact'


import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .schema import astor_init_schema, astor_verify_schema
from datetime import datetime, timezone

def _utc_now_iso() -> str:
    """Return current UTC time as ISO 8601 string with microseconds."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%fZ')


def _node_user_names() -> set[str]:
    """The user ids this node hosts, for the public-tier scrub.

    A fact in the shared tier is readable by every peer, and a peer that
    learns the name of one of this node's users learns something about
    the operator's household. The public scrub already removes a name it
    can find in a path, but a name that appears only in prose -- "<user_a>
    runs the daemon on his own box" -- is not in any path, so it used to
    survive into the shared tier.

    So the node passes its own user list in. The list is read from the
    9-db layout, which is this node's own directory names -- no name is
    hardcoded in the source, and the rule works unchanged on the next
    operator's node.

    Read failures return an empty set: the scrub then behaves exactly as
    it did before, which is the safe direction (it scrubs paths).
    """
    try:
        from .._internal.acl_layout import list_user_ids
        return {u for u in list_user_ids() if u}
    except Exception:
        return set()



@dataclass
class AstorEvent:
    """Lightweight event representation."""
    id: int
    ts: str
    namespace: str
    agent_id: str
    source: str
    action: str
    content: str
    metadata: dict[str, Any]


class AstorBus:
    """SQLite-backed bus for events + canonical facts."""

    def __init__(self, db_path: Path):
        # v1.16.92: True when this instance is a process-wide singleton
        # (see astor_bus()). The server's request teardown must not close
        # those -- they are shared with concurrent requests.
        self._shared = False
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._open()

    def _open(self):
        # v1.16.59: per-tier singleton — reuse an existing live conn if
        # one is already cached. Hot path under concurrent /v1/forget
        # used to call _open() on every request, opening a fresh
        # sqlite3.Connection per thread, racing with other threads'
        # PRAGMA writes, and triggering "Cannot operate on a closed
        # database" once one of them was closed mid-query. Reuse-first
        # avoids that race; cold-start still opens a new conn.
        if self._conn is not None:
            try:
                # cheap liveness probe — sqlite3.ProgrammingError raised
                # if the underlying connection was closed externally.
                self._conn.execute("SELECT 1")
                return
            except (sqlite3.ProgrammingError, sqlite3.DatabaseError):
                self._conn = None
        try:
            conn = sqlite3.connect(
                str(self.db_path),
                isolation_level=None,
                check_same_thread=False,
                timeout=10.0,  # wait up to 10s for WAL lock instead of failing fast
            )
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('PRAGMA synchronous = NORMAL')
            conn.execute('PRAGMA foreign_keys = ON')
            conn.execute('PRAGMA busy_timeout = 5000')
            # v1.16.59: schema init failures must NOT leave a half-dead
            # conn cached. Wrap in try so that if an exception escapes
            # astor_init_schema (e.g. upgrade path corruption), we
            # surface it on the next .conn access instead of returning
            # a closed conn that raises 'Cannot operate on a closed
            # database' on every subsequent request.
            astor_init_schema(conn)
            self._conn = conn
        except Exception:
            # Don't cache; let the next .conn access retry.
            self._conn = None
            raise

    @property
    def conn(self) -> sqlite3.Connection:
        """Get the bus SQLite connection (lazy-init, schema applied)."""
        if self._conn is None:
            self._open()
        assert self._conn is not None
        return self._conn

    @contextmanager
    def transaction(self):
        """Atomic transaction context. All writes within commit/rollback together."""
        with self._lock:
            c = self.conn.cursor()
            c.execute('BEGIN IMMEDIATE')
            try:
                yield c
                c.execute('COMMIT')
            except Exception:
                c.execute('ROLLBACK')
                raise

    def append_event(
        self,
        namespace: str,
        agent_id: str,
        source: str,
        action: str,
        content: str,
        metadata: dict | None = None,
        request_id: str | None = None,
        explicit_user: bool = False,
    ) -> int:
        """Append an event to the bus. Returns event_id.

        v1.16.69 Ship C #2: `explicit_user=True` marks this event as
        originating from a USER-EXPLICIT statement (Basic Memory §06
        write-policy gate). Default False because most events are
        auto-captured by shell_hooks (tool results, system outputs).
        Only facts derived from explicit_user=True events should be
        eligible for auto-promotion to memory_canonical.
        """
        with self.transaction() as c:
            cur = c.execute(
                """INSERT INTO events
                   (namespace, agent_id, source, action, content, metadata,
                    request_id, explicit_user)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    namespace,
                    agent_id,
                    source,
                    action,
                    content,
                    json.dumps(metadata or {}),
                    request_id,
                    int(bool(explicit_user)),
                ),
            )
            event_id = cur.lastrowid
            assert event_id is not None
            return event_id

    def append_raw_chat_chunk(
        self,
        namespace: str,
        agent_id: str,
        window_id: str,
        role: str,
        turns: list[dict],
        prefix: str = '',
        source: str = 'chat_session',
        request_id: str | None = None,
    ) -> int:
        """v1.16.66 (2026-10-05 Ship P24 #1): append a raw conversation
        chunk to the bus events log.

        Distinct from append_event because it carries the chunk-only
        columns (chunk_role, chunk_window_id, chunk_turns, chunk_prefix).
        Used by /v1/chat/ingest to feed the second layer of the
        双层记忆 architecture (BigGuo WeChat article).

        Args:
            namespace:  tier-namespaced session, e.g. 'private:alice'
            agent_id:   who is recording the chunk
            window_id:  UUID grouping turns of one logical conversation
            role:       'user' | 'assistant' | 'mixed' | 'system'
            turns:      list of {role, content} dicts (the raw window)
            prefix:     LLM-generated context-aware prefix
                        (e.g. "[user=alice ts=... topic=passport]")
            source:     human-readable source tag (default 'chat_session')
            request_id: optional caller request id

        Returns:
            event_id of the inserted chunk row

        Schema gate: requires v17 (raw_chat_chunk columns). astor_init_schema
        adds them on first call. Old v16 callers will hit SQLite "no such
        column" — explicit error is the right shape.
        """
        import json as _json
        turns_json = _json.dumps(turns, ensure_ascii=False)
        with self.transaction() as c:
            cur = c.execute(
                """INSERT INTO events
                   (namespace, agent_id, source, action, content, metadata,
                    request_id, chunk_role, chunk_window_id, chunk_turns,
                    chunk_prefix)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    namespace,
                    agent_id,
                    source,
                    'raw_chat_chunk',
                    prefix,  # content mirrors the prefix (LLM-prefixed)
                    _json.dumps({
                        'window_id': window_id,
                        'turn_count': len(turns),
                        'source': source,
                    }),
                    request_id,
                    role,
                    window_id,
                    turns_json,
                    prefix,
                ),
            )
            event_id = cur.lastrowid
            assert event_id is not None
            return event_id

    def insert_candidate(
        self,
        event_id: int,
        namespace: str,
        content: str,
        kind: str = 'fact',
        confidence: float = 0.7,
        importance: float = 0.5,
        tags: list[str] | None = None,
        metadata: dict | None = None,
        scene: str = 'casual',
        keywords: list[str] | None = None,
        context: str = '',
        event_date: str | None = None,
        event_date_precision: str = 'none',
        abstract: str = '',
        overview: str = '',
        topic: str = '',
        session_id: str = '',
        # v1.14.21 Ship B: RippleMem-style structured entity binding. Optional
        # list of {"type": ..., "value": ...}; if None, extract_entities() runs
        # on content during promote_candidate so we never lose it.
        entities: list[dict] | None = None,
    ) -> int:
        """Insert a candidate fact. Returns candidate_id.

        v1.2.0: keywords + context are v2 schema columns. We store them in
        the candidate's metadata JSON blob (existing column) so the
        promotion path can read them back without needing a v5 candidate
        schema migration. promote_candidate re-reads metadata and pulls
        keywords/context out.

        v1.3.0 (2026-08-25): event_date + event_date_precision also stored
        in metadata JSON for temporal rerank during recall. Validated as
        ISO-8601 'YYYY-MM-DD' before insert.

        v1.6.0 (2026-08-25): abstract (L0) + overview (L1) stored in
        metadata JSON for OpenViking-style progressive loading. The
        system prompt loads only L0 abstracts (~80 tokens each); agent
        drills into L1/L2 only when needed. Cap applied to avoid runaway
        sizes if the extractor returns a 50KB blob.
        """
        # v1.2.0: merge keywords + context into metadata JSON for storage.
        # This avoids needing a separate column on memory_candidates.
        meta = dict(metadata or {})
        if keywords is not None:
            meta['__keywords__'] = list(keywords)
        if context:
            meta['__context__'] = str(context)[:500]
        # v1.6.0: L0 abstract + L1 overview — cap to keep storage bounded
        # even if a misbehaving extractor emits huge blobs.
        if abstract:
            meta['__abstract__'] = str(abstract)[:500]
        # v1.14.21 Ship B: store entities in metadata so promote_candidate
        # can pick them up and write to memory_canonical.entities_json.
        if entities:
            meta['__entities__'] = list(entities)[:16]
        if overview:
            meta['__overview__'] = str(overview)[:1500]
        # v1.12.0 (2026-08-29): topic + session_id for hierarchical extraction
        # (Mem0 2026 pattern). Stored in metadata JSON to avoid schema change.
        if topic:
            meta['__topic__'] = str(topic)[:100]
        if session_id:
            meta['__session_id__'] = str(session_id)[:128]
        # v1.3.0: event_date for temporal recall rerank
        if event_date:
            # Validate ISO-8601 YYYY-MM-DD shape (lenient: accept YYYY-MM too)
            ed = str(event_date).strip()
            import re as _re_ed
            if _re_ed.match(r'^\d{4}-\d{2}(-\d{2})?$', ed):
                meta['__event_date__'] = ed
                meta['__event_date_precision__'] = str(event_date_precision or 'day')[:16]
        with self.transaction() as c:
            cur = c.execute(
                """INSERT INTO memory_candidates
                   (event_id, namespace, content, kind, confidence, importance,
                    tags, metadata, scene)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    event_id,
                    namespace,
                    content,
                    kind,
                    confidence,
                    importance,
                    json.dumps(tags or []),
                    json.dumps(meta),
                    scene,
                ),
            )
            candidate_id = cur.lastrowid
            assert candidate_id is not None
            return candidate_id

    def promote_candidate(
        self,
        candidate_id: int,
        promoted_by: str,
        user_id: str | None = None,
        tier: str = 'public',
        scope_type: str = 'long_term',
        # v1.16.92: 临时层的到期时间。scope_type='short_term' 时给一个
        # 具体时间, 读路径据此排除过期事实 (快速降级通道)。
        # scope_type='long_term' 时留 NULL = 永久。
        expires_at: str | None = None,
        verdict: str = 'settled',
        origin_session_id: str | None = None,
        stable_id: str | None = None,
        # v1.14.34 Ship I: provenance fields so callers can identify WHO/WHAT
        # wrote a fact (e.g. session_end_hook vs astor_recall auto-link vs
        # manual am write). Default 'extracted' preserves existing rows.
        provenance_kind: str | None = None,
        provenance_agent: str | None = None,
        # v1.14.74+ Ship A2-Akasha: evidence-grounded source linking.
        # All three default to '' to preserve backward compat with
        # every existing caller.
        evidence_quote: str = '',
        source_ref: str = '',
        source_hash: str = '',
        # v1.16.29 visibility tier (commons/personal).
        #
        # v1.17.15: sharing is explicit. The default stays 'personal'
        # (fail-safe), and a caller that means to share has to say
        # visibility='commons'. The store does not guess: the write
        # paths classify, and the paths that publish curated knowledge
        # declare it. A store that inferred shareability from the kind
        # broke the internal publishers -- reflection, knowledge pages,
        # mental models -- whose kinds are not on the shareable list
        # but whose content is exactly what the public tier is for.
        visibility: str = 'personal',
        # v1.17.19: an operator can look at a pending candidate and say
        # "promote it anyway" -- `am confirm <id> --force`. The content
        # still goes through the public-tier path scrub; only the
        # personal/commons rule is overridden.
        force: bool = False,
        # v1.16.32 distill metadata: caller may pass a JSON-encoded dict to
        # be stored on the canonical row for audit (e.g. distilled_from).
        extra_metadata: str = '',
    ) -> int:
        """Promote a candidate to canonical. Returns canonical_id.

        After the INSERT, computes embedding via nest and stores it on the
        canonical row so recall() works (Plan § Write-time dedup).
        """
        # v1.16.69 Ship C #2: Basic Memory §06 6-write-policy 3-of-3 gate.
        # Default OFF to preserve backward compat with /v1/write and
        # existing test fixtures. To opt in, set
        # `bus.require_explicit_user_for_promote = True`. This rejects
        # candidates whose source event has explicit_user=0
        # (i.e. shell-hook auto-captures), forcing the agent to either
        # confirm the user really said it, or use batch ingestion from
        # trusted sources.
        require_explicit_user = getattr(
            self, 'require_explicit_user_for_promote', False
        )
        if require_explicit_user:
            row = self._conn.execute(
                "SELECT e.explicit_user FROM memory_candidates c "
                "JOIN events e ON c.event_id = e.id WHERE c.id = ?",
                (candidate_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"candidate_id={candidate_id} not found")
            if row[0] != 1:
                raise PermissionError(
                    f"promote_candidate: source event is not explicit_user "
                    f"(explicit_user={row[0]}); 3-of-3 gate refused. "
                    f"Set bus.require_explicit_user_for_promote=False to override."
                )

        # v1.14.21 Ship B: lazy import forge.extract_entities to avoid any
        # bus<->forge circular import risk (forgiving fallback if unavailable).
        try:
            from .forge.extractor import extract_entities as _extract_entities_safe
        except Exception:
            def _extract_entities_safe(_text, _fact_id=0):
                return []
        # v1.14.21 Ship B: metadata may be a JSON string (DB column) or dict
        # (in-process). Normalize for entities_json extraction.
        def _meta_dict(m):
            if not m:
                return {}
            if isinstance(m, dict):
                return m
            if isinstance(m, str):
                try:
                    v = json.loads(m)
                    return v if isinstance(v, dict) else {}
                except Exception:
                    return {}
            return {}
        # v1.17.15: `visibility` says whether a row may be shared and
        # `tier` says where it lives. The public tier is what every peer
        # in the federation can read, so the two have to agree.
        #
        # This is the one funnel every write path goes through -- the
        # HTTP API, the CLI, the extractor, the learner -- so the check
        # lives here rather than at each call site: a check every write
        # passes through cannot be forgotten by the next caller.
        #
        # The asymmetry is deliberate. A public-worthy fact that was
        # classified personal is recoverable: `am mine-public` mines the
        # private tier back into the public one. A personal fact that
        # reached the public tier is readable by every peer, and nothing
        # mines it back.
        if tier == 'public' and visibility != 'commons' and force:
            # The operator decided. The public-tier scrub below still
            # runs -- a forced promotion does not get a free pass on
            # host-local paths.
            visibility = 'commons'
        if tier == 'public' and visibility != 'commons':
            _reason = (
                "a personal fact cannot be promoted into the public tier: "
                "tier='public' requires visibility='commons'. Write it to "
                "tier='private' instead -- `am mine-public` mines the "
                "private tier back into the public one, so a fact that "
                "belongs in public is not lost by going there first.")
            # v1.17.19: the candidate is already inserted by the time
            # this check runs, so the refusal would leave a row in
            # memory_candidates that nobody can explain -- the fact
            # looked written and was not. Record why it stopped here so
            # `am pending` can show it, and leave the candidate pending
            # rather than rejected: an operator can still confirm it.
            try:
                self._conn.execute(
                    "UPDATE memory_candidates SET rejected_reason = ? "
                    "WHERE id = ?",
                    (_reason, candidate_id))
                self._conn.commit()
            except Exception:
                pass
            raise ValueError(_reason)

        # P0-fix 2026-08-15: dedup check BEFORE INSERT.
        # P1-fix 2026-08-16: **content-aware** dedup. We only treat the
        # existing canonical row as idempotent if its content matches the
        # candidate's content. Otherwise the existing row is a STALE
        # ORPHAN from a previous failed promote + re-insert cycle — fall
        # through to INSERT which DELETES the stale row first.
        # Keep deduplication and canonical INSERT in one IMMEDIATE
        # transaction. Separate check/insert transactions allowed two workers
        # to both observe "no row" and race on UNIQUE(candidate_id).
        existing_canonical_id = None
        with self.transaction() as c:
            cand_row = c.execute(
                "SELECT content FROM memory_candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if cand_row is None:
                raise ValueError(f"Candidate {candidate_id} not found")
            _candidate_content = cand_row[0]
            # v1.17.5: the shared tier keeps the method and loses the
            # machine. This is the one funnel every write path goes
            # through -- the HTTP API, the CLI, the extractor, the
            # learner -- so the scrub belongs here rather than in each
            # caller. A public-tier fact is readable by every peer in
            # the federation, and a path that only exists on this host
            # is private data in a shared place. The private and source
            # tiers are untouched: a local path is useful there, and
            # neither tier leaves the node.
            if tier == 'public' and _candidate_content:
                try:
                    from ..nest.public_scrub import (
                        scrub_local_identifiers as _scrub_pub)
                    _candidate_content = _scrub_pub(
                        _candidate_content, _node_user_names())[0]
                except Exception:
                    pass
            existing = c.execute(
                "SELECT id, content FROM memory_canonical WHERE candidate_id = ?",
                (candidate_id,),
            ).fetchone()
            if existing is not None and existing[1] == _candidate_content:
                existing_canonical_id = existing[0]
            else:
                row = c.execute(
                    "SELECT event_id, namespace, content, kind, confidence, importance, tags, metadata, scene FROM memory_candidates WHERE id = ?",
                    (candidate_id,),
                ).fetchone()
                assert row is not None
                event_id, namespace, content, kind, confidence, importance, tags, metadata, scene = row
                # v1.13.2 (2026-09-04): hard confidence gate. Refuse to
                # promote candidates with confidence < 0.5 — these are
                # near-certain fabrications (LLM very unsure about the
                # fact). Prevents low-quality facts from ever entering
                # canonical and propagating through auto_link / recall.
                # Triggered by <user>-rejection-bug: fact 8608 had
                # confidence=0.7 (above any soft gate) but content
                # was a hallucinated reject-rule list. Lower threshold
                # to 0.5 catches the truly low-confidence fabrications
                # while letting standard regex extraction (default 0.7)
                # and capture_intent boost (0.95) pass through.
                if confidence is not None and float(confidence) < 0.5:
                    raise ValueError(
                        f'candidate confidence {float(confidence):.2f} below 0.5 gate — '
                        f'refused to promote (content: {str(content)[:200]!r})'
                    )
                # v1.2.0: pull keywords/context out of metadata JSON. Older
                # candidates without these get safe defaults ('[]' / '').
                try:
                    meta_dict = json.loads(metadata) if metadata else {}
                except Exception:
                    meta_dict = {}
                # v1.16.32: merge caller-passed audit metadata (e.g. distilled_from)
                # into the canonical metadata column so it's queryable.
                if extra_metadata:
                    try:
                        _extra = json.loads(extra_metadata)
                        if isinstance(_extra, dict):
                            meta_dict.update(_extra)
                        metadata = json.dumps(meta_dict, ensure_ascii=False)
                    except Exception:
                        pass
                if tier == 'public':
                    try:
                        from ..nest.public_scrub import (
                            scrub_local_identifiers as _scrub_pub)
                        _names = _node_user_names()
                        content = _scrub_pub(str(content or ''), _names)[0]
                        metadata = _scrub_pub(str(metadata or ''), _names)[0]
                        try:
                            meta_dict = json.loads(metadata) if metadata else {}
                        except Exception:
                            meta_dict = {}
                    except Exception:
                        pass
                kw_json = json.dumps(meta_dict.get('__keywords__') or [])
                ctx_text = str(meta_dict.get('__context__') or '')[:500]
                if tier == 'public':
                    try:
                        from ..nest.public_scrub import (
                            scrub_local_identifiers as _scrub_pub)
                        _names = _node_user_names()
                        kw_json = _scrub_pub(kw_json, _names)[0]
                        ctx_text = _scrub_pub(ctx_text, _names)[0][:500]
                    except Exception:
                        pass
                # v1.10.0: extract event_date from metadata JSON (legacy path).
                # Fresh facts come from /v1/write which already threads
                # event_date through insert_candidate params, so the column
                # gets set directly. This handles the upgrade case where
                # older facts only stored event_date in metadata.
                ev_date = meta_dict.get('__event_date__')
                ev_prec = meta_dict.get('__event_date_precision__') or 'none'
                # A stale orphan with different content can be replaced while
                # this same write lock is held; tombstoning cannot bypass the
                # UNIQUE(candidate_id) constraint.
                c.execute(
                    "DELETE FROM memory_canonical WHERE candidate_id = ? AND content != ?",
                    (candidate_id, content),
                )
                cur = c.execute(
                    """INSERT INTO memory_canonical
                       (candidate_id, event_id, namespace, content, kind, confidence, importance,
                        tags, metadata, keywords, context,
                        promoted_by, user_id, tier, scope_type, verdict,
                        origin_session_id, stable_id, embedding_version,
                        event_date, event_date_precision,
                        entities_json,
                        provenance_kind, provenance_agent,
                        created_at,
                        evidence_quote, source_ref, source_hash,
                        memory_class,
                        visibility,
                        -- v1.16.92: 临时层到期时间 (scope_type='short_term' 时非空)
                        expires_at,
                        -- v1.16.29 visibility tier marker
                        -- v1.16.9.3 (2026-09-30): bi-temporal lifecycle columns
                        -- (added in v1.16.8 schema migration v13→v14). New
                        -- facts get valid_from = created_at (i.e. active from
                        -- write time). valid_until stays NULL = currently
                        -- active; cascade_forget sets it. This is the
                        -- Zep/Graphiti-style t_valid semantics — a fact is
                        -- "true" from valid_from until valid_until.
                        valid_from,
                        valid_until,
                        invalidated_by,
                        invalidated_at,
                        invalidated_reason)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        candidate_id, event_id, namespace, content, kind, confidence, importance,
                        tags, metadata, kw_json, ctx_text,
                        promoted_by, user_id, tier, scope_type, verdict,
                        origin_session_id, stable_id, 1,
                        ev_date, ev_prec,
                        # v1.14.21 Ship B: entities_json from candidate metadata
                        # (__entities__ key set by astor_extract_facts forward path)
                        # or fall back to a fresh extract_entities() call on content.
                        # Lazy import to avoid circular dep (forge -> bus is already
                        # common; bus -> forge is fine because forge/extractor.py has
                        # no bus imports at module level).
                        json.dumps(
                            (_meta_dict(metadata).get('__entities__'))
                            or _extract_entities_safe(content, 0)  # placeholder; UPDATE below sets real fact_id
                        ),
                        # v1.14.31 Ship S3: created_at = now (ISO 8601 UTC).
                        # Used by time_range reorder as proximity signal for
                        # legacy facts without event_date.
                        # v1.14.34 Ship I: provenance defaults (None → 'extracted')
                        # inserted here so caller-overridden values flow through
                        # to the new columns added in v1.14.34.
                        (provenance_kind if provenance_kind is not None else 'extracted'),
                        (provenance_agent if provenance_agent is not None else promoted_by),
                        datetime.utcnow().isoformat() + 'Z',
                        # v1.14.74+ Ship A2-Akasha: evidence-grounded source
                        # linking columns. Defaults (= "") preserve backward
                        # compat with existing callers; server /v1/write
                        # threads real values via metadata.__evidence_quote__.
                        evidence_quote, source_ref, source_hash,
                        # v1.15.49 S23: derive memory_class from kind/tags/content
                        # instead of leaving the default 'world_fact'.
                        _derive_memory_class(kind, tags, content),
                        visibility,
                        # v1.16.92: 临时层到期时间 (short_term 时非空, long_term 时 NULL)
                        expires_at,
                        # v1.16.9.3: bi-temporal init values (cols in same
                        # order as the INSERT col list above). valid_from
                        # = now (same as created_at — active from write time);
                        # valid_until = None (active); invalidated_* empty
                        # until invalidate_fact() sets them.
                        datetime.utcnow().isoformat() + 'Z',  # valid_from
                        None,                                  # valid_until
                        None,                                  # invalidated_by
                        None,                                  # invalidated_at
                        '',                                    # invalidated_reason
                    ),
                )
                canonical_id = cur.lastrowid
                assert canonical_id is not None
                # v1.14.21 Ship B: rewrite entities_json with the real canonical fact_id.
                # Must use cursor c (same transaction); conn.execute would query a
                # different connection without seeing the just-INSERTed row.
                try:
                    _raw = c.execute(
                        "SELECT entities_json FROM memory_canonical WHERE id = ?",
                        (canonical_id,),
                    ).fetchone()
                    if _raw and _raw[0] and len(_raw[0]) > 2:
                        _ents = json.loads(_raw[0])
                        if isinstance(_ents, list):
                            for _e in _ents:
                                if isinstance(_e, dict):
                                    _e['fact_id'] = canonical_id
                            c.execute(
                                "UPDATE memory_canonical SET entities_json = ? WHERE id = ?",
                                (json.dumps(_ents, ensure_ascii=False), canonical_id),
                            )
                except Exception:
                    pass  # best-effort; entities_json still valid (just fact_id=0)
        if existing_canonical_id is not None:
            # True idempotent retried write — already promoted with matching
            # content. Audit must happen OUTSIDE the now-closed transaction.
            # v1.13.1 (2026-09-02): initialize ev_date/ev_prec here (they
            # are only assigned in the INSERT branch above). Without this,
            # the idempotent-path audit logic below raises UnboundLocalError.
            ev_date = None
            ev_prec = 'none'
            # v1.10.9 (2026-08-26): also patch event_date on the existing row
            # when it was missing. The caller may have added metadata.event_date
            # in a later ingest (e.g. LoCoMo session timestamps were not
            # threaded through until v1.10.9).
            cand_row = c.execute(
                "SELECT metadata FROM memory_candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if cand_row and cand_row[0]:
                try:
                    cand_meta = json.loads(cand_row[0])
                    if isinstance(cand_meta, dict):
                        ev_date = cand_meta.get('__event_date__')
                        ev_prec = cand_meta.get('__event_date_precision__') or 'none'
                except Exception:
                    pass
            if ev_date:
                self.conn.execute(
                    "UPDATE memory_canonical SET event_date = ?, "
                    "event_date_precision = COALESCE(NULLIF(?, 'none'), event_date_precision) "
                    "WHERE id = ? AND event_date IS NULL",
                    (ev_date, ev_prec or 'none', existing_canonical_id),
                )
            self.write_audit(
                event='promote_idempotent_replay',
                actor=promoted_by or 'system',
                target_type='candidate',
                target_id=candidate_id,
                metadata={'canonical_id': existing_canonical_id},
            )
            return existing_canonical_id

        # Compute + persist embedding (outside the bus transaction so a slow
        # embedding model doesn't hold the WAL lock).
        # P0-fix 2026-08-15: pass tier + user_id so embedding lands in the correct
        # per-tier nest DB. Previously called astor_nest() with no args which
        # raised ValueError (tier required) and silently swallowed embedding.
        # P1-fix 2026-08-16: on embed failure, enqueue to cascade_state queue
        # for replay (EverOS md_change_state pattern). Without this, fact
        # lives forever with no embedding and recall returns empty.
        #
        # v1.17.36 (2026-11-09): embed under the OWNER identity for a
        # private scope. The fact was ALREADY admitted into this bus under
        # an authorized identity (the caller opened private_<user> as the
        # owner, or held a grant), but astor_nest() re-runs
        # astor_check_read under the CURRENT identity. When the bus was
        # opened by a short-lived owner binding that had already been
        # released (open_own_private binds only for the bus open), the
        # embed ran as the original actor and was denied for a scope the
        # write had already been admitted to. The failure was swallowed
        # into cascade_state as `embedding_failed`: the fact existed in
        # memory_canonical with NO embedding, so every recall for it
        # returned empty -- a silent write-only black hole.
        #
        # The invariant: ONE identity authorizes the write AND the
        # embedding of that same fact into that same scope. Binding the
        # owner here keeps them consistent for the whole operation,
        # whatever identity opened the bus.
        try:
            from ..nest import astor_nest
            if tier == 'private' and user_id:
                from .._internal.acl import own_private_scope as _own_scope
                with _own_scope(user_id):
                    nest = astor_nest(tier=tier, user_id=user_id)
                    nest.store(canonical_id, content)
            else:
                nest = astor_nest(tier=tier, user_id=user_id)
                nest.store(canonical_id, content)
        except Exception as e:
            # Embedding failure should not block fact storage; queue for
            # replay + write audit row.
            import traceback
            try:
                from . import cascade as _cascade
                _cascade.enqueue(
                    self,
                    fact_id=canonical_id,
                    operation='embed_insert',
                    tier=tier,
                    user_id=user_id,
                    payload={'content': content},
                    error=str(e),
                )
            except Exception:
                # If even enqueue fails (e.g. cascade_state missing),
                # fall back to bare audit row so we still see the failure.
                pass
            self.write_audit(
                event='embedding_failed',
                actor=promoted_by or 'system',
                target_type='canonical',
                target_id=canonical_id,
                metadata={
                    'error': str(e),
                    'queued_for_replay': True,
                    # The stack, so a failure can be traced next time.
                    # Without it the audit row says only "NoneType object
                    # has no attribute 'execute'" and the cause is gone.
                    'traceback': traceback.format_exc()[-800:],
                },
            )

        with self.transaction() as c:
            c.execute(
                "UPDATE memory_candidates SET review_state='promoted', promoted_at=CURRENT_TIMESTAMP, promoted_to=? WHERE id=?",
                (canonical_id, candidate_id),
            )
        return canonical_id

    def write_audit(
        self,
        event: str,
        actor: str,
        target_type: str | None = None,
        target_id: str | None = None,
        old_state: dict | None = None,
        new_state: dict | None = None,
        reason: str | None = None,
        metadata: dict | None = None,
        severity: str = 'info',
    ) -> int:
        """Write an audit log entry. Returns audit_id.

        v1.10.8 (2026-08-26): added explicit `old_state` / `new_state` params.
        Previously callers had to stuff these into the `metadata` JSON, which
        meant versioning.py (which queries `audit_log.old_state IS NOT NULL`)
        could never see reflection-deprecate snapshots and restore_fact returned
        'no audit_log.old_state found' for legitimate cases.
        """
        with self.transaction() as c:
            cur = c.execute(
                """INSERT INTO audit_log
                   (event, actor, target_type, target_id, old_state, new_state,
                    reason, metadata, severity)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (event, actor, target_type, target_id,
                 json.dumps(old_state or {}), json.dumps(new_state or {}),
                 reason, json.dumps(metadata or {}), severity),
            )
            audit_id = cur.lastrowid
            assert audit_id is not None
            return audit_id

    # ---- v1.6.0 memory_experience CRUD (OpenClaw Experience-inspired) ----

    def insert_experience(
        self,
        namespace: str,
        outcome: str,
        *,
        user_id: str | None = None,
        trigger_keywords: list[str] | None = None,
        trigger_fact_ids: list[int] | None = None,
        action_summary: str = '',
        context: str = '',
        reflection: str = '',
        next_step_hint: str = '',
        source_session_id: str | None = None,
        importance: float = 0.7,
        # v1.10.3: precomputed embedding. If the caller already computed
        # it (e.g. the hook batched several writes), pass it in to avoid
        # the embed call here. If None, we embed action_summary in this
        # transaction — adds ~300ms bge-base per write but eliminates the
        # 700-1100ms read-time cost.
        action_embedding: bytes | None = None,
    ) -> int:
        """Insert an experience row. Returns experience_id.

        OpenClaw Experience-inspired (per ClawBot 2026-08-25 14:40 digest).
        Distinct from memory_canonical: canonical facts are static
        knowledge ("user prefers coffee"); experiences are dynamic
        reflections ("last 3 times we ignored 'cancel'; next time, abort
        immediately"). The outcome tag on canonical is the TRIGGER; this
        row is the LEARNED REFLECTION.

        v1.10.3: precomputes action_summary embedding at write time so
        match_experiences at read time is fast (just matmul on a cached
        matrix). See _astor_upgrade_v7_to_v8.
        """
        if action_embedding is None and action_summary:
            # Embed at write time so reads are fast. bge-base cost
            # (~300ms) is amortized across all subsequent reads of this
            # experience; for experiences that get matched many times,
            # this is a clear win.
            try:
                from ..nest.embeddings import astor_get_embedding_model
                model = astor_get_embedding_model()
                import numpy as _np
                emb = list(model.embed([action_summary[:500]]))[0]
                action_embedding = _np.asarray(emb, dtype=_np.float32).tobytes()
            except Exception as _emb_exc:
                import sys as _s
                print(f"[astor.bus] experience embed failed (continuing): {_emb_exc}",
                      file=_s.stderr)
                action_embedding = None
        with self.transaction() as c:
            cur = c.execute(
                """INSERT INTO memory_experience
                   (namespace, user_id, outcome, trigger_keywords, trigger_fact_ids,
                    action_summary, context, reflection, next_step_hint,
                    source_session_id, importance, action_embedding)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    namespace,
                    user_id,
                    outcome,
                    json.dumps(trigger_keywords or []),
                    json.dumps(trigger_fact_ids or []),
                    action_summary,
                    context,
                    reflection,
                    next_step_hint,
                    source_session_id,
                    importance,
                    action_embedding,
                ),
            )
            exp_id = cur.lastrowid
            assert exp_id is not None
            return exp_id

    def list_experiences(
        self,
        namespace: str | None = None,
        user_id: str | None = None,
        outcome: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """List experience rows. Returns list of dicts newest-first."""
        clauses = []
        params: list = []
        if namespace is not None:
            clauses.append('namespace = ?')
            params.append(namespace)
        if user_id is not None:
            clauses.append('user_id = ?')
            params.append(user_id)
        if outcome is not None:
            clauses.append('outcome = ?')
            params.append(outcome)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        params.append(limit)
        rows = self.conn.execute(
            f"SELECT id, namespace, user_id, outcome, trigger_keywords, trigger_fact_ids, "
            f"action_summary, context, reflection, next_step_hint, invocation_count, "
            f"last_invoked_at, created_at, source_session_id, importance "
            f"FROM memory_experience {where} "
            f"ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        out = []
        for r in rows:
            try:
                tk = json.loads(r[4]) if r[4] else []
            except Exception:
                tk = []
            try:
                tf = json.loads(r[5]) if r[5] else []
            except Exception:
                tf = []
            out.append({
                'id': r[0],
                'namespace': r[1],
                'user_id': r[2],
                'outcome': r[3],
                'trigger_keywords': tk,
                'trigger_fact_ids': tf,
                'action_summary': r[6],
                'context': r[7],
                'reflection': r[8],
                'next_step_hint': r[9],
                'invocation_count': r[10],
                'last_invoked_at': r[11],
                'created_at': r[12],
                'source_session_id': r[13],
                'importance': r[14],
            })
        return out

    def match_experiences(
        self,
        query: str,
        *,
        namespace: str | None = None,
        user_id: str | None = None,
        outcome: str | None = None,
        top_k: int = 5,
        use_embedding: bool = True,
    ) -> list[dict]:
        """Find experiences matching query.

        v1.10.0: hybrid retrieval — keyword overlap (cheap) + embedding
        similarity (semantic). Keyword-only misses paraphrased experiences
        (e.g. 'hermes gateway restart' vs 'restart hermes gateway') which
        is exactly the failure mode of the 2026-08-25 audit when same
        concept was stored twice with different wording.

        Flow:
          1. Keyword match (always; cheap, fast)
          2. If use_embedding=True and bus has <100 experiences, embed
             query + score action_summary against it via O(n) cosine
          3. Combine via RRF-style score merge
        """
        import re as _re_match
        q_tokens = set()
        for ch in _re_match.findall(r'[\u4e00-\u9fff]', query):
            q_tokens.add(ch)
        for w in _re_match.findall(r'[A-Za-z0-9]+', query):
            q_tokens.add(w.lower())
        q_tokens_lower = q_tokens  # alias for readability
        clauses = []
        params: list = []
        if namespace is not None:
            clauses.append('namespace = ?')
            params.append(namespace)
        if user_id is not None:
            clauses.append('user_id = ?')
            params.append(user_id)
        if outcome is not None:
            clauses.append('outcome = ?')
            params.append(outcome)
        where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self.conn.execute(
            f"SELECT id, namespace, user_id, outcome, trigger_keywords, trigger_fact_ids, "
            f"action_summary, context, reflection, next_step_hint, invocation_count, "
            f"last_invoked_at, created_at, source_session_id, importance, action_embedding "
            f"FROM memory_experience {where}",
            params,
        ).fetchall()
        scored = []  # (score, row)
        # 1. Keyword scoring (cheap). Lowercase BOTH sides for case-insensitive
        # match (v1.10.1: query 'LSTM' should match trigger_keyword 'lstm').
        kw_scores: dict[int, float] = {}
        kw_hits: dict[int, int] = {}
        for r in rows:
            try:
                kws = json.loads(r[4]) if r[4] else []
            except Exception:
                kws = []
            if not kws:
                continue
            kws_lower = [str(k).lower() for k in kws if k]
            hits = sum(1 for kw_l in kws_lower
                       if kw_l and (kw_l in q_tokens_lower or any(t in kw_l for t in q_tokens_lower)))
            if hits > 0:
                kw_scores[int(r[0])] = hits * 0.5
                kw_hits[int(r[0])] = hits
        # 2. Embedding similarity. v1.10.1 perf fix: only embed if keyword
        # results are insufficient (less than top_k hits). The 2026-08-25
        # audit found semantic match cost +1.2s per recall (7 model.embed
        # calls when 6 experiences existed) — this kills throughput.
        # Strategy:
        #   - If keyword matched >= 1 row, skip embedding entirely (save 1+ sec).
        #   - Otherwise embed only action_summary of unmatched rows + query.
        #   - Cap: never embed more than 10 rows.
        # v1.10.1 perf: batch-embed all unmatched rows in a single model.embed() call
        # instead of N calls. Each call is ~300-700ms; batching cuts this to one
        # call (~400-800ms total). 6-8x speedup when kw=0 hits.
        emb_scores: dict[int, float] = {}
        need_embed = use_embedding and rows and len(rows) <= 100 and len(kw_hits) == 0
        if need_embed:
            try:
                # v1.10.3 fast path: if unmatched rows already have a precomputed
                # action_embedding column (written by insert_experience in v1.10.3+),
                # we skip the per-read embed entirely. Just embed the query, then
                # matmul against the cached column.
                import numpy as _np
                from astor_memory.nest.embeddings import astor_get_embedding_model, astor_get_model_name_for_ram
                model_name_for_query = astor_get_model_name_for_ram()  # bge-base to match canonical vector index dim
                from astor_memory.nest.embeddings import astor_embed_query_cached
                # Same v1.16.42 signature change that broke bitemporal: the
                # helper takes (model_name, query) and routes to the pool.
                query_emb = astor_embed_query_cached(model_name_for_query, query)
                # Collect unmatched rows
                unmatched = [r for r in rows if int(r[0]) not in kw_scores][:10]
                # Try precomputed path first
                precomputed = [(int(r[0]), r[15]) for r in unmatched if r[15]]
                if len(precomputed) == len(unmatched) and precomputed:
                    # All unmatched have precomputed embeddings — pure matmul.
                    emb_matrix = _np.frombuffer(
                        b"".join(blob for _, blob in precomputed),
                        dtype=_np.float32,
                    ).reshape(len(precomputed), -1)
                    qn = float(_np.linalg.norm(query_emb))
                    if qn > 0 and emb_matrix.shape[1] == query_emb.shape[0]:
                        e_norms = _np.linalg.norm(emb_matrix, axis=1)
                        valid = e_norms > 0
                        sims = _np.full(len(precomputed), -1e9, dtype=_np.float32)
                        sims[valid] = emb_matrix[valid] @ query_emb / (e_norms[valid] * qn)
                        for i, (fid, _) in enumerate(precomputed):
                            emb_scores[fid] = float(sims[i])
                else:
                    # Fallback: live embed unmatched text. Use bge-small (faster)
                    # since precomputed dim might not match query dim.
                    model_small = astor_get_embedding_model(model_name='BAAI/bge-small-en-v1.5')
                    unmatched_texts = [(int(r[0]), (r[6] or r[8] or '')[:500])
                                       for r in unmatched if (r[6] or r[8])]
                    if unmatched_texts:
                        all_texts = [query] + [t for _, t in unmatched_texts]
                        all_embs = list(model_small.embed(all_texts))
                        q_emb = all_embs[0]
                        qn = float(_np.linalg.norm(q_emb))
                        if qn > 0:
                            for (fid, _txt), emb in zip(unmatched_texts, all_embs[1:]):
                                en = float(_np.linalg.norm(emb))
                                if en > 0:
                                    emb_scores[fid] = float(
                                        _np.dot(q_emb, emb) / (qn * en)
                                    )
            except Exception as _emb_exc:
                import sys as _s_match
                print(f"[astor.bus] match_experiences embed failed (continuing): {_emb_exc}",
                      file=_s_match.stderr)
                pass
        # 3. Combine: 0.5*kw + 0.5*emb (if emb available), else kw-only.
        # v1.10.1: kw match is the PRIMARY signal. Embedding similarity is
        # secondary — it ranks among kw-matched rows (never introduces new
        # matches below sim 0.55). The bge-base-en-v1.5 model returns 0.45-0.55
        # for any short Chinese-mixed text, so without this guard semantic
        # match returns junk like 'LSTM training' → 'Hermes gateway restart'.
        #
        # v1.16.4 (2026-09-30): Zep-style temporal tiebreak + HOT boost.
        # Per PingMaster wechat article ("Mem0/Zep/Letta 对比选型", 9/30):
        # Zep's Temporal KG uses t_valid/t_invalid to surface "current fact"
        # over stale entries. We don't have full KG, but match_experiences
        # can apply a cheap proxy: when scores tie, prefer the row whose
        # last_invoked_at (or created_at) is newer; HOT experiences
        # (occurrence_count ≥ 3 OR importance ≥ 0.95) get a small score
        # bump so they outrank newly-recorded equivalents. Bounded to
        # ±0.10 so it never overrides the kw primary signal — Zep's
        # "current over stale" semantic stays as tiebreak, not override.
        for r in rows:
            fid = int(r[0])
            kw_s = kw_scores.get(fid, 0.0)
            emb_s = emb_scores.get(fid, 0.0) if emb_scores else 0.0
            if kw_s > 0:
                # Kw match always wins; emb is tiebreaker (30% weight)
                s = kw_s * 0.7 + emb_s * 0.3
            elif emb_s >= 0.55:
                # No kw hit but high emb similarity → real semantic match
                s = emb_s
            else:
                continue  # Filter noise
            if s > 0:
                # v1.16.4: HOT boost — 3+ occurrences or importance >= 0.95.
                # Zep-style "promoted rule" surfaces above fresh equivalents.
                try:
                    _occ_v = int(r[10]) if r[10] is not None else 0
                    _imp_v = float(r[14]) if r[14] is not None else 0.0
                except Exception:
                    _occ_v, _imp_v = 0, 0.0
                if _occ_v >= 3 or _imp_v >= 0.95:
                    s += 0.10  # bounded — stays tiebreak, not override
                # v1.16.5 (2026-09-30): recency decay penalty. Inspired by
                # PingMaster wechat "智能体记忆系统关键技术" 9/30 — "时间衰减
                # 遗忘: 记忆条目携带衰减权重, 时间越久远权重越低". Half-life
                # 30 days: each 30-day period subtracts 0.05 from score (capped
                # at -0.30 so old rows still surface when kw+emb matches).
                # Combined with v1.16.4 HOT boost (+0.10) the dynamics are:
                # HOT beats fresh; fresh beats old at same kw score.
                try:
                    import datetime as _dt
                    _ca = r[12]
                    if _ca:
                        _created = _dt.datetime.fromisoformat(_ca.replace('Z', '+00:00'))
                        _age_days = (_dt.datetime.now(_dt.timezone.utc) - _created).days
                        if _age_days > 0:
                            # v1.16.9 (2026-09-30): asymmetric decay.
                            # Article "评测-记忆-落地-控制飞轮" §2.3 指出:
                            # "好经验强化速度(+0.05)远慢于坏经验淘汰速度(-0.12)
                            # ——淘汰是强化的2.4倍. 逻辑:一条错误记忆的伤害
                            # > 一条正确记忆的收益". Per-experience outcome
                            # distinguishes good (success_pattern, mental_model)
                            # from bad (failure_pattern, lesson, user_correction).
                            # Cap kept at 0.30 (matches old behavior) so old rows
                            # still surface when kw+emb matches.
                            _outcome = (r[3] or '').lower() if len(r) > 3 else ''
                            if _outcome in {
                                'failure_pattern', 'lesson', 'user_correction',
                                'pushback', 'correction',
                            }:
                                _rate = 0.12  # bad: 2.4× faster decay
                            else:
                                _rate = 0.05  # good: standard decay
                            _decay = min(0.30, _age_days / 30.0 * _rate)
                            s -= _decay
                except Exception:
                    pass  # no decay on bad timestamp — keep raw score
                # v1.16.6: GraphMemix-style Node Verifier boost. Per
                # PingMaster wechat "北大 GraphMemix 论文解读" 9/30 — Node
                # Verifier scores each candidate's INDEPENDENT utility for
                # the query (+5.2% in their ablation). We use a cheap
                # token+entity-overlap heuristic (no LLM cost on hot path).
                # Score is 0..1, boost = score * 0.15 so it stays a
                # tiebreak not an override. Combined with kw + emb +
                # HOT boost + recency decay: ranking now reflects
                # relevance + usefulness + freshness + HOT status.
                try:
                    from ..nest.ecv import node_usefulness as _ecv_nu
                    _ecv_text = (r[6] or '') + ' ' + (r[8] or '') + ' ' + (r[9] or '')
                    _ecv_kw = r[4]
                    try:
                        import json as _json_ecv
                        if isinstance(_ecv_kw, str) and _ecv_kw:
                            _ecv_kw = _json_ecv.loads(_ecv_kw)
                        elif not _ecv_kw:
                            _ecv_kw = None
                    except Exception:
                        _ecv_kw = None
                    _ecv_score = _ecv_nu(
                        query=query,
                        candidate_content=_ecv_text,
                        candidate_keywords=_ecv_kw,
                        candidate_entities_json=None,  # no entities_json column in memory_experience
                        candidate_confidence=float(r[14]) if r[14] is not None else 0.7,
                        candidate_access_count=int(r[10]) if r[10] is not None else 0,
                    )
                    s += _ecv_score * 0.15
                except Exception:
                    pass  # ECV failure must not break match_experiences
                # v1.16.11 (2026-09-30): M-flow path-based graph scoring.
                # Article "受生物启发的认知记忆引擎 M-flow" 指出: graph
                # 应该作为 SCORING ENGINE, 不是只做存储. 即便一个 fact
                # direct similarity 低, 如果 chain (query→entity→fact1→
                # entity→fact2) 链路强, 也应该 boost. 我们 entity-overlap
                # BFS 2-hop (cap +0.10, 跟 ECV 0.15 同级 — 不超过 ECV).
                # Cheap (<5ms), no LLM cost. On failure: silent skip.
                try:
                    from ..nest.path_score import path_score_for_fact as _psf
                    _ps_anchor = {
                        'id': r[0],
                        'content': _ecv_text,
                        'keywords': _ecv_kw,
                        'confidence': float(r[14]) if r[14] is not None else 0.7,
                        'access_count': int(r[10]) if r[10] is not None else 0,
                        'entities_json': None,  # memory_experience 没有 entities_json column
                    }
                    # Build neighbor pool from same query result rows
                    # (path_score reuses them). Cheap to share.
                    _ps_neighbors = []
                    for _ps_other in scored:  # scored = list of (s, row, occ, created_at)
                        _ps_other_row = _ps_other[1]
                        if _ps_other_row[0] == r[0]:
                            continue  # skip self
                        _ps_ne_text = (_ps_other_row[6] or '') + ' ' + (_ps_other_row[8] or '') + ' ' + (_ps_other_row[9] or '')
                        _ps_ne_kw = _ps_other_row[4]
                        try:
                            if isinstance(_ps_ne_kw, str) and _ps_ne_kw:
                                _ps_ne_kw = _json_ecv.loads(_ps_ne_kw)
                            elif not _ps_ne_kw:
                                _ps_ne_kw = None
                        except Exception:
                            _ps_ne_kw = None
                        _ps_neighbors.append({
                            'id': _ps_other_row[0],
                            'content': _ps_ne_text,
                            'keywords': _ps_ne_kw,
                            'confidence': float(_ps_other_row[14]) if len(_ps_other_row) > 14 and _ps_other_row[14] is not None else 0.7,
                            'access_count': int(_ps_other_row[10]) if len(_ps_other_row) > 10 and _ps_other_row[10] is not None else 0,
                            'entities_json': None,
                        })
                    _ps_result = _psf(
                        query=query,
                        anchor=_ps_anchor,
                        neighbor_facts=_ps_neighbors,
                        max_depth=2,
                        decay=0.6,
                        cap=0.10,  # tighter cap than path_score default (0.30) — we're a boost layer on top of ECV
                    )
                    s += _ps_result['boost']
                except Exception:
                    pass  # path_score failure must not break match_experiences
                # Recency tiebreak: use created_at (immutable, set at insert)
                # NOT last_invoked_at — that gets updated post-sort so all
                # rows in this query would tie. created_at sort works for
                # Zep-style "newer entries preferred at same score+occ".
                scored.append((s, r, _occ_v, r[12]))  # created_at as recency
        # v1.16.4: sort by (score DESC, occurrence_count DESC, created_at DESC).
        # Recency = created_at (immutable, set at insert). We do NOT use
        # last_invoked_at here — that's updated post-sort, so within a
        # single query all rows see the same stale value and tiebreak
        # silently fails. created_at is immutable so it actually orders.
        scored.sort(
            key=lambda x: (x[0], x[2], x[3] or ''),
            reverse=True,
        )
        # Strip occ + recency back to 2-tuple for the rest of the handler.
        results = [(s, r) for s, r, _, _ in scored[:top_k]]
        # Update invocation_count for matched experiences
        if results:
            ids = [r[0] for _, r in results]
            placeholders = ','.join('?' * len(ids))
            try:
                self.conn.execute(
                    f"UPDATE memory_experience SET invocation_count = invocation_count + 1, "
                    f"last_invoked_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
                    f"WHERE id IN ({placeholders})",
                    ids,
                )
                self.conn.commit()
            except Exception:
                pass
        out = []
        for _, r in results:
            try:
                tk = json.loads(r[4]) if r[4] else []
                tf = json.loads(r[5]) if r[5] else []
            except Exception:
                tk = []; tf = []
            out.append({
                'id': r[0],
                'namespace': r[1],
                'user_id': r[2],
                'outcome': r[3],
                'trigger_keywords': tk,
                'trigger_fact_ids': tf,
                'action_summary': r[6],
                'context': r[7],
                'reflection': r[8],
                'next_step_hint': r[9],
                'invocation_count': r[10] + 1,  # reflects the +1 we just did
                'last_invoked_at': r[11],
                'created_at': r[12],
                'source_session_id': r[13],
                'importance': r[14],
            })
        return out

    def close(self) -> None:
        """Close the bus SQLite connection (used by CLI teardown).

        v1.13.2 (2026-09-04): safety net — if server is started via CLI and
        bus is garbage-collected before explicit close(), __del__ ensures the
        underlying sqlite3 connection is closed. Without this, server holds
        the WAL writer lock forever and external direct-connect INSERT
        operations fail with 'database is locked' (verified bug 2026-09-04).
        """
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def __enter__(self) -> 'AstorBus':
        """Context manager support — use as `with astor_bus(...) as bus:`.

        v1.13.2 (2026-09-04): server handlers should use this pattern so
        the per-request connection is closed at the end of the request,
        avoiding permanent lock contention with external direct-connect
        writers.
        """
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager cleanup — closes connection on exit."""
        self.close()

    def __del__(self) -> None:
        """Destructor — closes connection if still open.

        v1.13.2 (2026-09-04): last-resort cleanup for handler-created buses
        that never go through a context manager. Without this, every
        server request leaks one open WAL connection.
        """
        try:
            self.close()
        except Exception:
            pass

    def backfill_memory_class(self, dry_run: bool = True) -> dict:
        """v1.15.49 S23: one-shot backfill of memory_class for existing rows.

        Returns dict with counts per kind → mapped_class.
        Idempotent: safe to run multiple times; rows already with a non-default
        memory_class (mental_model / experience / observation) are SKIPPED —
        only rows still on the 'world_fact' default get re-derived. This means
        if an admin manually changed a row to 'mental_model', backfill won't
        clobber it (which is the safe behavior).

        Use dry_run=True to preview (returns the plan without writing).
        Call via:  bus.backfill_memory_class(dry_run=False)
        Or trigger from the server via /v1/backfill_memory_class.
        """
        # Find rows where memory_class is still default 'world_fact' AND
        # the auto-derived class would be something different.
        kind_to_class: dict[str, int] = {}
        for kind_name, mapped in [
            ('rule', 'mental_model'),
            ('decision', 'mental_model'),
            ('user_preference', 'mental_model'),
            ('success_pattern', 'experience'),
            ('failure_pattern', 'experience'),
            ('lesson', 'experience'),
            ('observation', 'observation'),
        ]:
            count = self.conn.execute(
                "SELECT COUNT(*) FROM memory_canonical "
                "WHERE tombstoned = 0 AND kind = ? AND memory_class = 'world_fact'",
                (kind_name,),
            ).fetchone()[0]
            if count > 0:
                kind_to_class[kind_name] = count
        result = {
            'candidates_by_kind': kind_to_class,
            'total_to_update': sum(kind_to_class.values()),
            'dry_run': dry_run,
        }
        if dry_run:
            return result
        with self.transaction() as c:
            for kind_name in kind_to_class:
                c.execute(
                    "UPDATE memory_canonical SET memory_class = ? "
                    "WHERE tombstoned = 0 AND kind = ? AND memory_class = 'world_fact'",
                    (
                        'mental_model' if kind_name in ('rule', 'decision', 'user_preference')
                        else 'experience' if kind_name in ('success_pattern', 'failure_pattern', 'lesson')
                        else 'observation',
                        kind_name,
                    ),
                )
        return result


    def resolve_conflicts(
        self,
        new_fact_id: int,
        new_kind: str,
        new_user_id: str | None,
        new_entities_json: str | None,
        new_content: str,
        soft_decay: bool = True,
        decay_factor: float = 0.5,
    ) -> list[dict]:
        # v1.16.34 fix: validate decay_factor range. >1 would BOOST the
        # older fact (wrong direction for conflict resolution). <0 would
        # invert importance (corrupted data). Clamp to [0.0, 1.0].
        if soft_decay and (decay_factor < 0.0 or decay_factor > 1.0):
            decay_factor = max(0.0, min(1.0, decay_factor))
        """v1.16.34: per-coordinate gating for bi-temporal cascade.

        Inspired by RPMem paper (arxiv 2609.23466, 复旦 + 阿里 Qwen):
        rather than hard-invalidate older facts (v1.16.33 behavior),
        apply soft decay per-coordinate so old facts remain queryable
        but de-prioritized in recall ranking.

        Article reference: '同领域事件的写入模式相似度为 0.872, 跨领域为
        0.784; 一次更新后, 同领域旧来源的贡献存留为 0.458, 跨领域为 0.818'.

        Two modes:
        - soft_decay=True (default, RPMem-style): older fact's importance
          is multiplied by decay_factor (default 0.5) and metadata gets
          'gated_by' / 'gate_reason' fields. fact is NOT tombstoned.
        - soft_decay=False (legacy): older fact's valid_until is set to NOW
          (hard bitemporal invalidation, v1.16.33 behavior).

        Returns: list of gated (or invalidated) fact_ids with metadata.
        Each entry: {fact_id, mode: 'gated'|'invalidated', old_importance,
                      new_importance, shared_entities}
        """
        if new_kind not in ('user_correction', 'correction', 'pushback',
                            'fact_update', 'user_preference', 'decision',
                            'success_pattern'):
            return []

        # Parse new entities
        try:
            new_ents = json.loads(new_entities_json) if new_entities_json else []
        except Exception:
            new_ents = []
        new_ent_types = {str(e.get('type', '')) for e in new_ents if isinstance(e, dict)}
        new_ent_values = {str(e.get('value', '')) for e in new_ents if isinstance(e, dict)}
        if not (new_ent_types or new_ent_values):
            return []

        # Find candidate old facts
        invalidated = []
        with self.transaction() as c:
            _now = datetime.utcnow().isoformat() + 'Z'
            for row in c.execute(
                "SELECT id, kind, content, user_id, entities_json, valid_until "
                "FROM memory_canonical "
                "WHERE tombstoned = 0 "
                "  AND id != ? "
                "  AND kind IN ('user_preference', 'decision', 'user_correction', 'success_pattern') "
                "  AND (user_id = ? OR user_id IS NULL) "
                "  AND valid_until IS NULL",
                (new_fact_id, new_user_id),
            ):
                _old_id, _old_kind, _old_content, _old_user_id, _old_entities, _old_valid_until = row
                try:
                    _old_ents = json.loads(_old_entities) if _old_entities else []
                except Exception:
                    _old_ents = []
                _old_types = {str(e.get('type', '')) for e in _old_ents if isinstance(e, dict)}
                _old_values = {str(e.get('value', '')) for e in _old_ents if isinstance(e, dict)}
                # entity overlap? Both type AND value must overlap
                # (e.g. type=topic alone is too broad - every fact has
                # topic entities; need type+value pair match).
                _shared_types_values = {(t, val) for t, val in
                                     ((e.get('type'), e.get('value'))
                                      for e in new_ents if isinstance(e, dict))
                                     if t and val} & \
                                    {(t, val) for t, val in
                                     ((e.get('type'), e.get('value'))
                                      for e in _old_ents if isinstance(e, dict))
                                     if t and val}
                if not _shared_types_values:
                    continue
                # Resolve conflict. v1.16.34: gating-style by default
                # (RPMem per-coordinate preservation pattern).
                _row_old = c.execute(
                    "SELECT importance, metadata FROM memory_canonical WHERE id = ?",
                    (_old_id,),
                ).fetchone()
                _old_imp = float(_row_old[0]) if _row_old and _row_old[0] is not None else 0.5
                _old_meta_str = _row_old[1] if _row_old and _row_old[1] else ''
                try:
                    _old_meta = json.loads(_old_meta_str) if _old_meta_str else {}
                except Exception:
                    _old_meta = {}
                if soft_decay:
                    # Soft gating: keep fact alive, multiply importance
                    # by decay_factor, record gate metadata. The fact
                    # still appears in recall but ranks lower.
                    _new_imp = round(_old_imp * decay_factor, 4)
                    _gate_meta = {
                        **(dict(_old_meta) if isinstance(_old_meta, dict) else {}),
                        'gated_by': new_fact_id,
                        'gate_reason': f'soft-decay gated by fact {new_fact_id} kind={new_kind} (RPMem-style)',
                        'gate_decay_factor': decay_factor,
                        'gate_at': _now,
                    }
                    c.execute(
                        "UPDATE memory_canonical "
                        "SET importance = ?, metadata = ? "
                        "WHERE id = ?",
                        (_new_imp, json.dumps(_gate_meta, ensure_ascii=False), _old_id),
                    )
                    if c.rowcount > 0:
                        invalidated.append({
                            'fact_id': _old_id,
                            'mode': 'gated',
                            'old_importance': _old_imp,
                            'new_importance': _new_imp,
                            'shared_entities': list(_shared_types_values),
                            'reason': f'gated by fact {new_fact_id} (kind={new_kind})',
                        })
                else:
                    # Legacy: hard bitemporal invalidation
                    c.execute(
                        "UPDATE memory_canonical "
                        "SET valid_until = ?, invalidated_at = ?, "
                        "    invalidated_by = ?, invalidated_reason = ? "
                        "WHERE id = ? AND valid_until IS NULL",
                        (_now, _now, new_fact_id,
                         f'auto-resolved by conflict_resolver: new fact {new_fact_id} kind={new_kind} supersedes this {new_kind}',
                         _old_id),
                    )
                    if c.rowcount > 0:
                        invalidated.append({
                            'fact_id': _old_id,
                            'mode': 'invalidated',
                            'shared_entities': list(_shared_types_values),
                            'reason': f'superseded by fact {new_fact_id} (kind={new_kind})',
                        })
        return invalidated

    def apply_recall_aware_decay(
        self,
        hit_fact_ids: list[int],
        decay_factor_unhit: float = 0.95,
        boost_factor_hit: float = 1.05,
        max_importance: float = 1.0,
        days_unhit_threshold: int = 90,
    ) -> dict:
        """v1.16.34: RPMem-inspired recall-aware importance adjustment.

        Article reference (RPMem paper): "同领域事件的写入模式相似度为
        0.872, 跨领域为 0.784; 一次更新后, 同领域旧来源的贡献存留为 0.458,
        跨领域为 0.818".

        Two actions:
        1. HIT facts (in hit_fact_ids): importance *= boost_factor_hit
           (cap at max_importance). Justification: the system is
           actively retrieving this fact; preserve it longer.
        2. UNHIT facts (active for > days_unhit_threshold days and
           last_confirmed_at < cutoff): importance *= decay_factor_unhit.
           These are noise accumulating.

        Returns: dict with hit_count, decayed_count, boosted_count.
        """
        import datetime as _dec_dt
        _now = _dec_dt.datetime.now(_dec_dt.timezone.utc).isoformat()
        _cutoff = (_dec_dt.datetime.now(_dec_dt.timezone.utc)
                   - _dec_dt.timedelta(days=days_unhit_threshold)).isoformat()
        hit_set = set(int(h) for h in hit_fact_ids) if hit_fact_ids else set()
        boosted_count = 0
        decayed_count = 0
        # v1.16.92: 续期用的新到期时间 (now + TTL)
        try:
            from ..nest.scope_policy import DEFAULT_TTL_DAYS as _ttl
            _renewed_expiry = (
                _dec_dt.datetime.now(_dec_dt.timezone.utc)
                + _dec_dt.timedelta(days=int(_ttl))
            ).isoformat().replace("+00:00", "Z")
        except Exception:
            _renewed_expiry = (
                _dec_dt.datetime.now(_dec_dt.timezone.utc)
                + _dec_dt.timedelta(days=30)
            ).isoformat().replace("+00:00", "Z")
        with self.transaction() as c:
            # v1.16.34 fix: materialize SELECT rows first. Re-using the
            # same cursor for UPDATE inside the loop invalidates the
            # SELECT iterator (sqlite3 Cursor semantics). fetchall()
            # snapshots the rows so we can safely run UPDATEs in the loop.
            _rows_snapshot = c.execute(
                "SELECT id, importance, last_confirmed_at, created_at "
                "FROM memory_canonical "
                "WHERE tombstoned = 0 AND valid_until IS NULL",
            ).fetchall()
            for _id, _imp, _last_conf, _created in _rows_snapshot:
                _imp = float(_imp) if _imp is not None else 0.5
                if _id in hit_set:
                    _new_imp = min(max_importance, round(_imp * boost_factor_hit, 4))
                    # v1.16.92: 临时层 fact 被召回确认时**续期**。
                    # 这是整个 scope 机制的安全阀: 只要一条 fact 还在被
                    # 用, 它就不会过期 —— 所以"用户时区是 MDT"这种说一次
                    # 就再也不提的稳定事实, 只要还在被召回就一直是活的;
                    # 而真正过期的只有"写进来之后从来没被用到过"的那些。
                    #
                    # expires_at 只对 scope_type='short_term' 且已有
                    # expires_at 的行生效; long_term 的 expires_at 是
                    # NULL (永久), 不动。
                    # 总是更新, 不看 importance 变没变: importance 有 1.0
                    # 上限, 一条被反复召回的 fact 会顶在上限上, 那时
                    # _new_imp == _imp, 原来的 `if _new_imp != _imp` 会
                    # 跳过整条 UPDATE —— 于是 access_count 不再增长,
                    # expires_at 也不再续期, 一条正在被频繁使用的 fact
                    # 反而会过期。
                    if True:
                        c.execute(
                            "UPDATE memory_canonical "
                            "SET importance = ?, last_confirmed_at = ?, access_count = access_count + 1, "
                            "    expires_at = CASE "
                            # v1.17.44: do not renew an inactive fact.
                            #
                            # The renewal is the safety valve that keeps a
                            # fact alive as long as it is being used -- and
                            # that is exactly wrong for a fact the user
                            # reported as not working: the fact that fed a
                            # failed answer is the one most likely to be
                            # recalled again. Without this a demoted fact
                            # would be renewed forever and never age out.
                            "      WHEN scope_type = 'short_term' AND expires_at IS NOT NULL "
                            "           AND status != 'inactive' "
                            "      THEN ? ELSE expires_at END "
                            "WHERE id = ?",
                            (_new_imp, _now, _renewed_expiry, _id),
                        )
                        boosted_count += 1
                else:
                    # v1.16.34 fix: NULL last_confirmed_at means "never
                    # confirmed" — don't decay (the fact is brand new, we
                    # haven't established a recall trail yet). Only decay
                    # when last_confirmed_at was set AND is older than cutoff.
                    _is_old_enough = (_last_conf is not None and _last_conf < _cutoff)
                    if _is_old_enough and _imp > 0.1:
                        _new_imp = round(_imp * decay_factor_unhit, 4)
                        # v1.16.34 fix: don't let importance drop below 0.1
                        # floor (otherwise a very small decay_factor could
                        # kill a fact's importance to ~0 in one call).
                        if _new_imp != _imp and _new_imp >= 0.1:
                            c.execute(
                                "UPDATE memory_canonical "
                                "SET importance = ? WHERE id = ?",
                                (_new_imp, _id),
                            )
                            decayed_count += 1
        return {
            'hit_count': len(hit_set),
            'boosted_count': boosted_count,
            'decayed_count': decayed_count,
            'decay_factor_unhit': decay_factor_unhit,
            'boost_factor_hit': boost_factor_hit,
            'days_unhit_threshold': days_unhit_threshold,
        }


# Module-level singleton (lazy init)
_astor_bus_singleton: AstorBus | None = None
_astor_bus_lock = threading.Lock()


def astor_bus(
    db_path: Path | None = None,
    tier: str | None = None,
    user_id: str | None = None,
) -> AstorBus:
    """
    Get or create a bus handle.

    2026-08-15 ship: backward-compat path REMOVED. The legacy single-file
    fallback (auto-creating ASTOR_DIR/astor_bus.db) was removed because it
    silently regenerated a root db that bypasses 3-tier × 3-store ACL.
    Callers MUST now explicitly pass `tier='public'|'source'|'private'`
    (and `user_id=<id>` for private).

    Args:
        db_path:  override the sqlite file path (testing only)
        tier:     'public' / 'source' / 'private' — REQUIRED
        user_id:  required when tier='private'

    Returns:
        AstorBus connected to the resolved db file.

    Raises:
        ValueError if tier is None.
    """
    from .._internal.acl_layout import get_db_path as _gdp
    from .._internal.acl import astor_check_read, astor_check_write, PermissionError_

    if tier is None:
        raise ValueError(
            "astor_bus() requires tier='public'|'source'|'private'. "
            "The legacy single-file fallback was removed 2026-08-15; "
            "see migrate_root_legacy_to_3tier.py for migration context."
        )
    # 2026-08-16 strict-privacy ship: opening bus requires READ access
    # (a read-grant covers read; a write-grant also covers read). Write
    # authorization is checked separately at write time, since read
    # endpoints (e.g. /v1/read) don't need write permission.
    astor_check_read(tier, user_id)
    if tier == 'private':
        try:
            astor_check_write(tier, user_id)
        except PermissionError_:
            # Read-grant holders pass through — caller may still get an
            # error at write time, but opening the bus for read is OK.
            pass
    if tier == "private" and user_id is None:
        raise ValueError("astor_bus(tier='private') requires user_id")
    target = db_path if db_path is not None else _gdp(tier, "bus", user_id)
    # v1.10.4: singleton per (tier, user_id, db_path). Previously every
    # /v1/read built a fresh AstorBus — each one opens a new sqlite3
    # connection (~5ms) and re-runs schema probes (~10ms cold) and
    # can't share any per-instance cache. Cache by key like astor_lex
    # does, so the same DB is reused across requests.
    if db_path is not None:
        return AstorBus(target)
    key = (tier, user_id, str(target))
    global _BUS_SINGLETONS
    if _BUS_SINGLETONS is None:
        _BUS_SINGLETONS = {}
    with _BUS_LOCK:
        inst = _BUS_SINGLETONS.get(key)
        if inst is not None:
            # v1.16.92: mark it as process-shared. The server's request
            # teardown closes the handles a request touched; closing a
            # shared handle would pull the connection out from under a
            # concurrent request that is using the same instance.
            inst._shared = True
            return inst
        # v1.13.2 (2026-09-04): hold _BUS_LOCK while constructing the
        # instance so two concurrent requests for the same key cannot
        # both run AstorBus._open() in parallel (which would deadlock
        # on astor_init_schema's write lock — "database is locked").
        inst = AstorBus(target)
        inst._shared = True
        _BUS_SINGLETONS[key] = inst
        return inst


def astor_bus_for(tier: str, user_id: str | None = None) -> AstorBus:
    """
    Explicit 9-db layout accessor. Always uses the layout-derived path;
    raises PermissionError_ if ACL denies access.

    Examples:
        astor_bus_for('public')
        astor_bus_for('source')           # admin only
        astor_bus_for('private', 'alice') # alice's own db (or admin)
    """
    return astor_bus(db_path=None, tier=tier, user_id=user_id)


# v1.10.4: singleton cache for astor_bus (analogous to astor_nest fix).
import threading as _thr
_BUS_SINGLETONS: dict | None = None
_BUS_LOCK = _thr.Lock()


def _get_or_create_singleton(path: Path) -> AstorBus:
    """Backward-compat singleton for legacy astor_bus() callers."""
    global _astor_bus_singleton
    with _astor_bus_lock:
        if _astor_bus_singleton is None:
            _astor_bus_singleton = AstorBus(Path(path))
        return _astor_bus_singleton


def astor_reset_bus() -> None:
    """Reset the singleton (for testing).

    v1.16.62: also clear the per-key _BUS_SINGLETONS dict so test
    fixtures that monkeypatch ASTOR_DIR to a tmpdir can fully release
    the tmpdir (each cached AstorBus holds an open SQLite connection
    that file-locks the .db on Linux + Windows). Without this, test
    teardown fails with OSError: [Errno 39] Directory not empty on
    Linux CI when /tmp/<tmpdir> still has .db-wal / .db-shm files
    open.
    """
    global _astor_bus_singleton, _BUS_SINGLETONS
    with _astor_bus_lock:
        if _astor_bus_singleton is not None:
            try:
                _astor_bus_singleton.close()
            except Exception:
                pass
        _astor_bus_singleton = None
        if _BUS_SINGLETONS is not None:
            for _inst in list(_BUS_SINGLETONS.values()):
                try:
                    _inst.close()
                except Exception:
                    pass
            _BUS_SINGLETONS.clear()


__all__ = ["AstorBus", "AstorEvent", "astor_bus", "astor_bus_for", "astor_reset_bus"]