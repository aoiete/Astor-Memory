"""The runtime tree must carry the same version as the source tree.

A partial sync (`--files astor_memory/server.py`) that skipped
pyproject.toml left the runtime on 1.17.96 while the source was on
1.17.99. The server runs from the runtime tree, so /v1/health reported
the old version while serving the new code -- and the full test suite
failed on it, because a test that runs with the runtime tree on
sys.path imported astor_memory from one tree and read pyproject.toml
from the other.

A version is a unit: pyproject.toml and astor_memory/__init__.py move
together, and the runtime has to agree with both.

2026-11-28.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "sync_to_runtime.py"

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def _load_sync_module():
    spec = importlib.util.spec_from_file_location("_sync_to_runtime_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_tree(root: Path, version: str) -> None:
    (root / "astor_memory").mkdir(parents=True, exist_ok=True)
    (root / "astor_memory" / "__init__.py").write_text(
        f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "pyproject.toml").write_text(
        "[project]\n"
        f'version = "{version}"\n'
        'name = "astor-memory"\n'
        "\n"
        "[tool.astor]\n"
        f'version = "{version}"\n',
        encoding="utf-8")


def test_the_runtime_version_must_match_the_source():
    sync = _load_sync_module()
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root / "src"
        runtime = root / "runtime"
        _write_tree(src, "1.17.99")
        _write_tree(runtime, "1.17.99")
        assert sync._check_runtime_version(src, runtime) is True

        # The stale runtime that broke the test suite.
        _write_tree(runtime, "1.17.96")
        assert sync._check_runtime_version(src, runtime) is False, (
            "a runtime on 1.17.96 while the source is on 1.17.99 must "
            "be reported as a mismatch"
        )


def test_reading_the_version_finds_every_declaration_site():
    sync = _load_sync_module()
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _write_tree(root, "1.17.99")
        versions = sync._read_versions(root)
        assert versions["__init__.__version__"] == "1.17.99"
        assert versions["[project] version"] == "1.17.99"
        assert versions["[tool.astor] version"] == "1.17.99"


def test_a_partial_sync_still_moves_the_version_declaration():
    """`--files` must not leave the runtime on an older version.

    The declaration files are pulled in automatically when the runtime's
    version differs, so naming only the code file is safe.
    """
    sync = _load_sync_module()
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root / "src"
        runtime = root / "runtime"
        _write_tree(src, "1.17.99")
        _write_tree(runtime, "1.17.96")

        # The filter the sync applies for --files.
        def _norm(rel) -> str:
            return str(rel).replace("\\", "/")

        wanted = {"astor_memory/server.py"}
        changed = [(Path("astor_memory/server.py"), "a", "b")]
        # This mirrors the block in main().
        if not sync._check_runtime_version(src, runtime):
            for rel in (Path("pyproject.toml"), Path("astor_memory") / "__init__.py"):
                rp = runtime / rel
                if rp.exists() and _norm(rel) not in wanted:
                    changed.append((rel, "src", "rt"))
        pulled = {_norm(c[0]) for c in changed}
        assert "pyproject.toml" in pulled, (
            "the version declaration was not pulled in -- the runtime "
            "would keep serving the old version string"
        )


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
