"""Passing model_name to nest.search must skip the name resolution.

v1.17.126. `astor_get_model_name_for_ram()` has no cache: it calls
`psutil.virtual_memory()` on every invocation unless
`ASTOR_EMBEDDING_MODEL` is set, and that call costs 88ms on a host whose
memory subsystem is busy. `nest.search()` resolves the name itself when
`model_name` is None, so the peer search path paid the call twice per
request -- once through `astor_get_embedding_model()` and again inside
`nest.search()`. Measured on one node: 71ms + 76ms of a 250ms search.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class NestSearchNameResolutionTests(unittest.TestCase):
    """The mechanism: an explicit model_name means no resolver call."""

    def setUp(self):
        import os
        os.environ.setdefault("ASTOR_DIR", r"D:/AI/Astor-Memory-Runtime")
        from astor_memory._internal.acl import astor_init_acl
        astor_init_acl(actor="admin:probe", role="admin", tier="public")
        from astor_memory.nest import embeddings as emb_mod
        self.emb_mod = emb_mod
        self.calls = []
        self._orig = emb_mod.astor_get_model_name_for_ram
        emb_mod.astor_get_model_name_for_ram = self._counting

    def tearDown(self):
        self.emb_mod.astor_get_model_name_for_ram = self._orig

    def _counting(self):
        self.calls.append("resolve")
        return "BAAI/bge-base-en-v1.5"

    def _nest(self):
        from astor_memory.nest import astor_nest
        return astor_nest(tier="public", user_id=None)

    def test_an_explicit_model_name_resolves_nothing(self):
        nest = self._nest()
        nest.search([0.0] * 4, limit=2, model_name="BAAI/bge-base-en-v1.5")
        self.assertEqual(
            self.calls, [],
            "passing model_name must skip astor_get_model_name_for_ram()")

    def test_omitting_the_name_still_costs_a_resolution(self):
        """The revert-proof: this is the cost the fix removes."""
        nest = self._nest()
        nest.search([0.0] * 4, limit=2)
        self.assertEqual(
            self.calls, ["resolve"],
            "without model_name, nest.search resolves the name itself -- "
            "that is the psutil call the peer path used to pay twice")


class PeerPathPassesTheNameTests(unittest.TestCase):
    """The peer search path must hand the resolved name to nest.search."""

    def test_peer_search_service_passes_model_name(self):
        src = (ROOT / "astor_memory" / "_internal" /
               "peer_search_service.py").read_text(encoding="utf-8")
        self.assertIn(
            "model_name=model_name", src,
            "peer_search_service must pass model_name into nest.search, "
            "otherwise the search resolves it (and calls psutil) again")
        self.assertIn(
            "astor_get_model_name_for_ram", src,
            "peer_search_service must resolve the name once, explicitly")


if __name__ == "__main__":
    unittest.main(verbosity=2)
