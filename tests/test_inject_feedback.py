"""Tests for v1.17.130 — injection feedback + usefulness stats.

The lesson channel could inject two lessons per read and never learn
whether they helped. These two endpoints are the measurement half of
that loop: the caller reports a verdict, and /v1/inject/stats turns the
reports into a hit rate.

`outdated` is deliberately recorded and not acted on -- a client that
mis-reports must not be able to silence a good lesson.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from astor_memory._internal.test_state import astor_close_all_test_state


class _Tmp:
    def setUp_tmp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)

    def tearDown_tmp(self):
        astor_close_all_test_state()
        try:
            from astor_memory._internal.audit_logger import _reset_audit_conn
            _reset_audit_conn()
        except Exception:
            pass
        self._tmp.cleanup()


class TestInjectFeedback(_Tmp, unittest.TestCase):
    def setUp(self):
        self.setUp_tmp()
        from astor_memory.server import create_app
        self.app = create_app(astor_dir=str(self.tmpdir))
        self.client = self.app.test_client()

    def tearDown(self):
        self.tearDown_tmp()

    def _post(self, **body):
        return self.client.post("/v1/inject/feedback", json=body)

    def test_rejects_unknown_verdict(self):
        r = self._post(verdict="great", fact_ids=[1])
        self.assertEqual(r.status_code, 400)
        self.assertIn("verdict must be one of", r.get_json()["error"])

    def test_rejects_empty_fact_ids(self):
        r = self._post(verdict="used", fact_ids=[])
        self.assertEqual(r.status_code, 400)
        self.assertIn("non-empty list", r.get_json()["error"])

    def test_rejects_bad_tier(self):
        r = self._post(verdict="used", fact_ids=[1], tier="secret")
        self.assertEqual(r.status_code, 400)
        self.assertIn("tier must be", r.get_json()["error"])

    def test_records_one_row_per_fact(self):
        r = self._post(verdict="used", fact_ids=[7, 8], query="place_order")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["ok"])
        self.assertEqual(d["recorded"], 2)

    def test_outdated_is_recorded_not_suppressed(self):
        # The endpoint must not touch the fact. Suppression is a human
        # decision; the verdict is only the signal.
        self._post(verdict="outdated", fact_ids=[42])
        stats = self.client.get("/v1/inject/stats").get_json()
        self.assertEqual(stats["counts"]["outdated"], 1)
        self.assertIn("memory_canonical/id=42", stats["outdated_facts"])


class TestInjectStats(_Tmp, unittest.TestCase):
    def setUp(self):
        self.setUp_tmp()
        from astor_memory.server import create_app
        self.app = create_app(astor_dir=str(self.tmpdir))
        self.client = self.app.test_client()

    def tearDown(self):
        self.tearDown_tmp()

    def test_no_reports_is_none_not_zero(self):
        # A node whose clients never report has no answer, and saying 0%
        # would be a claim we cannot support.
        d = self.client.get("/v1/inject/stats").get_json()
        self.assertEqual(d["reported"], 0)
        self.assertIsNone(d["hit_rate"])

    def test_all_clear_excluded_from_rate(self):
        for _ in range(4):
            self.client.post("/v1/inject/feedback",
                             json={"verdict": "all_clear", "fact_ids": [1]})
        d = self.client.get("/v1/inject/stats").get_json()
        self.assertEqual(d["counts"]["all_clear"], 4)
        self.assertIsNone(d["hit_rate"], "all_clear alone must not make a rate")

    def test_hit_rate_counts_already_knew_as_a_miss(self):
        self.client.post("/v1/inject/feedback",
                         json={"verdict": "used", "fact_ids": [1]})
        self.client.post("/v1/inject/feedback",
                         json={"verdict": "used", "fact_ids": [2]})
        self.client.post("/v1/inject/feedback",
                         json={"verdict": "already_knew", "fact_ids": [3]})
        self.client.post("/v1/inject/feedback",
                         json={"verdict": "outdated", "fact_ids": [4]})
        d = self.client.get("/v1/inject/stats").get_json()
        self.assertEqual(d["reported"], 4)
        # 2 used out of 4 judged = 0.5
        self.assertEqual(d["hit_rate"], 0.5)


if __name__ == "__main__":
    unittest.main()
