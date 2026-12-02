"""An inherited Hermes path must not disable the embedding stack.

A process the agent starts inherits Hermes' PYTHONPATH, which points
at a transient Hermes install. Its Pillow is broken -- it has no
_imaging -- and its site-packages may not carry fastembed at all. The
embedding import then fails for the wrong reason: the error names
PIL, not a missing embedding stack, and every fact written from that
process lands without a vector.

The recorded failures said exactly that:

    Embedding stack unavailable: fastembed/onnxruntime import failed
    (cannot import name '_imaging' from 'PIL' (.../hermes/installs/...
    site-packages/PIL/__init__.py))

So the import retries once with those entries removed from sys.path,
which lets the interpreter use its own site-packages -- where fastembed
actually lives.

2026-11-28.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from astor_memory.nest import embeddings  # noqa: E402


def _fake_hermes_site_packages(root: Path) -> Path:
    """A site-packages shaped like Hermes' -- with a Pillow that cannot load."""
    sp = (root / "hermes" / "installs" / "abc123" / "environments" / "xyz789"
          / "venv" / "Lib" / "site-packages")
    (sp / "PIL").mkdir(parents=True, exist_ok=True)
    (sp / "PIL" / "__init__.py").write_text(
        "raise ImportError(\"cannot import name '_imaging' from 'PIL'\")\n",
        encoding="utf-8",
    )
    return sp


def test_the_hermes_site_packages_are_dropped(tmp_path, monkeypatch):
    sp = _fake_hermes_site_packages(tmp_path)
    monkeypatch.syspath_prepend(str(sp))
    assert str(sp) in sys.path

    removed = embeddings._purge_inherited_hermes_paths()

    assert str(sp) in removed, "the inherited Hermes site-packages was not found"
    assert str(sp) not in sys.path, "it is still on sys.path after the purge"


def test_a_normal_path_is_kept(tmp_path, monkeypatch):
    """Only Hermes' INSTALL site-packages are dropped, nothing else."""
    keep = tmp_path / "my-packages"
    keep.mkdir()
    monkeypatch.syspath_prepend(str(keep))
    embeddings._purge_inherited_hermes_paths()
    assert str(keep) in sys.path, "an unrelated path was removed"


def test_hermes_agent_code_stays_reachable(tmp_path, monkeypatch):
    """hermes-agent's own tree is code, not a site-packages -- keep it."""
    agent = tmp_path / "hermes" / "hermes-agent"
    agent.mkdir(parents=True)
    monkeypatch.syspath_prepend(str(agent))
    embeddings._purge_inherited_hermes_paths()
    assert str(agent) in sys.path


def test_a_broken_pillow_is_evicted_from_sys_modules(tmp_path, monkeypatch):
    """A half-imported PIL must not survive the purge."""
    import types
    pil = types.ModuleType("PIL")
    pil.__path__ = []
    monkeypatch.setitem(sys.modules, "PIL", pil)
    sp = _fake_hermes_site_packages(tmp_path)
    monkeypatch.syspath_prepend(str(sp))
    embeddings._purge_inherited_hermes_paths()
    assert "PIL" not in sys.modules, "the broken PIL is still cached"


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
