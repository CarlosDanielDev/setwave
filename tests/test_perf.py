"""The data-path speedups (#167): the reads run in parallel, the output stays the serial command's.

`cmd_verify` verifies PRs and `cmd_epics` scans the registry through a pool capped at DATA_WORKERS,
keeping the rows in the selection's order and the skip lines in slug order; `candidates` warms one
`open_prs` per repo in parallel; `agents` builds its rows in a pool after asking GitHub for the PR
states once. `blocked_by` calls its paginated endpoint directly — one gh call per issue — and caches
per repo when GitHub answers that the endpoint is not there (FAKE_GH_NO_DEPS=1 stands in for that
server). The sleeps reverse the completion order on purpose: whatever finishes last still prints where
the serial command printed it.
"""
import contextlib
import io
import itertools
import json
import os
import threading
import time
import unittest
from unittest import mock

from helpers import CLONE, ONE, TMP, TESTS, cross_repos, gh_calls, git, sandbox, wave

_ids = itertools.count(1)


def setUpModule():
    sandbox()


class BlockedByCalls(unittest.TestCase):
    """`blocked_by` asks the paginated endpoint and nothing else: one gh call per issue, and a repo whose
    endpoint answered "not found" never asks again this process."""

    def setUp(self):
        sandbox()
        wave.Repo._cache.pop("o/r", None)

    def api_calls(self, before: int) -> list[list[str]]:
        return [c for c in gh_calls()[before:] if c[:1] == ["api"] and "dependencies/blocked_by" in " ".join(c)]

    def test_one_gh_call_per_issue(self):
        repo = wave.Repo.get("o/r")
        before = len(gh_calls())
        self.assertEqual([b["number"] for b in repo.blocked_by(3)], [2])
        self.assertEqual([b["number"] for b in repo.blocked_by(7)], [6])
        self.assertEqual(len(self.api_calls(before)), 2, "one gh call per issue — the cheap probe is gone")

    def test_an_endpoint_that_is_not_there_is_asked_once_per_repo(self):
        os.environ["FAKE_GH_NO_DEPS"] = "1"
        try:
            repo = wave.Repo.get("o/r")  # built under the flag: the env the gh calls inherit is the repo's
            before = len(gh_calls())
            self.assertEqual(repo.blocked_by(3), [])
            self.assertEqual(repo.blocked_by(7), [])
            self.assertEqual(len(self.api_calls(before)), 2, "one issue's read (its retry included), then the cached answer")
            self.assertEqual(repo.blocked_by(7), [])
            self.assertEqual(len(self.api_calls(before)), 2, "the cached answer outlives the flag")
        finally:
            del os.environ["FAKE_GH_NO_DEPS"]
            wave.Repo._cache.pop("o/r", None)


class VerifyParallel(unittest.TestCase):
    """`wave verify <prs...>` verifies in parallel: the rows leave in the selection's order even when the
    work finishes in the opposite one, the worker cap holds, and the exit code is the serial command's."""

    def test_rows_keep_the_selection_order_when_completion_is_reversed(self):
        sandbox()
        wave.Repo._cache.pop("o/r", None)
        real = wave.verify_one
        lock = threading.Lock()
        state = {"done": [], "inflight": 0, "peak": 0}
        # completion order forced by events, not by sleeps: 21 first, then 20, 11, 12 (the reverse of the selection
        # inside each pair); a timeout keeps a broken pool from hanging the suite, and the asserts below then fail
        finished = {n: threading.Event() for n in (20, 21, 11, 12)}
        after = {20: 21, 11: 20, 12: 11}

        def slow(repo, pr, nodes=None):
            n = pr["number"]
            with lock:
                state["inflight"] += 1
                state["peak"] = max(state["peak"], state["inflight"])
            if n in after:
                finished[after[n]].wait(timeout=5)
            else:
                time.sleep(0.05)  # 21 holds its worker long enough for 20 to be in flight beside it
            with lock:
                state["inflight"] -= 1
                state["done"].append(n)
            finished[n].set()
            return real(repo, pr, nodes)

        out = io.StringIO()
        here = os.getcwd()
        workers = wave.DATA_WORKERS
        wave.DATA_WORKERS = 2  # the cap, pinned
        os.chdir(sandbox())
        try:
            with mock.patch.object(wave, "verify_one", slow), contextlib.redirect_stdout(out):
                with self.assertRaises(SystemExit) as end:
                    wave.main(["verify", "20", "21", "11", "12", "--json"])
        finally:
            os.chdir(here)
            wave.DATA_WORKERS = workers
            wave.Repo._cache.pop("o/r", None)
        rows = json.loads(out.getvalue())
        self.assertEqual([r["pr"] for r in rows], [20, 21, 11, 12], "the selection's order")
        self.assertEqual(state["done"], [21, 20, 11, 12], "each worker finished its second PR after the other's")
        self.assertEqual(state["peak"], 2, "the cap held, and the work did overlap")
        self.assertEqual(end.exception.code, 1, "some PR is not ok: the serial exit code")


