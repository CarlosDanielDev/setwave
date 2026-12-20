"""fix-until-clean: independent judge + 3-round autonomous cap + honest unresolved termination.

Pins the Decagon Fix Until Clean integration in setwave:
- skills/fix-until-clean/SKILL.md passes scripts/validate_skills.py and preserves ADR 002 separation
- default 3-round autonomous cap (MAX_JUDGE_ROUNDS = 3, overridable via --max-rounds N)
- round number and cap rendered in templates/judge-round.md
- JUDGE-ROUND-CAP refusal + structured unresolved report when blockers remain at round 3 or a 4th round is attempted
- clean convergence inside the cap exits 0 without triggering JUDGE-ROUND-CAP
"""
import hashlib
import importlib.util
import json
import unittest
from pathlib import Path

from helpers import TMP, WAVE, git, run_wave, sandbox, wave

REPO_ROOT = WAVE.parent.parent
HANDOFFS = TMP / "r-handoffs"
CLONE_PATH = TMP / "r"
VERDICT = HANDOFFS / "judge-20.json"
ROUNDS = HANDOFFS / "judge-20.rounds.json"
DELTA = HANDOFFS / "judge-20.delta.patch"
DELTA_SHA = HANDOFFS / "judge-20.delta.patch.sha"

_COMMIT_SEQ = 0


def setUpModule():
    sandbox()


def head_sha(branch: str = "feat/4-x") -> str:
    return wave.Repo.get("o/r").git(["rev-parse", f"origin/{branch}"]).strip()


def push_fix(path: str = "fix_loop.txt", line: str | None = None) -> tuple[str, str]:
    """Commit and push a unique change on feat/4-x; return (new_sha, written_line)."""
    global _COMMIT_SEQ
    _COMMIT_SEQ += 1
    content = line if line is not None else f"fix-until-clean line {_COMMIT_SEQ}\n"
    sandbox()
    git("checkout", "-q", "feat/4-x")
    (CLONE_PATH / path).write_text(content)
    git("add", path)
    git("commit", "-q", "-m", f"feat/4-x: fix round {_COMMIT_SEQ}")
    git("push", "-q", "origin", "feat/4-x")
    git("checkout", "-q", "main")
    return head_sha(), content.strip()


def blocking_finding(quote: str, note: str = "missing guard") -> dict:
    return {
        "file": "fix_loop.txt",
        "line": 1,
        "severity": "blocking",
        "note": note,
        "evidence": "verified",
        "quote": quote,
    }


def write_verdict(verdict: str, sha: str, patch_path: Path, findings: list[dict],
                  previous: list[dict] | None = None, recheck: list[dict] | None = None) -> None:
    body = {
        "verdict": verdict,
        "head_sha": sha,
        "patch_sha": hashlib.sha256(patch_path.read_bytes()).hexdigest(),
        "reality": "clean",
        "findings": findings,
    }
    if previous is not None:
        body["previous"] = previous
        body["recheck"] = recheck or []
    VERDICT.write_text(json.dumps(body))


def cleanup_handoffs():
    for f in (VERDICT, ROUNDS, DELTA, DELTA_SHA,
              HANDOFFS / "judge-20.patch", HANDOFFS / "judge-20.patch.sha"):
        f.unlink(missing_ok=True)


