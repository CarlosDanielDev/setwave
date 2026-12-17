"""#147: `candidates()` holds a leaf back by its ancestors' open blockers, and names the chain.

The wired epic o/r#90 carries the phase order as blocked_by — blocked by the open #94, like
maestro#1231 — with the mid epic #92 under it and two leaves with no own blockers: #91 (child
of 90) and #93 (child of 92, so the blocker sits on its grandparent). The released epic o/r#95
is blocked by #97, which is closed: its leaf #96 must stay ready, no stale blocking.
"""
import unittest

from helpers import WAVE, run_wave, sandbox, wave


def setUpModule():
    sandbox()


def repo():
    return wave.Repo.get("o/r")


def cands_of(epic):
    return {c["number"]: c for c in wave.candidates(wave.tree(repo(), epic))}


class AncestorBlockers(unittest.TestCase):
    def test_a_leaf_held_by_its_parents_blocker_is_blocked_never_ready(self):
        c = cands_of(90)[91]
        self.assertEqual(c["state"], "blocked", "the parent epic's open blocker holds the leaf back")
        self.assertFalse(c["ready"])
        self.assertEqual(c["blocked_by"], [], "no own blockers: only the epic holds it")
        self.assertEqual(c.get("blocked_via"), ["o/r#90 ← o/r#94"])

    def test_the_chain_is_named_in_why(self):
        self.assertIn("blocked via o/r#90 ← o/r#94", wave.why(cands_of(90)[91]))

    def test_the_chain_is_named_in_the_premises(self):
        prem = wave.premises_for(repo(), 91)
        self.assertIn("no ancestor with an open blocker", [t for t, ok, _ in prem if not ok])
        self.assertEqual({t: ev for t, ok, ev in prem}["no ancestor with an open blocker"], "o/r#90 ← o/r#94")

    def test_a_grandparents_blocker_blocks_the_leaf_too(self):
        c = cands_of(90)[93]
        self.assertEqual(c["state"], "blocked", "the grandparent's open blocker reaches the leaf")
        self.assertFalse(c["ready"])
        self.assertEqual(c.get("blocked_via"), ["o/r#92 ← o/r#90 ← o/r#94"], "the whole chain, nearest ancestor first")

    def test_a_closed_blocker_releases_the_leaf(self):
        c = cands_of(95)[96]
        self.assertEqual(c["state"], "ready", "the epic's blocker (#97) is closed: no stale blocking")
        self.assertTrue(c["ready"])
        self.assertEqual(c.get("blocked_via"), [])

    def test_leaves_without_ancestor_blockers_stay_untouched(self):
        cands = cands_of(1)  # the recorded epic: no blocked_by wired anywhere above its leaves
        self.assertTrue(cands[2]["ready"])
        self.assertTrue(cands[7]["ready"])
        self.assertEqual(cands[2].get("blocked_via"), [])

    def test_next_holds_the_leaf_back_and_names_the_chain(self):
        p = run_wave("next", "90")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("blocked via o/r#90 ← o/r#94", p.stdout)
        self.assertIn("next wave (batch 4): nothing ready", p.stdout)

    def test_why_names_the_chain_on_the_cli(self):
        p = run_wave("why", "91")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no ancestor with an open blocker: o/r#90 ← o/r#94", p.stdout)
        self.assertIn("NOT READY", p.stdout)

    def test_the_ready_assert_covers_ancestor_blockers(self):
        # the assert itself, read from the source: extended with `blocked_via`, the four original
        # conditions kept — extended, never weakened
        line = next(l for l in WAVE.read_text().splitlines() if l.startswith('    assert all(c["ready"] =='))
        self.assertIn('not c["blocked_via"]', line)
        for kept in ('not c["blocked_by"]', 'not c["pr"]', 'not c["worktree"]', 'not c["done"]'):
            self.assertIn(kept, line)


if __name__ == "__main__":
    unittest.main()