class EpicsParallel(unittest.TestCase):
    """`wave epics` scans the registry's repos in parallel; the stderr skip lines still leave one per repo
    in alphabetical slug order, after the phase, whatever order the reads finished in."""

    def test_skip_lines_leave_alphabetical_after_the_phase(self):
        cross_repos()
        reg_file = TMP / "config" / "repos.json"
        reg = json.loads(reg_file.read_text())
        reg["repos"]["x/dead"] = {"path": str(TMP / "no-such-checkout")}  # in the registry, no checkout on disk
        reg["repos"]["y/broken"] = {"path": str(CLONE)}  # a checkout whose reads the patch makes fail
        reg_file.write_text(json.dumps(reg))
        delays = {"a/one": 0.25, "b/two": 0.20, "o/r": 0.15, "y/broken": 0.10}  # reverse of slug order

        def slow_epics_of(repo):
            time.sleep(delays.get(repo.slug, 0))
            raise SystemExit(f"boom in {repo.slug}")

        out, err = io.StringIO(), io.StringIO()
        here = os.getcwd()
        os.chdir(sandbox())  # the registry under test; main() would otherwise register the checkout of the cwd
        try:
            with mock.patch.object(wave, "epics_of", slow_epics_of), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                wave.main(["epics"])
        finally:
            os.chdir(here)
        skips = [l for l in err.getvalue().splitlines() if l.startswith("skip ")]
        slugs = [l.split()[1].rstrip(":") for l in skips]
        self.assertEqual(slugs, sorted(slugs), "alphabetical, whatever order the reads finished in")
        self.assertIn("x/dead", slugs, "the not-cloned repo is named too")
        self.assertIn("y/broken", slugs)
        self.assertIn("no open epics", out.getvalue())


class CheckoutScan(unittest.TestCase):
    """`find_checkouts`' walk is cached per search path per process: two lookups (epics-style misses
    included) scan each search path once, and the answers stay the registry's."""

    def test_the_scan_runs_once_per_search_path(self):
        sandbox()
        cross_repos()  # so a/one has a checkout under the search path to be found
        wave._CHECKOUT_SCANS.clear()
        walks = []
        real_sh = wave.sh_ok

        def counting_sh(cmd, **kw):
            if cmd[:4] == ["git", "remote", "get-url", "origin"]:
                walks.append(cmd)
            return real_sh(cmd, **kw)

        reg = wave.load_registry()
        try:
            with mock.patch.object(wave, "sh_ok", counting_sh):
                # the search path may carry leftovers of the whole suite's run (a bare `origin-*` clone
                # among them, whose origin is o/r too): the registry's checkout is in the answer, always
                self.assertIn(CLONE, wave.find_checkouts(reg, "o/r"))
                self.assertIn(ONE, wave.find_checkouts(reg, "a/one"))
                walked = len(walks)
                self.assertGreater(walked, 0, "the first lookups walked the search path")
                with self.assertRaises(SystemExit):
                    wave.Repo.get("zz/none", True)  # an epics-style miss walks nothing new
                with self.assertRaises(SystemExit):
                    wave.Repo.get("qq/none", True)
                self.assertEqual(len(walks), walked, "the cache answered the misses: not one walk per repo")
        finally:
            wave._CHECKOUT_SCANS.clear()
            wave.Repo._cache.pop("zz/none", None)
            wave.Repo._cache.pop("qq/none", None)


