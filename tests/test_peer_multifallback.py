"""A peer with several addresses: which ones get tried, and what it costs.

v1.17.124. Three separate defects are pinned here.

1. `peer test` probed only `endpoints[0]` while the real search path
   walked every address, so a flaky or off-network primary read as
   "unreachable" even when an alternate would have answered.
2. A 5xx is not a refusal. A reverse proxy in front of a peer answers
   502/503/504 when it cannot reach the origin -- exactly when the next
   address is worth trying. Both the test and the dispatcher used to
   stop on any HTTP error.
3. The dispatcher dropped the response for a peer that answered 4xx (the
   `break` skipped the `for/else`), and every caller zips targets
   against responses -- so one refusing peer shifted every later peer's
   results onto the wrong peer_id.

Plus the limiter: a test that walks three dead addresses sends three
requests, so it must cost three probes.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

PEER = "astor:" + "b" * 32
OTHER = "astor:" + "c" * 32

OK_BODY = {"results": [{"source_peer_id": PEER, "content": "x",
                        "fact_id": 1}]}


def _serve(status: int, body: dict):
    """A fake peer answering one fixed status. Returns (server, url)."""

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def _dead_url() -> str:
    """An address nothing listens on (connection refused, not a timeout)."""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}"


class MultiEndpointTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="astor_multiep_")
        os.environ["ASTOR_DIR"] = self.tmp
        self._saved = dict(os.environ)
        self._servers = []
        from astor_memory._internal import peer_test
        peer_test._HITS.clear()

    def tearDown(self):
        for s in self._servers:
            s.shutdown()
            s.server_close()
        os.environ.clear()
        os.environ.update(self._saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _peer(self, peer_id, endpoints):
        from astor_memory._internal import peer_relationships as pr
        pr.add_peer(peer_id, kind="friend", trust=90, public_key="pk",
                    endpoint=endpoints[0])
        pr.set_peer_endpoints(peer_id, endpoints)

    def _good(self):
        srv, url = _serve(200, OK_BODY)
        self._servers.append(srv)
        return url

    def _status(self, code):
        srv, url = _serve(code, {"error": f"http_{code}"})
        self._servers.append(srv)
        return url

    # ---- peer test: which addresses get tried ----

    def test_a_dead_primary_falls_back_to_the_alternate(self):
        from astor_memory._internal.peer_test import test_peer
        self._peer(PEER, [_dead_url(), self._good()])
        out = test_peer(PEER, timeout=2.0)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stage"], "ok")

    def test_a_5xx_primary_falls_back_to_the_alternate(self):
        # The proxy-cannot-reach-origin case. Not a refusal.
        from astor_memory._internal.peer_test import test_peer
        self._peer(PEER, [self._status(502), self._good()])
        out = test_peer(PEER, timeout=2.0)
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["stage"], "ok")

    def test_a_4xx_primary_does_not_try_the_alternate(self):
        # A 4xx is the node's own answer: it understood and refused, and
        # the next address reaches the same node.
        from astor_memory._internal.peer_test import test_peer
        self._peer(PEER, [self._status(403), self._good()])
        out = test_peer(PEER, timeout=2.0)
        self.assertFalse(out["ok"], out)
        self.assertEqual(out["error"], "http_403")

    def test_a_good_primary_does_not_touch_the_alternate(self):
        from astor_memory._internal.peer_test import test_peer
        self._peer(PEER, [self._good(), _dead_url()])
        out = test_peer(PEER, timeout=2.0)
        self.assertTrue(out["ok"], out)

    def test_every_address_dead_reports_unreachable(self):
        from astor_memory._internal.peer_test import test_peer
        self._peer(PEER, [_dead_url(), _dead_url()])
        out = test_peer(PEER, timeout=2.0)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "unreachable")

    # ---- the limiter charges per request sent ----

    def test_walking_dead_addresses_costs_one_probe_each(self):
        from astor_memory._internal import peer_test
        self._peer(PEER, [_dead_url(), _dead_url(), _dead_url()])
        peer_test.test_peer(PEER, timeout=1.0)
        self.assertEqual(
            len(peer_test._hits(PEER)), 3,
            "three addresses were tried, so three probes were spent")

    def test_the_budget_stops_a_walk_midway(self):
        from astor_memory._internal import peer_test
        peer_test._HITS[PEER] = [peer_test.time.time()] * \
            peer_test.MAX_PER_PEER_PER_MINUTE
        self._peer(PEER, [_dead_url(), self._good()])
        out = peer_test.test_peer(PEER, timeout=1.0)
        self.assertEqual(out["error"], "rate_limited")

    # ---- the dispatcher: one response per target, always ----

    def _dispatch(self, targets):
        import base64
        from astor_memory._internal.peer_search import (
            build_search_request, dispatch_search_to_peers,
        )
        req = build_search_request(
            query="q", requestor_peer_id="astor:" + "0" * 32,
            requestor_pubkey=base64.b64encode(b"\x01" * 32).decode(),
            requestor_private_key=base64.b64encode(b"\x02" * 32).decode(),
            limit=1,
        )
        return dispatch_search_to_peers(req, targets, per_peer_timeout=2.0)

    def _target(self, peer_id, endpoints):
        return {"peer_id": peer_id, "endpoint": endpoints[0],
                "metadata": {"endpoints": endpoints}, "trust": 90}

    def test_a_refusing_peer_still_gets_a_response(self):
        # The alignment bug: a 4xx used to break out of the endpoint loop
        # without appending anything, so zip(targets, responses) shifted
        # every later peer onto the wrong peer_id.
        good = self._good()
        targets = [self._target(OTHER, [self._status(403)]),
                   self._target(PEER, [good])]
        responses = self._dispatch(targets)
        self.assertEqual(
            len(responses), len(targets),
            "every target owes exactly one response -- callers zip them")
        self.assertEqual(responses[0].error, "HTTP 403")
        self.assertIsNone(responses[1].error)
        self.assertEqual(len(responses[1].results), 1)

    def test_the_dispatcher_falls_back_past_a_5xx(self):
        targets = [self._target(PEER, [self._status(503), self._good()])]
        responses = self._dispatch(targets)
        self.assertEqual(len(responses), 1)
        self.assertIsNone(responses[0].error, responses[0])
        self.assertEqual(len(responses[0].results), 1)

    def test_the_dispatcher_stops_at_a_4xx(self):
        targets = [self._target(PEER, [self._status(403), self._good()])]
        responses = self._dispatch(targets)
        self.assertEqual(len(responses), 1)
        self.assertEqual(responses[0].error, "HTTP 403")
        self.assertEqual(len(responses[0].results), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
