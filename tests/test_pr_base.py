"""Issue #143: `verify` and `judge` cut every PR diff against the repo's DEFAULT branch. A PR whose
base is an orphan branch (gh-pages, no merge-base with main) got a wrong diff where git stayed silent
and a fatal one where it did not — maestro#1089 had its patch cut by hand. o/p
(tests/helpers.pages_repo) is that world: main and gh-pages share no commit, PR 40 (pages-index)
targets gh-pages and changes index.html only; `locked/` and `.claude-plugin/plugin.json` live on the
orphan base alone, so a diff against main invents a protected touch and a version bump PR 40 never made.
"""
import unittest

from helpers import TMP, judge_pass, pages_repo, run_wave, wave

HANDOFFS = TMP / "pages-handoffs"
RANGE_3 = "origin/gh-pages...origin/pages-index"  # diff flavour: the merge-base cut
RANGE_2 = "origin/gh-pages..origin/pages-index"  # log flavour: the set cut


def setUpModule():
    pages_repo()


def the_pr() -> dict:
    repo = wave.Repo.get("o/p")
    return next(x for x in repo.open_prs() if x["number"] == 40)


class JudgeCutsAgainstThePrBase(unittest.TestCase):
    """Scenario 1: the patch and its file list are the PR's diff against ITS base."""

    def tearDown(self):
        (HANDOFFS / "judge-40.json").unlink(missing_ok=True)

    def test_the_patch_is_the_pr_diff_against_gh_pages(self):
        repo = wave.Repo.get("o/p")
        p = run_wave("judge", "o/p#40")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # no verdict seeded yet: asked for, not graded
        patch = HANDOFFS / "judge-40.patch"
        self.assertTrue(patch.exists(), p.stdout + p.stderr)
        self.assertEqual(patch.read_text(), repo.git(["diff", RANGE_3]),
                         "the patch is the PR's diff against its own base (gh-pages), not the default branch")
        self.assertIn("1 file(s): index.html", p.stdout)

    def test_an_orphan_base_pr_judges_green_with_a_seeded_pass(self):
        judge_pass(40, slug="o/p")
        p = run_wave("judge", "o/p#40")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("verdict pass", p.stdout)


class VerifyCutsAgainstThePrBase(unittest.TestCase):
    """Scenarios 2 and 4: the four scans and the whole command cut against the PR's base."""

    def verify_with_spy(self) -> tuple[dict, list[list[str]]]:
        """verify_one in-process with the repo's git calls recorded: what each scan actually cut against."""
        repo = wave.Repo.get("o/p")
        calls = []
        orig = wave.Repo.git

        def spy(self_, args, cwd=None):
            calls.append(args)
            return orig(self_, args, cwd=cwd)

        wave.Repo.git = spy
        try:
            return wave.verify_one(repo, the_pr()), calls
        finally:
            wave.Repo.git = orig

    def assert_never_the_default_branch(self, calls):
        for a in calls:
            self.assertNotIn("origin/main", " ".join(a), "a PR-scoped scan cut against the default branch")

    def test_an_orphan_base_pr_verifies_clean(self):
        p = run_wave("verify", "o/p#40")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("OK", p.stdout)

    def test_the_protected_path_scan_reads_the_pr_base(self):
        result, calls = self.verify_with_spy()
        hits = [a for a in calls if a[:2] == ["diff", "--name-only"] and "locked/" in a]
        self.assertTrue(hits, "the protected-path scan ran")
        for a in hits:
            self.assertEqual(a[2], RANGE_3)
        self.assertEqual(result["protected_touched"], [], "locked/ lives on the orphan base, not in the PR's diff")
        self.assert_never_the_default_branch(calls)

    def test_the_version_scan_reads_the_pr_base(self):
        result, calls = self.verify_with_spy()
        hits = [a for a in calls if a[0] == "diff" and len(a) > 1 and a[1] == RANGE_3]
        self.assertTrue(hits, "the manifest version scan ran")
        for a in hits:
            self.assertEqual(a[1], RANGE_3)
        self.assertEqual(result["version_bumps"], [], "plugin.json is unchanged against the PR's own base")
        self.assert_never_the_default_branch(calls)

    def test_the_touched_files_scan_reads_the_pr_base(self):
        result, calls = self.verify_with_spy()
        hits = [a for a in calls if a[:2] == ["diff", "--name-only"] and "locked/" not in a]
        self.assertTrue(hits, "the touched-files scan ran")
        for a in hits:
            self.assertEqual(a[2], RANGE_3)
        self.assertEqual(sorted(result.get("notify_issues", [])), [])  # no epic: nothing notified either way
        self.assert_never_the_default_branch(calls)

    def test_the_commit_log_reads_the_pr_base(self):
        result, calls = self.verify_with_spy()
        logs = [a for a in calls if a[0] == "log" and RANGE_2 in a]
        self.assertTrue(logs, "the commit-log scan ran")
        for a in logs:
            self.assertIn(RANGE_2, a)
        self.assertFalse(result["attribution"])
        self.assertEqual(result["closes_other"], [])
        self.assertEqual(result["closes_only_in_commit"], None)
        self.assert_never_the_default_branch(calls)


if __name__ == "__main__":
    unittest.main()
