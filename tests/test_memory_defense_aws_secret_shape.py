"""The `aws_secret_key` rule matched a SHAPE, not a secret.

`\\b[A-Za-z0-9/+=]{40}\\b` is any 40-char run of word chars plus `/+=`.
A slash-separated word list reaches 40 chars easily: the table header
"Overall/FactRecall/Multi-hop/Temporal/Governance/Personalization/"
yields "hop/Temporal/Governance/Personalization/" -- exactly 40 chars
between two word boundaries. At block severity that refused a
legitimate write with HTTP 400 (`pii_blocked`), so the note never
reached memory at all.

The validator requires mixed case plus a digit and Shannon entropy
>= 4.35 bits/char, which is what a random 40-char base64 secret looks
like and what a word list does not.
"""
from __future__ import annotations

import random
import string
import unittest

from astor_memory.nest.memory_defense import _aws_secret_ok, scan_facts


def _kinds(text: str) -> set:
    return {m.name for m in scan_facts(text)}


class TestWordListsAreNotAwsSecrets(unittest.TestCase):

    def test_the_header_that_blocked_a_real_write(self):
        """The exact string that refused a study note."""
        text = ("【Table 3 七项能力】Overall/FactRecall/Multi-hop/Temporal/"
                "Governance/Personalization/ICL&Rules/Safety")
        self.assertNotIn("aws_secret_key", _kinds(text))

    def test_a_slash_separated_word_list(self):
        self.assertNotIn(
            "aws_secret_key",
            _kinds("columns: hop/Temporal/Governance/Personalization/"))

    def test_a_dated_export_path(self):
        """Has digits, upper and lower -- entropy still too low."""
        self.assertNotIn(
            "aws_secret_key",
            _kinds("file data/2026/12/25/exports/MyReportFinalCsv"))

    def test_a_source_path(self):
        self.assertNotIn(
            "aws_secret_key",
            _kinds("module src/main/java/com/example/MyServiceImplX"))


class TestRealAwsSecretsAreStillBlocked(unittest.TestCase):

    def test_the_aws_documentation_example_key(self):
        self.assertIn(
            "aws_secret_key",
            _kinds("aws_secret = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"))

    def test_the_match_keeps_block_severity(self):
        m = [m for m in scan_facts("k=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
             if m.name == "aws_secret_key"]
        self.assertTrue(m)
        self.assertEqual(m[0].severity, "block")

    def test_random_base64_secrets_are_mostly_caught(self):
        """Two independent losses, both measured rather than assumed.

        The regex needs `\\b` on both ends of a charset that contains
        non-word chars (`/`, `+`, `=`), so a secret that starts or ends
        with one of those never matches at all -- about 9% of random
        40-char base64. That predates this validator. On top of it the
        entropy gate costs about 0.2%.
        """
        random.seed(11)
        alphabet = string.ascii_letters + string.digits + "+/"
        n = 2000
        caught = sum(
            1 for _ in range(n)
            if "aws_secret_key" in _kinds(
                "".join(random.choice(alphabet) for _ in range(40))))
        self.assertGreater(caught / n, 0.90)

    def test_the_validator_alone_costs_under_one_percent(self):
        """Isolated from the regex: the entropy gate is the cheap part."""
        random.seed(11)
        alphabet = string.ascii_letters + string.digits + "+/"
        n = 2000
        passed = sum(
            1 for _ in range(n)
            if _aws_secret_ok("".join(random.choice(alphabet) for _ in range(40))))
        self.assertGreater(passed / n, 0.99)


if __name__ == "__main__":
    unittest.main()
