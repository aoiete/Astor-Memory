"""Tests for v1.17.131 — astor_inject_feedback as an MCP tool.

The MCP server is one of two ways an agent reaches astor (the other is a
native memory provider), so a client that only speaks MCP must be able
to close the injection loop too.

These spawn the real stdio server. The POST is pointed at a closed port
so nothing is written to any audit db: what is under test is that the
tool is advertised and that a failed round trip is surfaced rather than
silently swallowed -- a dropped row would otherwise look like a hit.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest


class TestMcpInjectFeedbackTool(unittest.TestCase):
    def setUp(self):
        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        # Nothing listens here, so no verdict can reach a real audit db.
        env["ASTOR_SERVER_URL"] = "http://127.0.0.1:9"
        self.p = subprocess.Popen(
            [sys.executable, "-W", "ignore", "-m",
             "astor_memory.cli.main", "mcp", "serve"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1, env=env)
        time.sleep(5)
        if self.p.poll() is not None:
            self.fail("mcp server exited: " + (self.p.stderr.read() or "")[:400])

    def tearDown(self):
        try:
            self.p.terminate()
        except Exception:
            pass

    def _rpc(self, method, params=None, rid=1):
        self.p.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": rid, "method": method,
             "params": params or {}}) + "\n")
        self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def test_tool_is_advertised_with_the_verdict_enum(self):
        tools = self._rpc("tools/list")["result"]["tools"]
        by_name = {t["name"]: t for t in tools}
        self.assertIn("astor_inject_feedback", by_name)
        schema = by_name["astor_inject_feedback"]["inputSchema"]
        self.assertEqual(
            schema["properties"]["verdict"]["enum"],
            ["used", "already_knew", "all_clear", "outdated"])
        self.assertIn("fact_ids", schema["required"])

    def test_failed_post_is_surfaced_not_swallowed(self):
        r = self._rpc("tools/call", {
            "name": "astor_inject_feedback",
            "arguments": {"verdict": "used", "fact_ids": [1]},
        }, rid=2)
        text = json.dumps(r.get("result"))
        self.assertIn("feedback not recorded", text,
                      "a verdict that never reached the server must say so")


if __name__ == "__main__":
    unittest.main()