class FixUntilCleanSkill(unittest.TestCase):
    """skills/fix-until-clean/SKILL.md follows repo conventions, passes validate_skills.py, and preserves ADR 002."""

    def test_skill_exists_and_passes_validator(self):
        skill_md = REPO_ROOT / "skills" / "fix-until-clean" / "SKILL.md"
        self.assertTrue(skill_md.is_file(), "skills/fix-until-clean/SKILL.md must exist")
        spec = importlib.util.spec_from_file_location("validate_skills", REPO_ROOT / "scripts" / "validate_skills.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.problems(REPO_ROOT), [])

    def test_skill_encodes_adr_002_failing_test_first_and_three_round_cap(self):
        text = (REPO_ROOT / "skills" / "fix-until-clean" / "SKILL.md").read_text()
        self.assertIn("Read, Grep, Glob, Write", text)
        self.assertIn("templates/judge.md", text)
        self.assertIn("templates/judge-round.md", text)
        self.assertIn("ADR 002", text)
        self.assertIn("failing test", text.lower())
        self.assertIn("3 rounds", text)
        self.assertIn("JUDGE-ROUND-CAP", text)
        self.assertIn("Never claim done", text)

    def test_templates_and_agent_and_wave_skill_align(self):
        judge_round = (REPO_ROOT / "templates" / "judge-round.md").read_text()
        self.assertIn("{{ROUND}}", judge_round)
        self.assertIn("{{MAX_ROUNDS}}", judge_round)
        self.assertIn("failing test", judge_round.lower())
        agent = (REPO_ROOT / "agents" / "judge.md").read_text()
        self.assertIn("tools: Read, Grep, Glob, Write", agent)
        self.assertIn("3 rounds", agent)
        wave_skill = (REPO_ROOT / "skills" / "wave" / "SKILL.md").read_text()
        self.assertIn("fix-until-clean", wave_skill)
        self.assertIn("JUDGE-ROUND-CAP", wave_skill)

    def test_guarantees_table_pins_round_cap(self):
        row = next((r for r in wave.GUARANTEES if "JUDGE-ROUND-CAP" in r[0] or "JUDGE-ROUND-CAP" in r[2]), None)
        self.assertIsNotNone(row, "GUARANTEES must pin JUDGE-ROUND-CAP")
        self.assertTrue(row[3], "JUDGE-ROUND-CAP guarantee must be marked tested=True")


class RoundCap(unittest.TestCase):
    """Autonomous fix-until-clean stops at 3 rounds by default and emits a structured unresolved report."""

    def setUp(self):
        cleanup_handoffs()

    def tearDown(self):
        cleanup_handoffs()

    def test_three_rounds_with_standing_blocker_halts_and_fourth_round_is_refused(self):
        # Round 1 (whole diff) -> fail with blocking finding
        sha1, q1 = push_fix()
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 1)
        f1 = blocking_finding(q1, "guard missing on round 1")
        write_verdict("fail", sha1, HANDOFFS / "judge-20.patch", [f1])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-FAIL", p.stdout)
        self.assertNotIn("JUDGE-ROUND-CAP", p.stdout, "round 1 is below cap")
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 1, "re-validating same head is idempotent")

        # Round 2 (--since) -> still failing
        sha2, q2 = push_fix()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("round 2 of 3", p.stdout.lower())
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 2)
        f2 = blocking_finding(q2, "guard still broken on round 2")
        write_verdict("fail", sha2, DELTA, [f2], previous=[f1],
                      recheck=[{"file": "fix_loop.txt", "line": 1, "status": "not fixed"}])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-FAIL", p.stdout)
        self.assertNotIn("JUDGE-ROUND-CAP", p.stdout, "round 2 is still below cap")

        # Round 3 (--since) -> final round still failing -> JUDGE-ROUND-CAP + unresolved report
        sha3, q3 = push_fix()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("round 3 of 3", p.stdout.lower())
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 3)
        f3 = blocking_finding(q3, "guard still broken on round 3")
        write_verdict("fail", sha3, DELTA, [f3], previous=[f2],
                      recheck=[{"file": "fix_loop.txt", "line": 1, "status": "not fixed"}])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-FAIL", p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertIn("3/3", p.stdout)
        self.assertIn("guard still broken on round 3", p.stdout)
        self.assertIn("never declare done", p.stdout)

        # Round 4 (--since) -> refused BEFORE re-cutting delta patch
        delta_before = DELTA.read_text()
        push_fix()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertIn("Unresolved report", p.stdout)
        self.assertIn("guard still broken on round 3", p.stdout)
        self.assertEqual(DELTA.read_text(), delta_before, "capped round must not overwrite the certified delta")

    def reach_cap_then_push_fourth(self) -> str:
        """Rounds 1..3 each end on a standing blocker; round 3 reports JUDGE-ROUND-CAP; then a 4th commit is pushed."""
        prev = None
        for rnd in (1, 2, 3):
            sha, quote = push_fix()
            p = run_wave("judge", "20") if rnd == 1 else run_wave("judge", "20", "--since")
            f = blocking_finding(quote, f"guard still broken on round {rnd}")
            if prev is None:
                write_verdict("fail", sha, HANDOFFS / "judge-20.patch", [f])
            else:
                write_verdict("fail", sha, DELTA, [f], previous=[prev],
                              recheck=[{"file": "fix_loop.txt", "line": 1, "status": "not fixed"}])
            prev = f
        p = run_wave("judge", "20")
        self.assertIn("JUDGE-ROUND-CAP", p.stdout, p.stdout)
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 3)
        push_fix()
        return prev["note"]

    def test_plain_judge_on_a_fourth_head_cannot_reset_the_round_cap(self):
        note = self.reach_cap_then_push_fourth()
        rounds_before = ROUNDS.read_text()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)

        p = run_wave("judge", "20")  # plain, no --since: must not restart the count at round 1
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertIn("Unresolved report", p.stdout)
        self.assertIn(note, p.stdout)
        self.assertEqual(ROUNDS.read_text(), rounds_before, "the capped round state survives a plain judge")

        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertNotIn("round 1 of 3", p.stdout.lower())
        self.assertNotIn("round 2 of 3", p.stdout.lower())

        p = run_wave("spawn", "--judge", "20", "--dry-run")
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout + p.stderr)
        self.assertEqual(ROUNDS.read_text(), rounds_before)

    def test_raising_max_rounds_lets_the_owner_continue_past_the_cap(self):
        self.reach_cap_then_push_fourth()
        p = run_wave("judge", "20", "--since", "--max-rounds", "4")
        self.assertIn("round 4 of 4", p.stdout.lower(), p.stdout)
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 4)

    def test_clean_final_round_then_new_head_starts_a_fresh_whole_diff_round(self):
        prev = None
        for rnd in (1, 2):
            sha, quote = push_fix()
            run_wave("judge", "20") if rnd == 1 else run_wave("judge", "20", "--since")
            f = blocking_finding(quote, f"blocker {rnd}")
            if prev is None:
                write_verdict("fail", sha, HANDOFFS / "judge-20.patch", [f])
            else:
                write_verdict("fail", sha, DELTA, [f], previous=[prev],
                              recheck=[{"file": "fix_loop.txt", "line": 1, "status": "not fixed"}])
            prev = f
        sha3, _ = push_fix()
        run_wave("judge", "20", "--since")
        write_verdict("pass", sha3, DELTA, [], previous=[prev],
                      recheck=[{"file": "fix_loop.txt", "line": 1, "status": "fixed"}])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout)
        push_fix()
        p = run_wave("judge", "20")
        self.assertNotIn("JUDGE-ROUND-CAP", p.stdout, p.stdout)
        self.assertEqual(json.loads(ROUNDS.read_text())["round"], 1)

    def test_clean_convergence_on_round_two_exits_zero_without_cap_warning(self):
        sha1, q1 = push_fix()
        run_wave("judge", "20")
        f1 = blocking_finding(q1, "missing validation")
        write_verdict("fail", sha1, HANDOFFS / "judge-20.patch", [f1])

        sha2, _ = push_fix()
        p = run_wave("judge", "20", "--since")
        self.assertIn("round 2 of 3", p.stdout.lower())
        write_verdict("pass", sha2, DELTA, [], previous=[f1],
                      recheck=[{"file": "fix_loop.txt", "line": 1, "status": "fixed"}])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertIn("verdict pass", p.stdout)

    def test_max_rounds_override_and_invalid_value(self):
        sha1, q1 = push_fix()
        run_wave("judge", "20", "--max-rounds", "2")
        f1 = blocking_finding(q1, "needs test")
        write_verdict("fail", sha1, HANDOFFS / "judge-20.patch", [f1])

        sha2, q2 = push_fix()
        p = run_wave("judge", "20", "--since", "--max-rounds", "2")
        self.assertIn("round 2 of 2", p.stdout.lower())
        f2 = blocking_finding(q2, "still needs test")
        write_verdict("fail", sha2, DELTA, [f2], previous=[f1],
                      recheck=[{"file": "fix_loop.txt", "line": 1, "status": "not fixed"}])

        # Round 3 refused under --max-rounds 2
        push_fix()
        p = run_wave("judge", "20", "--since", "--max-rounds", "2")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("JUDGE-ROUND-CAP", p.stdout)
        self.assertIn("2/2", p.stdout)

        # --max-rounds 0 refused
        p = run_wave("judge", "20", "--max-rounds", "0")
        self.assertEqual(p.returncode, 1, p.stdout)
        self.assertIn("--max-rounds must be at least 1", p.stdout)

    def test_spawn_judge_refuses_past_round_cap_without_spawning(self):
        sha1, q1 = push_fix()
        run_wave("judge", "20", "--max-rounds", "1")
        f1 = blocking_finding(q1, "unresolved blocker")
        write_verdict("fail", sha1, HANDOFFS / "judge-20.patch", [f1])

        push_fix()
        p = run_wave("spawn", "--judge", "20", "--since", "--max-rounds", "1", "--dry-run")
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr)
        combined = p.stdout + p.stderr
        self.assertIn("JUDGE-ROUND-CAP", combined)
        self.assertIn("unresolved blocker", combined)


if __name__ == "__main__":
    unittest.main()
