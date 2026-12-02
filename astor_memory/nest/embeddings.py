"""
astor_embedding singleton — thread-safe for waitress 8-thread pool.

Per R-class 12518 + R-class 100-user scaling:
- Old code: _models[model_name] shared across threads, single Lock for everything
- Issue: under 8 concurrent threads, all serialize on _model_lock during embed
  (300ms × 8 = 2.4s effective latency even with 8 threads)
- Fix: per-thread model cache. Each thread loads its own model (1.5GB * 8 = 12GB
  if all hold models, too much RAM) →  use a thread pool of N model instances
  (e.g. 4 instances shared across 8 threads)
"""
from __future__ import annotations

import threading
import gc
import os
import time as _t
from collections import deque

_models: dict[str, object] = {}
_model_lock = threading.Lock()

# Thread-safe query cache (256 LRU entries per model)
_QUERY_EMBED_CACHE: dict[tuple[str, str], tuple] = {}
_QUERY_EMBED_CACHE_MAX = 256
_QUERY_EMBED_CACHE_TTL_S = 300.0
_query_cache_lock = threading.Lock()

# v1.16.42: thread-pool of model instances for true parallelism
# ASTOR_EMBEDDING_POOL_SIZE = number of model instances to keep in memory
# Default = min(8, ASTOR_SERVER_THREADS)
_POOL_SIZE = int(os.environ.get('ASTOR_EMBEDDING_POOL_SIZE', '4'))
_model_pool: deque = deque()  # pool of model objects (Round Robin)
_model_pool_size_per_name: dict[str, int] = {}


def _gc_collect_safe():
    gc.collect()
    try:
        import sys as _s
        if _s.platform.startswith('linux'):
            with open(f'/proc/{_s.getpid()}/status'):
                pass
    except Exception:
        pass


def _embedding_stack_available() -> tuple[bool, str]:
    """Can we load an embedding model on this host at all?

    Returns (ok, reason). reason is empty when ok.

    v1.16.77: the native embedding stack is the single hardest dependency in
    astor to install, because its failure mode is a hard process fault rather
    than an exception. onnxruntime >= 1.21 will not import on a host whose
    vcruntime140_1.dll predates the VS2022 generation — the import dies with
    an access violation (exit 139) and control never returns to the
    interpreter, so no try/except anywhere in this process can intercept it.

    That made an embedding-stack problem indistinguishable from astor being
    broken: the server died before binding its port with no traceback, and
    even the v1.16.76 preflight could not run because it tried the very
    import it was meant to guard.

    So astor is taught to run without it. Keyword search, exact recall, the
    bus, the ACL and every SQLite path keep working; only semantic recall is
    unavailable, and callers get an explicit, catchable error naming the
    remedy instead of a dead process.
    """
    try:
        from . import _vcruntime
        ver, too_old = _vcruntime._read_vcruntime_version()
        if ver is None or too_old:
            return False, (
                f"Visual C++ runtime is {'missing' if ver is None else ver} "
                f"(onnxruntime needs 14.31+, VS2022 generation). "
                f"Install: {_vcruntime._VCRUNTIME_BACKLINK}"
            )
    except Exception:
        pass  # non-Windows, or the probe itself unavailable — fall through
    return True, ""


_EMBEDDING_UNAVAILABLE_REASON: str | None = None


def _purge_inherited_hermes_paths() -> list[str]:
    """Drop Hermes' inherited site-packages from sys.path.

    A process the agent starts inherits Hermes' PYTHONPATH, which points
    at a transient Hermes install. Its Pillow is broken (it has no
    _imaging), and its site-packages may not carry fastembed at all, so
    the embedding import fails for the WRONG reason -- the error names
    PIL, not a missing embedding stack -- and every fact written from
    that process lands without a vector. The recorded failures said
    exactly that: "cannot import name '_imaging' from 'PIL' (...
    hermes/installs/.../site-packages/PIL/__init__.py)".

    Removing those entries lets the interpreter use its OWN site-packages,
    where fastembed actually lives. Only entries under a Hermes install's
    site-packages are dropped -- hermes-agent's own code stays reachable.
    """
    import sys
    removed = []
    keep = []
    for entry in list(sys.path):
        norm = str(entry).replace("\\", "/").lower()
        if "/hermes/installs/" in norm and norm.rstrip("/").endswith("site-packages"):
            removed.append(entry)
        else:
            keep.append(entry)
    if removed:
        sys.path[:] = keep
        # A half-imported Pillow may already be cached.
        for mod in [m for m in list(sys.modules)
                    if m == "PIL" or m.startswith("PIL.")]:
            sys.modules.pop(mod, None)
    return removed


