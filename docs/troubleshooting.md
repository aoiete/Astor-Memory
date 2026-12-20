# Troubleshooting

> Common errors and fixes for Astor-Memory.

If your error isn't here, file an issue at https://github.com/aoiete/Astor-Memory/issues with:
- Output of `am doctor`
- Output of `am --version`
- Reproducible steps

---

## Table of contents

1. [Installation errors](#installation-errors)
2. [Initialization errors](#initialization-errors)
3. [Write errors](#write-errors)
4. [Read errors](#read-errors)
5. [Performance issues](#performance-issues)
6. [LLM provider errors](#llm-provider-errors)
7. [Migration errors](#migration-errors)
8. [Diagnostic commands](#diagnostic-commands)

---

## Installation errors

### `pip install astor-memory` fails with "No matching distribution"

Python version too old. Astor-Memory requires Python ≥ 3.10.

```bash
python --version  # check current version
python3.10 -m venv ~/.astor-venv
source ~/.astor-venv/bin/activate
pip install astor-memory
```

### `ImportError: No module named 'fastembed'` after install

Optional dependency not installed. The base install pulls `fastembed` for embeddings; if you used `--no-deps`, you need to install it manually.

```bash
pip install fastembed
```

### `OSError: [WinError 5] Access is denied` on Windows

File lock. Close any process that has `~/.astor/*.db` open (e.g. another terminal, a SQLite browser).

```powershell
# Find what's locking
Get-Process | Where-Object {$_.Path -like "*astor*"}

# Kill it
Stop-Process -Id <PID> -Force
```

### Install fails on Linux with "missing wheel for fastembed"

fastembed requires a C compiler for some platforms. Install build tools:

```bash
# Ubuntu/Debian
sudo apt install build-essential python3-dev

# Fedora
sudo dnf install gcc python3-devel
```

---

## Initialization errors

### One node shows two peer_ids (identity split across directories)

**Symptom:** `GET /v1/peer/identity` returns a different `peer_id` than
the one your peers know, or the node's data "disappears" after a
restart.

**Cause:** `install.json` stored a **relative** `astor_dir` (e.g.
`.astor`). A relative path resolves against whatever cwd the process
started in, so starting the server from the source checkout and from
the home directory produced two different runtime directories — and
therefore two identities.

**Fix:** store an absolute path. `am init` now does this automatically
(`resolve_install_dir`), but a directory written by an older version
still needs a one-time repair:

```bash
# check what is stored
cat ~/.astor/install.json

# rewrite astor_dir as an absolute path
python - <<'PY'
import json, pathlib
p = pathlib.Path.home() / '.astor' / 'install.json'
cfg = json.loads(p.read_text())
cfg['astor_dir'] = str(pathlib.Path(cfg['astor_dir']).resolve())
p.write_text(json.dumps(cfg, indent=2))
print(cfg['astor_dir'])
PY
```

Then restart the server and confirm `peer_id` is unchanged. Moving the
runtime directory is safe **if `identity/` moves with it** — `peer_id`
is read from `identity/peer_id`, not recomputed. Set `ASTOR_DIR` (or
`ASTOR_HOME`) explicitly for any service, scheduled task, or script
that starts the server, so the path never depends on the cwd.

### `am init` fails with "Permission denied"

Default path `~/.astor/` not writable. Either:

```bash
# Option 1: fix permissions
chmod 700 ~/
mkdir ~/.astor
chmod 700 ~/.astor

# Option 2: use custom path
export ASTOR_HOME=/path/to/writable/dir
am init
```

### `am init` fails with "Database is locked"

Another `am` process is running. Find and stop it:

```bash
# Unix
ps aux | grep "am " | grep -v grep

# Windows
Get-Process | Where-Object {$_.ProcessName -like "*am*"}
```

### `am init` succeeds but `am doctor` shows "bus: NOT INITIALIZED"

DB files created but not initialized (no schema applied). `am init` takes
no arguments — there is no `--force`. Re-run plain `am init` against the
same `ASTOR_DIR`; it re-runs schema migration and existing data is
preserved.

---

## Write errors

### `MemoryWriteError: write failed`

Generic write failure. There is no `am write --verbose` flag — re-run the
plain command and read the traceback / server log.

Common causes:
- Disk full
- SQLite DB corrupted (see below)
- LLM provider timeout

### `sqlite3.OperationalError: database is locked`

Concurrent write contention. Astor-Memory serializes writes via SQLite WAL mode; this error means another process has a write transaction open.

Fix: find the process holding the write transaction and stop it. There is
no `am doctor --verbose` and no `am serve --restart`; the server is started
as `python -m astor_memory.server --port 7803`.

If a previous `am write` was killed mid-write, the DB may be in a locked
state. Restart:

```bash
# stop every process touching ASTOR_DIR, then:
python -m astor_memory.server --port 7803
```

### `MemoryWriteError: tier 'private' requires user_id`

You wrote to `tier=private` without specifying which user. Either:

```python
write("alice's preference", tier="private", user_id="alice")
```

Or pass an explicit tier on the write itself. There is no `tiers.default`
config key — see [Config keys that actually exist](#config-keys-that-actually-exist).

---

## Read errors

### `read()` returns empty list when I know the fact exists

Four common causes:

1. **Wrong tier**: the fact is in `tier=private` but you're reading `tier=public`. Specify:
   ```python
   hits = read("query", tier="private", user_id="alice")
   ```

2. **Wrong user_id**: in multi-user mode, you must specify which user's private DB to read.

3. **Score below threshold**: default threshold is 0.3. Lower it:
   ```python
   hits = read("query", min_score=0.1)
   ```

4. **Decayed out**: if the fact was old + rarely accessed, decay may have lowered its score below threshold. Try `read("query", bypass_decay=True)`.

### `read()` is slow (>100 ms for 5 K docs)

Three causes:

1. **High top_k**: `read("query", top_k=100)` is 20x slower than `top_k=5`. Use the smallest `top_k` that meets your need.

2. **Cold cache**: first query after restart is slower. Subsequent queries hit NumPy cache.

3. **Large `astor_nest.db`**: > 50 K docs triggers brute-force scaling. There is
   no `am compact` subcommand — pruning/merging is driven by the lifecycle
   config keys and the REST endpoints (`/v1/merge/find`, `/v1/merge/apply`).
   HNSW is deferred to v2.0.

### Citations don't verify

The fact was updated (new `revision_id`) or pruned. There is no `am verify`
subcommand — re-read the fact and compare `references` (latest revision) to
the reference you hold.

---

## Performance issues

### `am doctor` shows slow forge (latency > 2 seconds)

LLM provider is slow. Provider selection is env-driven (see
[LLM provider errors](#llm-provider-errors)) — there are no `llm.provider`
or `llm.model` config keys. Either:

1. Switch provider by exporting the matching `*_API_KEY` env var.
2. Use a local model: run Ollama and set `OLLAMA_HOST`.
3. Use a faster model: `ASTOR_LLM_MODEL=<model>`.

### Disk usage growing unbounded

There is no `am compact` subcommand. Prune/merge via the REST endpoints
(`/v1/merge/find`, `/v1/merge/apply`) and the lifecycle config keys below.

### `astor_nest.db` getting too large (> 1 GB)

You have many near-duplicate facts. Find and merge them:

```bash
curl -X POST http://127.0.0.1:7803/v1/merge/find   -H 'Content-Type: application/json' -d '{}'
curl -X POST http://127.0.0.1:7803/v1/merge/apply -H 'Content-Type: application/json' -d '{"threshold": 0.85}'
```

This consolidates cosine-similar facts. Expect 30-50% size reduction.

### Config keys that actually exist

`am config set` writes **any** key you give it, without validating it —
so a typo silently does nothing. The keys the code actually reads come from
`config.py::_default_config`:

```yaml
astor_dir
astor_*_path                     # per-store DB paths
embedding.model
extract_mode
rate_limits.*
memory_thresholds.*
lifecycle.compact_frequency_hours
lifecycle.recency_half_life_days
lifecycle.long_gap_thin_days
dedup.*
recall.top_k
recall.ranking_weights
skill_timeouts.*
admin_lock_path
```

Keys that look plausible but are **dead** (nothing reads them): `tiers.default`,
`llm.provider`, `llm.model`, `forge.max_concurrent`, `forge.timeout_seconds`,
`bus.retention_days`, `lifecycle.auto_compact`.

---

## LLM provider errors

### `AuthenticationError: invalid api_key`

API key not set or wrong. Check:

```bash
echo $OPENAI_API_KEY  # should print a key starting with sk-
```

If empty, set it and restart the server.

Astor-Memory reads provider credentials from env vars
(`forge/llm_extract.py::PROVIDER_ENV_KEYS`): `OPENAI_API_KEY`,
`ANTHROPIC_API_KEY`, **`GOOGLE_API_KEY`** (the gemini provider does *not*
read `GEMINI_API_KEY`), `DEEPSEEK_API_KEY`, `ZHIPU_API_KEY`,
`MINIMAX_API_KEY` (provider `m3`), `OLLAMA_HOST`, plus `OPENAI_BASE_URL`
and `ASTOR_LLM_MODEL` as optional overrides.

### `RateLimitError: rate limit exceeded`

Provider rate limit hit. Two fixes:

1. **Use a different provider**: export a different provider's `*_API_KEY`.
2. **Throttle writes**: there is no `forge.max_concurrent` config key —
   throttle at the caller, or use the `rate_limits.*` config keys.

### `TimeoutError: forge took too long`

LLM call > 30 seconds. There is no `forge.timeout_seconds` config key —
use a faster model (`ASTOR_LLM_MODEL`) or switch provider.

---

## Migration errors

### `migrate_from_mem0()` reports zero memories migrated

Your mem0 client credentials are read-only, or your `user_id` filter
does not match any users. Verify with:

```python
from mem0 import MemoryClient
client = MemoryClient(api_key="<key>")
print(client.list_users())  # should list your user_ids
```

Then re-run with the matching `user_id` field on each `write()` call.

### `migrate_from_letta()` crashes with `sqlite3.OperationalError`

Letta's `blocks` table does not exist if you are on Letta < 0.5. Run
the latest Letta version first, or fall back to a direct SQL query
against your Letta PostgreSQL DB and emit `astor_write` calls manually.

### `migrate_from_chroma()` raises "embedding dimension mismatch"

Astor-Memory defaults to `BAAI/bge-base-en-v1.5` (768 dim). If your
Chroma collection was built with a different model, omit the
`embedding` arg:

```python
write(doc, user_id=user_id, metadata={...})  # no embedding= arg
```

Astor re-embeds with the configured model on first recall.

### Source row count higher than Astor-Memory row count

Some rows are intentionally filtered out: bot-binding tables, audit
logs, runtime state. See
[`docs/migration.md`](./migration.md) § "Pitfall 6: Importing
bot-bound data as facts" for the canonical skip list.

### Import cutover broke my code

If you used the bulk `astor-migrate-imports` style rewrite on a
non-trivial codebase, advanced call patterns (e.g. async writes,
custom event hooks, plugin loaders) may not map 1:1. Review the diff
and call sites that use features beyond simple `write()` / `read()`.

Check [`docs/migration.md`](./migration.md#side-by-side-reference) for the full mapping table. Common gotchas:

| Old | New |
|---|---|
| `auto_route_v2.write_async(...)` | `await write_async(...)` (now an `async def`) |
| `auto_route_v2.read_user(query, user_id)` | `read(query, user_id=user_id)` |
| `auto_route_v2.delete(fact_id)` | `am.delete(fact_id)` (CLI; no Python API for delete in v1.0 — soft-delete via new revision only) |

---

## ACL & permission errors

### `403 cross_user_forbidden` on a private-tier read/write

You're trying to access another user's private DB. By design:

- **Regular `user` role** can only access their own `private_<self>`.
  Cross-user reads/writes are denied.
- **`admin` role** (power user per plan §2624) can cross-read for support
  purposes. Cross-writes are also allowed but you should write an
  `astor_audit` row documenting the moderation event.
- **`first_admin` role** (the system root, user_id='admin' alias) can
  access any user's private DB.

If you got `403` and believe you should have access, check:

```bash
# What role is your user?
am platform list-users  # → look up your user_id's role
```

If you're missing an admin role, ask the first_admin to promote you:

```bash
am bot promote <your_user_id>  # first_admin only
```

### `403 permission_denied` after working fine for days

This is `astor_check_*` failing from inside a route handler. Either:

- The route is being called with a stale `body.user` (some upstream code
  cached a default value)
- The user's `bot-binding.db user_meta.role` was changed and is now denied
- A tier mismatch: you're calling with `tier='private'` from a request
  that should be `tier='public'`

Check the server log:

```bash
tail -50 ~/.astor/logs/astor_server.log  # Linux/Mac
# or
Get-Content $ASTOR_DIR (runtime)\logs\astor_server.log -Tail 50  # PowerShell
```

<!-- TODO verify: the log path `<ASTOR_DIR>/logs/astor_server.log` could not be
confirmed against the source. Check where the server actually writes its log
before relying on these commands. -->

The `astor_check_*` failure detail includes the actor, role, tier, and
target user_id — that tells you which constraint fired.

### `sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that same thread` (Flask server only)

You're running v1.1.0 or earlier. Upgrade to **v1.1.1 or later** — the
fix adds `check_same_thread=False` to `bot_binding._connect()` because
Flask is multi-threaded and the ACL `before_request` hook now reads
`bot-binding.db` from worker threads.

Quick check:

```bash
am --version  # should print 1.1.1 or later
```

If you can't upgrade immediately, run the Flask server in single-threaded
mode:

```bash
flask --app astor_memory.server run --port 7803 --without-threads
```

### Health endpoint returns `403`

`/v1/health` should always return 200 for status monitoring. If you're
seeing 403 after the v1.1.1 ACL fix, restart the server so the new
`before_request` code is loaded — older worker threads may still have
the old ACL bind.

```bash
python $ASTOR_DIR (runtime)\restart.py restart
```

<!-- TODO verify: `restart.py` could not be confirmed to exist in the runtime
tree. Check whether a restart helper ships before relying on this. -->

---



### `am doctor` — overall health

```bash
am doctor
```

Output:

```
bus:   OK (1,247 events, 12 MB)
forge: OK (provider=openai, latency=320ms)
nest:  OK (847 docs, 5 KB vector cache)
```

`am doctor` has **no** `--verbose` and **no** `--repair` flag. The following
commands described in older versions of this document do **not** exist — the
`am` CLI has no `verify`, `compact`, `inspect`, `logs`, `benchmark`, `serve`
or `server` subcommand:

- `am doctor --verbose` / `am doctor --repair`
- `am verify <ref>`
- `am compact [...]`
- `am inspect <reference>`
- `am logs [--tail|--level|--since]`
- `am benchmark [...]`
- `am serve --restart` / `am server stop|start`

For fact-level debugging use `GET /v1/fact/<id>/provenance` and
`GET /v1/fact/<id>/lineage`; for server activity use the server log and
`GET /v1/audit/health`. Start the server with
`python -m astor_memory.server --port 7803`.

---

## Next

- [`docs/api.md`](./api.md) — full REST endpoint reference
- [`docs/faq.md`](./faq.md) — frequently asked questions
- [`docs/contributing.md`](./contributing.md) — for contributors
- [`README.md`](../README.md) — quickstart and overview
