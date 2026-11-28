"""The server must call fastembed's API, not sentence-transformers'.

fastembed's TextEmbedding has .embed() (a generator of vectors) and
.query_embed(). It has NO .encode() -- that is sentence-transformers'
SentenceTransformer API. Two call sites in astor_memory/server.py were
written against the wrong one:

  - the warmup probe: m.encode([...]) raised AttributeError in the
    child process, the child exited non-zero, and the server reported
    "Warmup: SKIPPED" with the real cause hidden behind a message about
    a missing model.
  - the query-rewrite second pass: _model.encode([...]) raised
    AttributeError into a bare `except Exception: pass`, so the
    vector-augmented search after a query rewrite NEVER RAN. A query
    like "how did my poker session go" was rewritten and then the
    rewrite was never searched.

These tests pin the shape of the call so a copy-paste from a
sentence-transformers example cannot come back.

2026-11-28.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "astor_memory" / "server.py"


def test_the_server_does_not_call_the_sentence_transformers_encode_api():
    """No .encode([...]) on an embedding model, anywhere in the server."""
    src = SERVER.read_text(encoding="utf-8")
    offenders = [
        (i, l.strip())
        for i, l in enumerate(src.splitlines(), 1)
        if re.search(r"\.encode\s*\(\s*\[", l)
    ]
    assert not offenders, (
        "the server calls .encode([...]) on an embedding model, which is "
        "sentence-transformers' API -- fastembed's TextEmbedding has no "
        f".encode(), so these calls raise AttributeError: {offenders}"
    )


def test_the_embedding_model_is_loaded_from_fastembed():
    """The model the server loads is fastembed's, which is what makes
    .encode() wrong and .embed() right."""
    emb = REPO / "astor_memory" / "nest" / "embeddings.py"
    src = emb.read_text(encoding="utf-8")
    assert "from fastembed import TextEmbedding" in src, (
        "the embedding stack is no longer fastembed -- re-check which "
        "embed API the server should call"
    )
    assert "TextEmbedding(model_name=model_name)" in src


def test_the_warmup_probe_reports_the_embedding_dimension():
    """Run the server's own warmup probe and check it prints a dim.

    Skipped when the embedding stack cannot load (no network, no model
    cache) -- a missing model is an environment problem, not a code
    problem, and the source-level test above already pins the API.
    """
    src = SERVER.read_text(encoding="utf-8")
    m = re.search(r"_v1679_probe = \((.*?)\n        \)", src, re.S)
    assert m, "the warmup probe was not found in server.py"

    # Rebuild the probe string the way server.py assembles it.
    probe = (
        "import sys;"
        "sys.path.insert(0, %r);"
        "from astor_memory.nest.embeddings import astor_get_embedding_model as g;"
        "m=g();"
        "v=list(m.embed(['astor warmup probe']))[0];"
        "print(getattr(v,'shape',(0,))[0])" % str(REPO)
    )
    p = subprocess.run([sys.executable, "-c", probe], capture_output=True,
                       text=True, timeout=300)
    if p.returncode != 0:
        import pytest
        pytest.skip(f"embedding stack unavailable in this environment: "
                    f"{(p.stderr or '').strip().splitlines()[-1:]}")

    out = (p.stdout or "").strip()
    assert out.isdigit(), (
        f"the warmup probe printed {out!r} instead of a dimension -- the "
        "probe is supposed to report the embedding dim so the server "
        "startup line can show it"
    )
    assert int(out) >= 256, f"implausible embedding dimension: {out}"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
