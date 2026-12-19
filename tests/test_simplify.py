"""The /simplify step: every PR body carries a `## Simplify` section (what changed, "no findings", or an explicit skip).

Pure parts first (`simplify_check` on bodies), then `verify` against the fake gh: a PR whose ledger is fine but
that has no section, an empty one, a skip and a "no findings" one; and the agent template and the guarantees table.
"""
import json
import unittest

from helpers import TESTS, run_wave, sandbox, wave

ROOT = TESTS.parent


def setUpModule():
    sandbox()


class Check(unittest.TestCase):
    def test_a_section_with_findings_or_no_findings_passes(self):
        self.assertIsNone(wave.simplify_check("Closes #1\n\n## Simplify\n\nno findings\n"))
        self.assertIsNone(wave.simplify_check("## Simplify\n\n- merged two helpers in scripts/wave.py\n\n## Other\n\nx"))

    def test_an_explicit_skip_passes(self):
        self.assertIsNone(wave.simplify_check("## Simplify\n\nskipped: the /simplify skill is unavailable here\n"))
        self.assertIsNone(wave.simplify_check("## Simplify\n\nSkipped — /simplify unavailable\n"))

    def test_no_section_is_refused(self):
        flag, detail = wave.simplify_check("Closes #1\n\n## Done when\n\n- [x] a\n")
        self.assertEqual(flag, "SIMPLIFY-MISSING")
        self.assertIn("## Simplify", detail)

    def test_a_near_heading_is_refused_and_named(self):
        flag, detail = wave.simplify_check("### Simplify\n\nno findings\n")
        self.assertEqual(flag, "SIMPLIFY-MISSING")
        self.assertIn("### Simplify", detail)
        self.assertEqual(wave.simplify_check("The `## Simplify` section, inline\n")[0], "SIMPLIFY-MISSING")

    def test_an_empty_section_is_refused(self):
        self.assertEqual(wave.simplify_check("## Simplify\n\n")[0], "SIMPLIFY-EMPTY")
        self.assertEqual(wave.simplify_check("## Simplify\n\n## Done when\n\n- [x] a\n")[0], "SIMPLIFY-EMPTY")


class Verify(unittest.TestCase):
    def verify(self, n):
        p = run_wave("verify", str(n), "--json")
        return p.returncode, json.loads(p.stdout)[0]

    def test_a_pr_without_the_section_is_refused(self):
        rc, r = self.verify(137)
        self.assertEqual((rc, r["ok"], r["simplify"]["flag"]), (1, False, "SIMPLIFY-MISSING"), r)
        self.assertIn("SIMPLIFY-MISSING[", run_wave("verify", "137").stdout)

    def test_an_empty_section_is_refused(self):
        rc, r = self.verify(139)
        self.assertEqual((rc, r["simplify"]["flag"]), (1, "SIMPLIFY-EMPTY"), r)

    def test_an_explicit_skip_and_no_findings_are_ok(self):
        for n in (138, 140):
            rc, r = self.verify(n)
            self.assertEqual((rc, r["ok"], r["simplify"]), (0, True, None), r)


class Docs(unittest.TestCase):
    def test_the_agent_template_runs_simplify_before_gh_pr_create(self):
        t = (ROOT / "templates" / "agent.md").read_text()
        self.assertIn("/simplify", t)
        self.assertLess(t.index("/simplify"), t.index("gh pr create"))
        self.assertIn("## Simplify", t)

    def test_guarantees_has_the_row(self):
        self.assertTrue(any("## Simplify" in g[0] and "SIMPLIFY-MISSING" in g[2] for g in wave.GUARANTEES))
