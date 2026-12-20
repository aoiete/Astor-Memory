# FAQ

> Frequently asked questions about Astor-Memory.

If your question isn't here, check [`docs/troubleshooting.md`](./troubleshooting.md) for error-specific help, or [`docs/architecture.md`](./architecture.md) for deep design explanations.

---

## General

### What is Astor-Memory?

A self-owned memory system for AI agents. Three stores (event log + fact extractor + vector store), three tiers (public / source / private × N), pure Python, no vendor lock-in.

### Why not just use RAG?

RAG is one component of memory — the retrieval part. Astor-Memory adds:
- Append-only event log (audit trail)
- LLM fact extraction (raw → structured)
- Revision tracking (no silent overwrites)
- Per-user ACL (isolation)
- Lifecycle evolution (decay, merge, promote)

RAG-only is fine for read-only knowledge bases. For agents that write and evolve their own memory, you need more.

### Why not use Letta / mem0 / PowerContext?

See [`README.md`](../README.md#why-we-built-this) for the full comparison. Short version: each of those forces a trade-off (heavy runtime, cloud coupling, pre-1.0 status, etc.) that we weren't willing to accept.

### Is this production-ready?

Astor-Memory is past v1.0 — the current release is tracked in
`CHANGELOG.md` and `astor_memory.__version__`.

For production use: pin the version you are deploying (see `CHANGELOG.md`
for the current one) and set up `am doctor` monitoring. To migrate from
another memory stack, see the [migration guide](./migration.md).

---

## Installation

### Python version?

Python 3.10 or higher, lower than 3.15 (`requires-python = ">=3.10,<3.15"`
in `pyproject.toml`). The classifiers list 3.10, 3.11, 3.12, 3.13 and 3.14.

### Install footprint?

< 50 MB. Compare to:
- chromadb: ~80 MB
- transformers + torch: ~3 GB
- Heavy proprietary memory SDKs (varies, typically 100-300 MB)

### Does it work on Windows / macOS / Linux?

Yes. We test on Ubuntu 24.04 (primary CI), macOS 14, and Windows 11. The
codebase uses `pathlib.Path` everywhere, no shell-specific assumptions.
Linux/macOS use `scripts/install.sh`; Windows uses `scripts/install.ps1`.

### Can I install without admin / sudo?

Yes. Use a venv:

```bash
python -m venv ~/.astor-venv
source ~/.astor-venv/bin/activate  # or Windows equivalent
pip install astor-memory
```

### One-shot install on Linux / macOS

Use the bundled install script (handles venv creation, GitHub fetch,
data-dir init, and PATH setup in one step):

```bash
curl -fsSL https://raw.githubusercontent.com/<repo_owner>/<repo_name>/main/scripts/install.sh | bash
# or with a specific version
curl -fsSL https://raw.githubusercontent.com/<repo_owner>/<repo_name>/main/scripts/install.sh | bash -s v1.13.1
# interactive (prompts for data dir)
./scripts/install.sh
# non-interactive (CI/automation)
./scripts/install.sh --non-interactive
# custom data directory
./scripts/install.sh --dir /opt/astor/data
```

### One-shot install on Windows

Use the bundled PowerShell script:

```powershell
# From GitHub raw (one-liner)
iwr -useb https://raw.githubusercontent.com/<repo_owner>/<repo_name>/main/scripts/install.ps1 | iex
# Or local
.\scripts\install.ps1
.\scripts\install.ps1 v1.13.1
.\scripts\install.ps1 -NonInteractive
.\scripts\install.ps1 -Dir 'D:\astor\data'
```

### How do I uninstall?

```bash
# Linux/macOS
./scripts/install.sh --uninstall [--dir <path>]

# Windows
.\scripts\install.ps1 -Uninstall [-Dir <path>]
```

Or just `rm -rf <ASTOR_HOME>` — the data dir and the venv under `.venv/`
are fully self-contained.

### Where is the data directory? Can I change it?

The data directory is resolved by `astor_memory` itself, not by the
install script:

- Default: `<source>/../Astor-Data` — a sibling of the source checkout
  (older installs used the directory name `Astor-Memory-Runtime`).
- `ASTOR_DIR` (or the legacy `ASTOR_HOME`) env var overrides it.
- `install.json` records the resolved `astor_dir` (always absolute).
- `~/.astor` is only a **legacy fallback** for older installs.

The install script also accepts `--dir` / `-Dir` for one-off overrides.

---

## Usage

### Where does Astor-Memory store data?

Default: `<source>/../Astor-Data` (see the resolution order above).

Layout — the real 9-DB layout from `_internal/acl_layout.py`:

```
<ASTOR_DIR>/
├── config.yaml                       # user config
├── identity/                         # peer_id, keypair, relationships
├── public/memory/
│   └── astor_bus_public.db           # events + candidates + canonical + audit
├── source/memory/
│   └── astor_bus_source.db
├── users/<user>/memory/
│   └── astor_bus_<user>.db           # per-user private DBs
├── astor_audit.db
└── astor_grants.db
```

Alongside the `astor_bus_*.db` files there are the matching
`astor_nest_*.db` (vector embeddings) and `astor_lex_*.db` (lexical index)
files per tier/user — 9 DBs in the default single-user layout.

### How do I back up Astor-Memory?

The whole `<ASTOR_DIR>` tree is the source of truth — copy it. In
particular:
- `public/memory/`, `source/memory/`, `users/<u>/memory/` — the DBs
- `identity/` — `peer_id` + keypair (losing it changes your peer identity)
- `config.yaml` and `install.json`

To restore, put the tree back and start the server against the same
`ASTOR_DIR`.

Extraction caches can be deleted without data loss (extraction re-runs on
the next write).

### Can I use multiple LLM providers?

Yes — via the provider env vars, not via a Python `configure()` /
`write(llm_provider=...)` call. There is no top-level `write`/`read`/
`configure` in `astor_memory.__all__`; the package exports
`['__version__', 'astor_bus', 'astor_nest', 'astor_forge']`. Provider
selection is read by `forge/llm_extract.py::PROVIDER_ENV_KEYS` from the
environment:

```bash
export OPENAI_API_KEY=...
export ANTHROPIC_API_KEY=...
export GOOGLE_API_KEY=...      # gemini provider
export MINIMAX_API_KEY=...     # m3 provider
export OPENAI_BASE_URL=...     # optional, OpenAI-compatible endpoint
export ASTOR_LLM_MODEL=...     # optional model override
```

### Does it work offline?

Partial. The vector store (`nest`) is fully local. The event log (`bus`) is local SQLite. The LLM extractor (`forge`) requires network access to your configured provider.

For fully-offline mode (v1.2+), use `llm_provider="ollama"` with a local model.

---

## Performance

### How fast is read?

~1 ms per query (brute-force NumPy kNN) up to 5 K docs. Linear scaling: 10 K docs ≈ 2 ms, 50 K docs ≈ 10 ms.

For > 100 K docs, HNSW index is deferred to v2.0.

### How fast is write?

~10 ms per write (SQLite insert + fire-and-forget LLM call). Async mode (`write_async`) returns in <1 ms; extraction happens in background.

### How much disk space?

Roughly 1 KB per event (raw) + 5 KB per fact (after extraction + embedding). For 10 K facts, expect ~50 MB. The DB grows linearly; old events can be pruned per TTL policy.

### What about memory leaks?

None known. Astor-Memory uses SQLite for durability (no in-memory unbounded growth) and NumPy for vector ops (garbage-collected normally). Run `am doctor` weekly to confirm event count is not unexpectedly growing.

---

## Migration from other memory stacks

See [`docs/migration.md`](./migration.md) for the full guide covering
mem0 / Letta / Zep / MemGPT / ChromaDB / Pinecone / Weaviate / plain
files. Quick answers:

### Can I run both systems in parallel?

Yes — run the two stacks side-by-side. There is no `am init --parallel`
flag (`am init` takes no arguments), so start the second stack against a
separate `ASTOR_DIR` and a separate port range (7804-7806) so it does not
collide with the source system. Both run concurrently.

### Will my old cron jobs break?

No. Your existing cron configs continue to work because you can run
both stacks side-by-side during the parallel-run window.

### How long does data migration take?

Depends on the source system. mem0 → astor: ~10 seconds per 1000
memories. Letta / Zep / Chroma: similar. Pinecone / Weaviate
(network): dominated by network I/O. Plain files: ~1 second per
100 facts.

### Can I roll back after migration?

Yes. Three-step rollback: stop Astor-Memory, restart your previous
stack, verify. Your old data is untouched during parallel-run.

---

## Comparison

### How is this different from CoALA paper's memory taxonomy?

CoALA (arXiv:2309.02427) describes 4 memory types in cognitive architectures:
- Working memory
- Episodic memory
- Semantic memory
- Procedural memory

Astor-Memory implements this taxonomy differently:
- Working memory ≈ `bus` (recent events)
- Episodic memory ≈ `forge` output (extracted facts with timestamps)
- Semantic memory ≈ `nest` (vector-indexed general knowledge)
- Procedural memory ≈ skills (external; indexed by the agent runtime, not by an `am skill` subcommand — the `am` CLI has no `skill` command)

We don't claim to *implement* CoALA — we *aligned* our architecture with it.

### How is this different from Mem-π paper?

Mem-π (Mem-π: Adaptive Memory through Learning When and What to Generate) proposes:
- On-demand memory generation (don't just retrieve, generate guidance)
- Abstain mechanism (71% abstention rate; simple tasks don't need memory)
- Cross-LLM transfer (memory strategy is independent of executor)

Astor-Memory v1.0 ships **Insight 11 (cross-LLM adapter)** from Mem-π. Insights 9 (on-demand generation) and 10 (abstain) deferred to v1.1.

We absorbed Mem-π's insights but built the storage layer differently — they focused on the *generation* policy; we focused on the *storage substrate*.

---

## Contributing

### How do I contribute?

See [`docs/contributing.md`](./contributing.md). Short version: open a GitHub issue first, then a PR.

### What's the code style?

Python 3.10+, type hints everywhere, `pathlib.Path` for paths, ruff for linting, mypy strict mode. 80% test coverage required (P-TEST-80-019).

### What's the release cadence?

4 weekly phases:
- v0.1: external dependency removal
- v0.2: rename + restructure
- v0.3: pip-installable + REST + CI
- v1.0: docs + polish + open-source release

After v1.0, semantic versioning (semver.org). Minor versions every 1-3 months.

---

## Next

- [`docs/architecture.md`](./architecture.md) — deep dive on 3-store × 3-tier
- [`docs/migration.md`](./migration.md) — migrate from mem0 / Letta / Zep / MemGPT / ChromaDB / Pinecone / Weaviate / plain files
- [`docs/agent-adapters.md`](./agent-adapters.md) — MCP / LangChain / REST / Python
- [`docs/troubleshooting.md`](./troubleshooting.md) — common errors and fixes
- [`docs/contributing.md`](./contributing.md) — for contributors