class CandidatesWarm(unittest.TestCase):
    """`candidates` warms one `open_prs` per repo in parallel before its blocked_by reads: each repo is
    asked once, and the rows carry the same facts as the serial loop."""

    def test_each_repo_is_warmed_once_and_the_rows_keep_their_facts(self):
        cross_repos()
        for slug in ("a/one", "b/two"):
            wave.Repo._cache.pop(slug, None)
        iss9 = json.loads((TESTS / "fixtures" / "repos_a_one_issues_9.json").read_text())
        iss5 = json.loads((TESTS / "fixtures" / "repos_b_two_issues_5.json").read_text())
        nodes = {
            "a/one#9": {"key": "a/one#9", "repo": "a/one", "number": 9, "issue": iss9, "children": [], "parent": "a/one#1"},
            "b/two#5": {"key": "b/two#5", "repo": "b/two", "number": 5, "issue": iss5, "children": [], "parent": "a/one#1"},
        }
        before = len(gh_calls())
        cands = wave.candidates(nodes)
        asked = [c[c.index("-R") + 1] for c in gh_calls()[before:]
                 if c[:2] == ["pr", "list"] and "--state" in c and c[c.index("--state") + 1] == "open"]
        self.assertEqual(sorted(asked), ["a/one", "b/two"], "one open-PR query per repo, not one per leaf")
        by_key = {c["key"]: c for c in cands}
        self.assertTrue(by_key["a/one#9"]["ready"])
        self.assertEqual((by_key["b/two#5"]["state"], by_key["b/two#5"]["blocked_by"]), ("blocked", ["a/one#9"]))


class AgentsRows(unittest.TestCase):
    """`wave agents` asks GitHub for the repo's PR states once, before its pool, and prints the rows sorted
    by issue even when the second worktree's facts land first."""

    def setUp(self):
        self.base = TMP / f"perf-{next(_ids)}"
        bare = self.base / "remote" / "o" / "pa.git"
        self.root = self.base / "pa"
        git("init", "-q", "--bare", str(bare), cwd=TMP)
        git("clone", "-q", str(bare), str(self.root), cwd=TMP)
        (self.root / ".wave.json").write_text(json.dumps({"base": "main", "gate": ["true"]}))
        git("add", ".", cwd=self.root)
        git("commit", "-q", "-m", "base", cwd=self.root)
        git("push", "-q", "origin", "main", cwd=self.root)
        for n in (1, 2):
            path = self.base / f"pa-{n}"
            git("worktree", "add", "-q", "-b", f"feat/{n}-x", str(path), "origin/main", cwd=self.root)
            (path / "x.txt").write_text("x\n")
            git("add", "x.txt", cwd=path)
            git("commit", "-q", "-m", f"feat/{n}: x", cwd=path)
            git("push", "-q", "origin", f"feat/{n}-x", cwd=path)

    def test_one_pr_query_before_the_pool_and_rows_sorted_by_issue(self):
        wave.Repo._cache.pop("o/pa", None)
        real = wave.worktree_state

        def slow(repo, wt, branch, n, now=None, transcripts=None):
            time.sleep(0.20 - 0.10 * n)  # issue 2's facts land first
            return real(repo, wt, branch, n, now=now, transcripts=transcripts)

        before = len(gh_calls())
        out = io.StringIO()
        here = os.getcwd()
        os.chdir(self.root)
        try:
            with mock.patch.object(wave, "worktree_state", slow), contextlib.redirect_stdout(out):
                wave.main(["agents"])
        finally:
            os.chdir(here)
            wave.Repo._cache.pop("o/pa", None)
        asked = [c for c in gh_calls()[before:]
                 if c[:2] == ["pr", "list"] and "--state" in c and c[c.index("--state") + 1] == "all"]
        self.assertEqual(len(asked), 1, "one gh pr list warms the pool; N first reads would race N calls")
        rows = [l for l in out.getvalue().splitlines() if l.lstrip().startswith("o/pa#")]
        self.assertEqual([l.split()[0] for l in rows], ["o/pa#1", "o/pa#2"], "sorted by issue")


if __name__ == "__main__":
    unittest.main()