def _make_model(model_name: str):
    """Load a fastembed model, or raise a clear, catchable error.

    Import is deferred into the call so a missing/broken native stack surfaces
    here — as an exception astor can handle — rather than at module import
    time, where it would take the whole server down before it can even report
    what is wrong.
    """
    global _EMBEDDING_UNAVAILABLE_REASON
    ok, reason = _embedding_stack_available()
    if not ok:
        _EMBEDDING_UNAVAILABLE_REASON = reason
        raise RuntimeError(
            "Embedding stack unavailable: " + reason
            + " | astor runs without it: exact recall, the bus, the ACL and all "
              "SQLite paths keep working; semantic /v1/read is disabled until "
              "this is fixed. See INSTALL.md#windows-read-this-before-you-install"
        )
    try:
        from fastembed import TextEmbedding
    except Exception as e:
        # The import can fail because of an INHERITED path rather than a
        # missing package. Drop Hermes' site-packages and try again with
        # this interpreter's own packages before declaring the stack gone.
        if _purge_inherited_hermes_paths():
            try:
                from fastembed import TextEmbedding
                e = None
            except Exception as retry_exc:
                e = retry_exc
        if e is not None:
            _EMBEDDING_UNAVAILABLE_REASON = str(e)
            raise RuntimeError(
                f"Embedding stack unavailable: fastembed/onnxruntime import failed ({e}). "
                "astor runs without it; semantic recall is disabled. "
                "Fix: pip install --force-reinstall --no-cache-dir onnxruntime"
            ) from e
    _EMBEDDING_UNAVAILABLE_REASON = None
    return TextEmbedding(model_name=model_name)


def _get_pooled_model(model_name: str):
    """Return a model instance from the pool, or create one.

    Uses round-robin assignment. Models are reused across threads.
    Pool size = _POOL_SIZE (default 4) so 8 threads share 4 model instances.
    """
    global _model_pool, _model_pool_size_per_name
    with _model_lock:
        # Filter pool to only this model_name
        same_models = [m for m in _model_pool
                       if _model_pool_size_per_name.get(id(m)) == model_name]

        if same_models:
            return same_models[len(same_models) % max(1, len(same_models))]

        # Need to grow the pool
        if len(same_models) < _POOL_SIZE:
            new_model = _make_model(model_name)
            _model_pool.append(new_model)
            _model_pool_size_per_name[id(new_model)] = model_name
            return new_model

        # Pool full but no match — return existing one (fallback)
        return same_models[0] if same_models else _make_model(model_name)


def astor_embed_query_cached(model_name: str, query: str):
    """Embed a single query string. LRU+TTL cache + thread-safe.

    v1.16.42: takes model_name (not model instance) so it can route to pool.
    """
    import numpy as _np
    key = (model_name, query.strip().lower())
    now = _t.time()

    # Cache hit (no model needed)
    with _query_cache_lock:
        entry = _QUERY_EMBED_CACHE.get(key)
        if entry is not None:
            emb, ts = entry
            if now - ts < _QUERY_EMBED_CACHE_TTL_S:
                return emb
            _QUERY_EMBED_CACHE.pop(key, None)
        if len(_QUERY_EMBED_CACHE) >= _QUERY_EMBED_CACHE_MAX:
            oldest_k = min(_QUERY_EMBED_CACHE, key=lambda k: _QUERY_EMBED_CACHE[k][1])
            _QUERY_EMBED_CACHE.pop(oldest_k, None)

    # Embed via pool
    model = _get_pooled_model(model_name)
    emb = list(model.embed([query]))[0]
    emb = _np.asarray(emb, dtype=_np.float32)

    with _query_cache_lock:
        _QUERY_EMBED_CACHE[key] = (emb, now)
    return emb


def astor_get_model_name_for_ram() -> str:
    """Pick embedding model based on system RAM."""
    override = os.environ.get('ASTOR_EMBEDDING_MODEL')
    if override:
        return override
    try:
        import psutil
        ram_gb = psutil.virtual_memory().total / (1024 ** 3)
        if ram_gb >= 96:
            return 'intfloat/multilingual-e5-large'
        elif ram_gb >= 16:
            return 'BAAI/bge-base-en-v1.5'
        elif ram_gb >= 8:
            return 'BAAI/bge-small-en-v1.5'
        else:
            return 'sentence-transformers/all-MiniLM-L6-v2'
    except ImportError:
        return 'BAAI/bge-base-en-v1.5'


def astor_get_embedding_model(model_name: str | None = None):
    """Backward-compat: return one model instance (for legacy callers)."""
    target = model_name or astor_get_model_name_for_ram()
    return _get_pooled_model(target)


def astor_reset_embedding_model() -> None:
    """Reset all models + cache (for testing)."""
    global _models, _model_pool, _model_pool_size_per_name
    with _model_lock:
        _models = {}
        _model_pool.clear()
        _model_pool_size_per_name.clear()
    with _query_cache_lock:
        _QUERY_EMBED_CACHE.clear()
    _gc_collect_safe()


__all__ = [
    'astor_embed_query_cached',
    'astor_get_model_name_for_ram',
    'astor_get_embedding_model',
    'astor_reset_embedding_model',
    'ASTOR_EMBEDDING_POOL_SIZE',
]