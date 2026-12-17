"""wave judge: the producer never judges its own PR.

The verdict is a typed artifact (`judge-<PR>.json` in the repo's handoffs dir) the kernel re-validates:
the verdict enum, a full head sha, findings that cite `file:line`. `wave judge` writes the scoped patch
and validates; `merge` refuses a PR without a pass verdict at the head it is merging: a verdict that is
absent (`JUDGE-MISSING`), negative (`JUDGE-FAIL`) or made for a head that has since moved (`JUDGE-STALE`
— any push invalidates it). PR 20 (`feat/4-x`, clean, closes #4) is the PR under judgement here.
"""
import hashlib
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import TMP, WAVE, gh_calls, git, judge_pass, run_wave, sandbox, wave, writes_allowed

HANDOFFS = TMP / "r-handoffs"
CLONE_PATH = TMP / "r"
VERDICT = HANDOFFS / "judge-20.json"


def setUpModule():
    sandbox()


def head_sha(branch: str = "feat/4-x") -> str:
    return wave.Repo.get("o/r").git(["rev-parse", f"origin/{branch}"]).strip()


class JudgeCmd(unittest.TestCase):
    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def test_the_patch_is_written_and_the_verdict_asked_for(self):
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # nothing has been judged yet
        patch = (HANDOFFS / "judge-20.patch")
        self.assertTrue(patch.exists(), p.stdout)
        self.assertEqual(patch.read_text(), wave.Repo.get("o/r").git(["diff", "origin/main...origin/feat/4-x"]),
                         "the patch is the whole scoped diff of the PR")
        self.assertIn("g.txt", p.stdout)
        self.assertIn(str(HANDOFFS / "judge-20.json"), p.stdout)
        self.assertIn(head_sha(), p.stdout, "the judge copies this sha into its verdict")

    def test_a_pass_verdict_at_the_current_head_is_fresh(self):
        judge_pass(20)
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("pass", p.stdout)

    def test_a_fail_verdict_shows_its_findings(self):
        judge_pass(20, "fail")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout)
        self.assertIn("the seeded fault", p.stdout)

    def test_a_verdict_for_an_older_head_is_stale(self):
        judge_pass(20, sha="a" * 40)
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-STALE", p.stdout)

    def test_the_schema_is_validated_before_anything_else(self):
        for body, why in (
            ({"verdict": "ok", "head_sha": head_sha(), "findings": []}, "verdict enum"),
            ({"verdict": "pass", "head_sha": "abc123", "findings": []}, "short sha"),
            ({"verdict": "pass", "head_sha": head_sha(), "findings": [{"file": "g.txt", "note": "no line"}]}, "finding without a line"),
            ({"verdict": "pass", "head_sha": head_sha()}, "findings missing"),
            ({"verdict": "fail", "head_sha": head_sha(), "findings": []}, "a fail with no finding"),
        ):
            with self.subTest(bad=why):
                HANDOFFS.mkdir(parents=True, exist_ok=True)
                VERDICT.write_text(json.dumps(body))
                p = run_wave("judge", "20")
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertIn("JUDGE-MISSING", p.stdout, f"{why}: no valid verdict, so none is on file")


class Scope(unittest.TestCase):
    """#119: a `concerns` whose findings all carry `"scope": true` is the owner's decision, not a fix
    round — the implementing agent cannot un-ask a scope question. `judge_check` classifies it and
    `wave judge` prints the owner question (accept as is / split a follow-up)."""

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def seed(self, findings, verdict="concerns"):
        HANDOFFS.mkdir(parents=True, exist_ok=True)
        VERDICT.write_text(json.dumps({"verdict": verdict, "head_sha": head_sha(), "reality": "clean", "findings": findings}))

    def scope_concern(self, **extra):
        return {"file": "g.txt", "line": 1, "severity": "nit", "note": "the hero was never asked", "scope": True, **extra}

    def test_all_scope_concerns_print_the_owner_question(self):
        self.seed([self.scope_concern()])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr + " — concerns never refuse")
        self.assertIn("scope-only concerns", p.stdout)
        self.assertIn("accept", p.stdout)
        self.assertIn("follow-up", p.stdout)

    def test_mixed_findings_are_not_scope_only(self):
        self.seed([self.scope_concern(),
                   {"file": "g.txt", "line": 2, "severity": "nit", "note": "a plain nit"}])
        p = run_wave("judge", "20")
        self.assertNotIn("scope-only concerns", p.stdout)

    def test_scope_does_not_soften_a_fail_or_a_blocker(self):
        self.seed([self.scope_concern(severity="blocking", evidence="verified", quote="g")], verdict="fail")
        p = run_wave("judge", "20")
        self.assertIn("JUDGE-FAIL", p.stdout)

    def test_a_non_boolean_scope_is_refused(self):
        self.seed([self.scope_concern(scope="yes")])
        p = run_wave("judge", "20")
        self.assertIn("JUDGE-MISSING", p.stdout)
        self.assertIn("scope", p.stdout)

    def test_the_judge_template_defines_the_flag(self):
        text = (WAVE.parent.parent / "templates" / "judge.md").read_text()
        self.assertIn('"scope": true', text)
        self.assertIn("follow-up", text)


class MergeRefusals(unittest.TestCase):
    """`merge` re-checks the verdict itself, where it cannot be skipped: the OK was for a judged delta."""

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def merge(self):
        before = len(gh_calls())
        p = run_wave("merge", "20", "--yes")
        merges = [c for c in gh_calls()[before:] if c[:2] == ["pr", "merge"]]
        return p, merges

    def test_no_verdict_is_refused(self):
        p, merges = self.merge()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-MISSING", p.stdout + p.stderr)
        self.assertEqual(merges, [], "nothing merged")

    def test_a_fail_verdict_is_refused(self):
        judge_pass(20, "fail")
        p, merges = self.merge()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout + p.stderr)
        self.assertEqual(merges, [])

    def test_a_stale_verdict_is_refused(self):
        judge_pass(20, sha="b" * 40)
        p, merges = self.merge()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-STALE", p.stdout + p.stderr)
        self.assertEqual(merges, [])

    def test_a_concerns_verdict_carrying_nits_only_merges(self):
        judge_pass(20, "concerns", severity="nit")
        p, calls = writes_allowed("merge", "20", "--yes", "--ci-timeout", "5", log="judge-merge-nits-20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue([c for c in calls if c[:2] == ["pr", "merge"]], "nits never block a merge")

    def test_a_fresh_pass_verdict_merges(self):
        judge_pass(20)
        p, calls = writes_allowed("merge", "20", "--yes", "--ci-timeout", "5", log="judge-merge-20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue([c for c in calls if c[:2] == ["pr", "merge"]])


class Plan(unittest.TestCase):
    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def test_the_plan_carries_the_verdicts(self):
        judge_pass(20, "fail")
        plan_file = TMP / "plan-judge.json"
        p = run_wave("order", "20", "11", "--plan", str(plan_file))
        self.assertEqual(p.returncode, 0, p.stderr)
        judges = json.loads(plan_file.read_text())["repos"]["o/r"]["judges"]
        self.assertEqual(judges["20"]["flag"], "JUDGE-FAIL")
        self.assertEqual(judges["11"]["flag"], "JUDGE-MISSING")
        self.assertIn("JUDGE-FAIL", p.stdout, "the table names what still has to be judged")


class Schema(unittest.TestCase):
    def test_problems_of_a_good_verdict(self):
        self.assertEqual(wave.verdict_problems({"verdict": "pass", "head_sha": "0" * 40, "reality": "clean", "findings": []}), [])
        self.assertEqual(wave.verdict_problems(
            {"verdict": "concerns", "head_sha": "0" * 40, "reality": "MAJOR",
             "findings": [{"file": "a.py", "line": 3, "severity": "nit", "note": "x"}]}), [])

    def test_problems_of_a_recheck(self):
        good = {"verdict": "pass", "head_sha": "0" * 40, "reality": "clean", "findings": []}
        for rc in ([], [{"file": "a.py", "line": 1, "status": "fixed"}], [{"file": "a.py", "line": 2, "status": "not fixed"}]):
            self.assertEqual(wave.verdict_problems({**good, "recheck": rc}), [])
        for rc in ("yes", [{"file": "a.py", "line": 1}], [{"file": "a.py", "line": 0, "status": "fixed"}],
                   [{"file": "a.py", "line": 1, "status": "maybe"}]):
            self.assertTrue(wave.verdict_problems({**good, "recheck": rc}), rc)
        self.assertTrue(wave.round_problems(dict(good)), "a round verdict without previous/recheck is refused")
        covered = {"verdict": "pass", "head_sha": "0" * 40, "findings": [],
                   "previous": [{"file": "a.py", "line": 3, "severity": "nit", "note": "x"}],
                   "recheck": [{"file": "a.py", "line": 3, "status": "fixed"}]}
        self.assertEqual(wave.round_problems(covered), [])
        self.assertTrue(wave.round_problems({**covered, "recheck": []}), "an empty recheck skips a named finding")

    def test_problems_of_a_bad_verdict(self):
        for body in ({}, "pass", {"verdict": "pass"}, {"verdict": "pass", "head_sha": "0" * 40, "findings": "all"},
                     {"verdict": "pass", "head_sha": "0" * 40, "findings": [{"file": "a.py", "line": 0, "note": "x"}]},
                     {"verdict": "fail", "head_sha": "0" * 40, "findings": [{"file": "a.py", "line": 1}]},
                     {"verdict": "pass", "head_sha": "0" * 40, "findings": [{"file": "a.py", "line": 1, "note": "x"}]},
                     {"verdict": "pass", "head_sha": "0" * 40,
                      "findings": [{"file": "a.py", "line": 1, "severity": "meh", "note": "x"}]}):
            with self.subTest(body=body):
                self.assertTrue(wave.verdict_problems(body))

    def test_an_empty_concerns_is_accepted_only_when_a_recheck_not_fixed_justifies_it(self):
        # #156: a round that fixed the blocking finding while an earlier nit stands (a previous nit is
        # never reopened) honestly reports `concerns` with no finding at all — the `not fixed` in the
        # recheck is the standing finding. A `fail` is never empty, and a `concerns` with nothing to
        # point at — no recheck, or a recheck that answers `fixed` — is still refused.
        empty = {"verdict": "concerns", "head_sha": "0" * 40, "reality": "clean", "findings": []}
        self.assertTrue(wave.verdict_problems(empty), "whole mode: no recheck, no finding, no acceptance")
        self.assertTrue(wave.verdict_problems({**empty, "recheck": [{"file": "a.py", "line": 1, "status": "fixed"}]}),
                        "every previous finding fixed and no new one: that is a `pass`, not an empty concerns")
        self.assertEqual(wave.verdict_problems({**empty, "recheck": [{"file": "a.py", "line": 1, "status": "not fixed"}]}), [])
        self.assertTrue(wave.verdict_problems({**empty, "verdict": "fail",
                                               "recheck": [{"file": "a.py", "line": 1, "status": "not fixed"}]}))


class Evidence(unittest.TestCase):
    """#135, the evidence gate: a blocking finding without cited evidence is the judge's opinion, not a
    fact — the kernel refuses the verdict (JUDGE-EVIDENCE) and the judge spawns again with the reason;
    it is never silently demoted to a nit. Every finding may carry an `evidence` kind
    (executed|verified|inferred|proposed) validated against the enum; only `verified` and `executed`
    are evidence a blocking finding may stand on, and it must carry the `quote` it cites. Nits never
    need evidence and never block, by design."""

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def seed(self, findings, verdict="concerns"):
        HANDOFFS.mkdir(parents=True, exist_ok=True)
        VERDICT.write_text(json.dumps({"verdict": verdict, "head_sha": head_sha(), "reality": "clean", "findings": findings}))

    def blocking(self, **extra):
        return {"file": "g.txt", "line": 1, "severity": "blocking", "note": "the seeded fault", **extra}

    def test_a_blocking_finding_without_evidence_is_refused_by_name(self):
        self.seed([self.blocking()])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout, "the verdict goes back to the judge with the reason")
        self.assertNotIn("not blocking", p.stdout, "no silent demotion: the finding keeps its severity")

    def test_a_blocking_finding_with_inferred_evidence_is_refused(self):
        self.seed([self.blocking(evidence="inferred", quote="g")])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout, "inferred is not evidence a blocking finding may stand on")

    def test_a_blocking_finding_without_the_quote_is_refused(self):
        self.seed([self.blocking(evidence="verified")])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout)

    def test_a_blocking_finding_with_verified_evidence_and_quote_blocks_as_itself(self):
        self.seed([self.blocking(evidence="verified", quote="g")], verdict="fail")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout, "with the evidence in hand the finding blocks as a finding")
        self.assertNotIn("JUDGE-EVIDENCE", p.stdout)

    def test_a_concerns_carrying_nits_without_evidence_passes(self):
        self.seed([{"file": "g.txt", "line": 2, "severity": "nit", "note": "a plain nit, no evidence attached"}])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr + " — nits never block, by design")

    def test_an_evidence_outside_the_enum_is_refused(self):
        for severity in ("blocking", "nit"):
            for bad in ("meh", "VERIFIED", ""):
                with self.subTest(severity=severity, evidence=bad):
                    self.seed([self.blocking(severity=severity, evidence=bad, quote="g")])
                    p = run_wave("judge", "20")
                    self.assertEqual(p.returncode, 1, p.stdout)
                    self.assertIn("JUDGE-MISSING", p.stdout, f"{bad!r}: not an evidence kind the kernel knows")
                    self.assertIn("evidence", p.stdout)

    def test_a_quote_that_is_not_a_quoted_line_is_refused(self):
        for bad in ("", 3):
            with self.subTest(quote=bad):
                self.seed([self.blocking(evidence="verified", quote=bad)])
                p = run_wave("judge", "20")
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertIn("JUDGE-MISSING", p.stdout)
                self.assertIn("quote", p.stdout)

    def test_merge_refuses_a_blocking_finding_without_evidence(self):
        self.seed([self.blocking()])
        before = len(gh_calls())
        p = run_wave("merge", "20", "--yes")
        merges = [c for c in gh_calls()[before:] if c[:2] == ["pr", "merge"]]
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout + p.stderr)
        self.assertEqual(merges, [], "nothing merged")

    def test_the_schema_validates_the_enum_and_leaves_the_gate_to_judge_check(self):
        good = {"verdict": "pass", "head_sha": "0" * 40, "reality": "clean", "findings": []}
        nit = {"file": "a.py", "line": 3, "severity": "nit", "note": "x"}
        self.assertEqual(wave.verdict_problems({**good, "findings": [{**nit, "evidence": "executed"}]}), [])
        self.assertEqual(wave.verdict_problems({**good, "findings": [{**nit, "evidence": "proposed", "quote": "the line"}]}), [])
        self.assertEqual(wave.verdict_problems({**good, "findings": [dict(nit)]}), [],
                         "evidence stays optional: a finding without it is schema-valid here")
        for bad in ("meh", "VERIFIED", True):
            with self.subTest(evidence=bad):
                problems = wave.verdict_problems({**good, "findings": [{**nit, "evidence": bad}]})
                self.assertTrue(problems)
                self.assertTrue(any("evidence" in p for p in problems), problems)


class Docs(unittest.TestCase):
    """#135: the evidence contract lives in the judge template, pinned here — the template is the
    judge's only reading of the rule, so the pin fails if the contract or the guarantee leaves."""

    REPO = WAVE.parent.parent

    def test_the_judge_template_carries_the_evidence_contract(self):
        text = (self.REPO / "templates" / "judge.md").read_text()
        self.assertIn("JUDGE-EVIDENCE", text, "the template names the refusal the kernel produces")
        for kind in ("executed", "verified", "inferred", "proposed"):
            self.assertIn(kind, text, f"the enum names {kind}")
        self.assertIn('"evidence"', text)
        self.assertIn('"quote"', text)
        flat = " ".join(text.lower().split())
        self.assertIn("opinion", flat, "why: a blocking claim without evidence is an opinion")
        self.assertIn("demote", flat, "the kernel refuses rather than demotes")

    def test_the_round_template_carries_the_evidence_contract_too(self):
        text = (self.REPO / "templates" / "judge-round.md").read_text()
        self.assertIn("JUDGE-EVIDENCE", text, "a round verdict's blocking finding is gated exactly the same")

    def test_the_judge_template_says_the_quote_is_verified(self):
        # #139: the template is the judge's only reading of the rule — it must say the kernel checks
        # the quote against the cited file, so an invented excerpt never survives a round
        text = (self.REPO / "templates" / "judge.md").read_text()
        self.assertIn("verifies the quote against the cited file", text)

    def test_the_round_template_allows_the_honest_empty_concerns(self):
        # #156: template and kernel agree — a round `concerns` may carry no finding at all when a
        # previous nit stands: the recheck says `not fixed`, the nit is never reopened in findings
        text = (self.REPO / "templates" / "judge-round.md").read_text()
        self.assertIn("`findings: []`", text)
        self.assertIn("never reopened", text)

    def test_the_guarantees_table_pins_the_evidence_gate(self):
        row = next(r for r in wave.GUARANTEES if "JUDGE-EVIDENCE" in r[2])
        self.assertTrue(row[3], "the promise is pinned by a test")
        self.assertIn("never", row[0], "refuse, never a silent demotion — the issue's ADR call")
        self.assertIn("nits", row[0], "nits never need evidence and never block")

    def test_the_guarantees_table_pins_quote_grounding(self):
        # #139, item 4: the grounding promise has its own row, pinned by a test
        rows = [r for r in wave.GUARANTEES if "quote not found in the cited file" in r[2]]
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(rows[0][3], "the promise is pinned by a test")
        self.assertIn("whitespace", rows[0][0], "the normalization whitelist is part of the promise")

    def test_the_guarantees_table_pins_the_patch_anchor(self):
        # #108, item 3, gated at the wave's final review: the patch-anchor promise has its row
        row = next(r for r in wave.GUARANTEES if "judge_patch_problems" in r[1])
        self.assertTrue(row[3], "the promise is pinned by a test")
        self.assertIn("never certifies", row[0], "a verdict is bound to the diff it judged, not just a head")
        self.assertIn("JUDGE-PATCH-STALE", row[2])

    def test_the_docs_flag_lists_name_all_six_refusals(self):
        for path in ("README.md", "skills/wave/SKILL.md", "docs/index.html"):
            text = (self.REPO / path).read_text()
            for flag in ("JUDGE-PATCH-STALE", "JUDGE-REALITY-BLOCKER", "JUDGE-EVIDENCE"):
                self.assertIn(flag, text, f"{path} names {flag}")


def seed_round(pr: int, previous: list[dict], statuses: list[str]) -> Path:
    """Seed a round verdict at the current head: it names the findings it was asked to re-check and answers each."""
    f = judge_pass(pr)
    body = json.loads(f.read_text())
    body["previous"] = previous
    body["recheck"] = [{"file": pf["file"], "line": pf["line"], "status": s} for pf, s in zip(previous, statuses)]
    f.write_text(json.dumps(body))
    return f


ROUND_COMMITS = 0


def push_new_commit(path: str) -> str:
    """One more commit on feat/4-x: the head moves, the previous verdict goes stale, the delta is `path`.

    The content differs every call: a second identical commit would be empty and refused.
    """
    global ROUND_COMMITS
    ROUND_COMMITS += 1
    text = f"round {ROUND_COMMITS}\n"
    sandbox()
    git("checkout", "-q", "feat/4-x")
    (CLONE_PATH / path).write_text(text)
    git("add", path)
    git("commit", "-q", "-m", f"feat/4-x: {path} round {ROUND_COMMITS}")
    git("push", "-q", "origin", "feat/4-x")
    git("checkout", "-q", "main")
    return text


class Severity(unittest.TestCase):
    """Only a `fail` verdict or a `blocking` finding refuses a merge; concerns carrying nits alone do not."""

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def test_fail_still_blocks(self):
        judge_pass(20, "fail")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout)

    def test_a_blocking_finding_inside_concerns_blocks(self):
        judge_pass(20, "concerns", severity="blocking")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout)

    def test_concerns_with_only_nits_does_not_block(self):
        judge_pass(20, "concerns", severity="nit")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("nit", p.stdout, "the owner still sees the nits")

    def test_the_severity_must_be_blocking_or_nit(self):
        for severity in ("meh", "", None):
            with self.subTest(severity=severity):
                f = judge_pass(20, "concerns", severity=severity)
                body = json.loads(f.read_text())
                if severity is None:
                    del body["findings"][0]["severity"]
                else:
                    body["findings"][0]["severity"] = severity
                f.write_text(json.dumps(body))
                p = run_wave("judge", "20")
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertIn("JUDGE-MISSING", p.stdout, f"{severity!r}: not a severity the kernel knows")


class PatchStaleness(unittest.TestCase):
    """#108: a verdict certifies a diff, not just a head sha — round 2 on PR #107 re-read a stale
    `judge-107.patch` and certified a head whose diff it never saw. The kernel anchors the patch:
    `wave judge` records the patch content's sha256 at cut time in a sidecar (`judge-<PR>.patch.sha`,
    head + patch_sha), the verdict may carry the same `patch_sha`, and `judge_check` refuses
    (`JUDGE-PATCH-STALE`) when the patch on disk is not the diff the verdict certified. Re-cutting
    the patch invalidates the previous verdict explicitly."""

    def tearDown(self):
        for f in ("judge-20.json", "judge-20.patch", "judge-20.patch.sha",
                  "judge-20.delta.patch", "judge-20.delta.patch.sha"):
            (HANDOFFS / f).unlink(missing_ok=True)

    def digest(self, name: str = "judge-20.patch") -> str:
        return hashlib.sha256((HANDOFFS / name).read_bytes()).hexdigest()

    def anchor(self) -> dict:
        return json.loads((HANDOFFS / "judge-20.patch.sha").read_text())

    def verdict_with_patch_sha(self, patch_sha):
        HANDOFFS.mkdir(parents=True, exist_ok=True)
        VERDICT.write_text(json.dumps(
            {"verdict": "pass", "head_sha": head_sha(), "reality": "clean", "findings": [], "patch_sha": patch_sha}))

    def test_the_cut_records_the_patch_sha_of_the_round_in_the_sidecar(self):
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # nothing has been judged yet
        a = self.anchor()
        self.assertEqual(a["head"], head_sha(), "the sidecar names the head the patch was cut at")
        self.assertEqual(a["patch_sha"], self.digest(), "the sidecar names the sha256 of the patch content")
        self.assertIn(self.digest(), p.stdout, "the printed sha256 is what the judge copies into the verdict")

    def test_a_verdict_carrying_its_own_patch_sha_is_fresh(self):
        run_wave("judge", "20")
        self.verdict_with_patch_sha(self.digest())
        p = run_wave("judge", "20")  # a same-head re-cut writes the same bytes: the sha still matches
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_a_verdict_whose_patch_sha_is_not_the_disk_patch_is_refused(self):
        run_wave("judge", "20")
        self.verdict_with_patch_sha("0" * 64)
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-PATCH-STALE", p.stdout, "the verdict names a diff it did not judge")

    def test_a_patch_sha_in_the_verdict_must_be_a_sha256(self):
        for bad in ("abc", "0" * 63, "Z" * 64):
            with self.subTest(bad=bad):
                self.verdict_with_patch_sha(bad)
                p = run_wave("judge", "20")
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertIn("JUDGE-MISSING", p.stdout, f"{bad!r}: not a digest the kernel knows")
                self.assertIn("patch_sha", p.stdout)

    def merge(self):
        before = len(gh_calls())
        p = run_wave("merge", "20", "--yes")
        merges = [c for c in gh_calls()[before:] if c[:2] == ["pr", "merge"]]
        return p, merges

    def test_a_patch_tampered_after_the_verdict_is_refused_at_merge(self):
        run_wave("judge", "20")
        judge_pass(20)
        (HANDOFFS / "judge-20.patch").write_text("# tampered after the verdict\n")
        p, merges = self.merge()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-PATCH-STALE", p.stdout + p.stderr)
        self.assertEqual(merges, [], "nothing merged")

    def test_a_verdict_for_a_head_whose_patch_was_cut_earlier_is_refused(self):
        # the #107 bug: the patch is cut at head H, a push moves the head, the judge reads the
        # stale patch and certifies the new head — head_sha matches, so only the anchor can refuse
        run_wave("judge", "20")
        push_new_commit("g2.txt")
        judge_pass(20, sha=head_sha())
        p, merges = self.merge()
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-PATCH-STALE", p.stdout + p.stderr,
                      "the verdict certifies a head whose diff was never cut into this patch")
        self.assertEqual(merges, [], "nothing merged")

    def test_recutting_the_patch_invalidates_the_previous_verdict_explicitly(self):
        judge_pass(20)
        run_wave("judge", "20")  # a fresh pass at the current head
        push_new_commit("g2.txt")
        p = run_wave("judge", "20")  # the re-cut: the old verdict certified the old cut
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn(f"previous verdict invalidated: patch re-cut at {head_sha()}", p.stdout)
        self.assertIn("JUDGE-STALE", p.stdout, "the re-cut also moves the head: the old verdict is stale")

    def test_a_same_head_recut_leaves_the_verdict_standing(self):
        judge_pass(20)
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("previous verdict invalidated", p.stdout,
                         "the same head cuts the same bytes: nothing was invalidated")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("previous verdict invalidated", p.stdout)

    def test_the_schemas_anchor_is_optional_but_checked(self):
        good = {"verdict": "pass", "head_sha": "0" * 40, "reality": "clean", "findings": []}
        self.assertEqual(wave.verdict_problems({**good, "patch_sha": "a" * 64}), [])
        self.assertTrue(wave.verdict_problems({**good, "patch_sha": "abc"}))
        self.assertTrue(wave.verdict_problems({**good, "patch_sha": "a" * 64 + "\n"}))
        self.assertEqual(wave.verdict_problems(good), [], "a verdict without the anchor is still schema-valid")


class Round(unittest.TestCase):
    """`wave judge 20 --since`: the previous verdict's findings come back, the patch is only the delta."""

    def setUp(self):
        self.prev_sha = head_sha()
        self.prev_verdict = HANDOFFS / "judge-20.json"

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def test_the_delta_patch_holds_only_the_delta_and_the_prompt_cites_every_previous_finding(self):
        # concerns carrying a nit only, and no recheck: nothing of the round contract can refuse yet, so the
        # refusal is the sha (JUDGE-STALE) and the finding text on stdout can only come from the prompt
        judge_pass(20, "concerns", severity="nit")  # the previous round's verdict, at the head it judged
        push_new_commit("g2.txt")
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # the verdict is stale: nothing judged this round yet
        delta = HANDOFFS / "judge-20.delta.patch"
        self.assertTrue(delta.exists(), p.stdout)
        repo = wave.Repo.get("o/r")
        self.assertEqual(delta.read_text(), repo.git(["diff", self.prev_sha, head_sha()]),
                         "the patch is the delta since the previous verdict's head, nothing else")
        self.assertNotIn("g.txt", delta.read_text(), "the first round's file is not in the delta")
        self.assertIn("the seeded fault", p.stdout, "the prompt cites each previous finding")
        self.assertIn("g.txt:1", p.stdout, "the prompt cites each previous finding by file and line")
        self.assertIn(self.prev_sha, p.stdout)

    def test_a_previous_head_that_is_not_an_ancestor_is_named_not_silent(self):
        # a rebase rewrites the head: the "delta" against the old verdict is the whole diff, and the output says so
        other = wave.Repo.get("o/r").git(["rev-parse", "origin/t/c"]).strip()
        judge_pass(20, sha=other)
        push_new_commit("g2.txt")
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("not an ancestor", p.stdout, "a silent whole-diff delta would lie about convergence")

    def test_since_without_a_previous_verdict_is_refused(self):
        push_new_commit("g2.txt")
        self.assertFalse(self.prev_verdict.exists())
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("--since", p.stdout)
        self.assertIn("whole-diff", p.stdout, "the refusal names the recovery")

    def test_a_round_verdict_at_the_current_head_is_fresh(self):
        judge_pass(20)
        push_new_commit("g2.txt")  # the seeded verdict goes stale
        seed_round(20, [{"file": "g.txt", "line": 1, "severity": "nit", "note": "the seeded fault"}], ["fixed"])
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_a_round_verdict_answers_every_previous_finding(self):
        judge_pass(20, "concerns", severity="nit")
        push_new_commit("g2.txt")
        seed_round(20, [{"file": "g.txt", "line": 1, "severity": "nit", "note": "the seeded fault"}], ["not fixed"])
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def seed_empty_concerns(self):
        """#156: the round fixed the blocking finding, an earlier nit stands (never reopened) — the honest
        verdict is `concerns` with no finding at all, justified by the `not fixed` in its recheck."""
        f = seed_round(20, [{"file": "g.txt", "line": 1, "severity": "nit", "note": "the seeded fault"}], ["not fixed"])
        body = json.loads(f.read_text())
        body["verdict"] = "concerns"
        body["findings"] = []
        f.write_text(json.dumps(body))
        return f

    def test_a_round_concerns_with_an_empty_findings_is_accepted(self):
        judge_pass(20, "concerns", severity="nit")  # the previous round's verdict: one nit, the only finding
        push_new_commit("g2.txt")  # the fix round: the blocking work landed, the nit still stands
        self.seed_empty_concerns()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("concerns", p.stdout)

    def test_a_whole_diff_concerns_still_needs_a_finding(self):
        judge_pass(20, "concerns", severity="nit")
        body = json.loads(VERDICT.read_text())
        body["findings"] = []  # whole mode has no recheck to justify an empty one
        VERDICT.write_text(json.dumps(body))
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("a concerns names at least one finding", p.stdout)

    def test_a_recheck_that_skips_a_previous_finding_is_refused_by_name(self):
        judge_pass(20, "concerns", severity="nit")
        push_new_commit("g2.txt")
        seed_round(20, [{"file": "g.txt", "line": 1, "severity": "nit", "note": "the seeded fault"},
                        {"file": "g2.txt", "line": 1, "severity": "blocking", "note": "delta fault"}], ["fixed", "fixed"])
        f = HANDOFFS / "judge-20.json"
        body = json.loads(f.read_text())
        body["recheck"] = body["recheck"][:1]  # one answer short
        f.write_text(json.dumps(body))
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("recheck does not answer previous finding g2.txt:1", p.stdout)

    def test_a_non_object_previous_entry_is_a_typed_refusal_not_a_crash(self):
        push_new_commit("g2.txt")
        f = judge_pass(20)
        body = json.loads(f.read_text())
        body["previous"] = ["the delta broke nothing"]
        body["recheck"] = [{"file": "g.txt", "line": 1, "status": "fixed"}]
        f.write_text(json.dumps(body))
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr, "a malformed verdict is refused, never a crash")
        self.assertIn("previous[0] must be a finding", p.stdout)

    def test_a_round_verdict_without_previous_is_refused(self):
        push_new_commit("g2.txt")
        f = judge_pass(20)
        body = json.loads(f.read_text())
        body["recheck"] = [{"file": "g.txt", "line": 1, "status": "fixed"}]  # answers nobody: no `previous` named
        f.write_text(json.dumps(body))
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("previous", p.stdout)

    def test_staleness_still_wins_over_the_round_contract(self):
        judge_pass(20)  # a stale whole-diff verdict, no recheck, no previous
        push_new_commit("g2.txt")
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-STALE[", p.stdout)

    def test_a_round_verdict_without_the_recheck_evidence_is_refused(self):
        push_new_commit("g2.txt")
        judge_pass(20)  # fresh at this head, but no recheck: the round never answered the previous findings
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("recheck", p.stdout)

    def test_a_nonsense_recheck_is_refused(self):
        push_new_commit("g2.txt")
        f = judge_pass(20)
        body = json.loads(f.read_text())
        body["recheck"] = [{"file": "g.txt", "line": 1, "status": "maybe"}]
        f.write_text(json.dumps(body))
        p = run_wave("judge", "20", "--since")
        # prev and verdict share one file: the refusal may come from the previous-verdict check or the round
        # verdict check, but both name the same broken entry and both refuse
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("recheck[0].status must be fixed|not fixed", p.stdout)

    def test_a_round_verdict_for_an_older_head_is_stale(self):
        judge_pass(20)  # a pass at the previous head: only the sha can refuse it now
        push_new_commit("g2.txt")
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-STALE[", p.stdout,
                      "the flag branch, not the instruction text that names all three flags: staleness wins over a missing recheck")
        self.assertIn(self.prev_sha[:7], p.stdout, "the refusal names both shas")
        self.assertIn(head_sha()[:7], p.stdout)


class RoundDeadlock(unittest.TestCase):
    """#145: a round verdict (`--since`) must stay validable. The judge that follows templates/judge-round.md
    writes the DELTA's `patch_sha` into the verdict — and then no command accepted it: whole-mode `wave judge`
    (and `verify`, `order`, `merge`, which re-run `judge_check` without `--since`) compared it against the WHOLE
    patch (`JUDGE-PATCH-STALE`), and re-running `wave judge <PR> --since` treated the round verdict as a previous
    one and re-cut `diff(head, head)` — an empty delta — over the certified one, destroying it. The verdict was
    deadlocked: refused everywhere, its evidence gone. ADR (a): a round verdict is recognised by provenance —
    its `patch_sha` matches the delta sidecar's anchor (`judge-<PR>.delta.patch.sha`) and the anchor's head is
    the verdict's `head_sha` — never by a schema field, and a `--since` that would re-cut nothing refuses and
    preserves the certified delta."""

    def setUp(self):
        HANDOFFS.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for f in ("judge-20.json", "judge-20.patch", "judge-20.patch.sha",
                  "judge-20.delta.patch", "judge-20.delta.patch.sha"):
            (HANDOFFS / f).unlink(missing_ok=True)

    def write_round_verdict(self) -> tuple[Path, str]:
        """The judge's step: from the verdict on disk (stale, whole), write the round verdict with the delta's
        patch_sha, exactly as templates/judge-round.md instructs — the delta's findings answer the previous ones."""
        delta = HANDOFFS / "judge-20.delta.patch"
        digest = hashlib.sha256(delta.read_bytes()).hexdigest()
        body = json.loads(VERDICT.read_text())  # the stale whole verdict: its findings are what the round re-checks
        body.update({"head_sha": head_sha(), "patch_sha": digest, "reality": "clean", "verdict": "pass", "findings": [],
                     "previous": body["findings"],
                     "recheck": [{"file": f["file"], "line": f["line"], "status": "fixed"} for f in body["findings"]]})
        VERDICT.write_text(json.dumps(body))
        return delta, digest

    def round_fixture(self) -> tuple[Path, str]:
        """The documented round up to the verdict: a whole verdict (one nit) -> push -> `--since` cut -> the
        judge writes the round verdict with the delta's patch_sha, exactly as the round template instructs."""
        judge_pass(20, "concerns", severity="nit")  # the whole round's verdict, at the head it judged
        push_new_commit("g2.txt")
        p = run_wave("judge", "20", "--since")  # the cut: the delta and its anchor, the round template on stdout
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)  # nothing judged this round yet
        return self.write_round_verdict()

    def test_whole_mode_validates_the_round_verdict_against_the_delta(self):
        self.round_fixture()
        p = run_wave("judge", "20")  # no --since: the way `verify`, `order` and `merge` re-check it too
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("JUDGE-PATCH-STALE", p.stdout, "the verdict certifies the delta, not the whole patch")
        self.assertIn("verdict pass", p.stdout)

    def test_since_at_the_certified_head_refuses_and_preserves_the_delta(self):
        delta, _ = self.round_fixture()
        before, anchor_before = delta.read_bytes(), (HANDOFFS / "judge-20.delta.patch.sha").read_bytes()
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("o veredito no disco já certifica este head", p.stdout)
        self.assertIn("sem `--since` para validar", p.stdout, "the refusal names the command that does validate")
        self.assertNotIn("JUDGE-PATCH-STALE", p.stdout)
        self.assertEqual(delta.read_bytes(), before, "the certified delta survives the refused re-cut, byte-identical")
        self.assertEqual((HANDOFFS / "judge-20.delta.patch.sha").read_bytes(), anchor_before)

    def test_the_documented_sequence_never_deadlocks(self):
        judge_pass(20, "concerns", severity="nit")
        p = run_wave("judge", "20")  # cut -> judge writes -> re-run: the whole verdict validates
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        push_new_commit("g2.txt")  # the verdict goes stale; the round re-judges the delta
        p = run_wave("judge", "20", "--since")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.write_round_verdict()  # the judge writes the round verdict from the stale whole one
        p = run_wave("judge", "20")  # re-run: the round verdict validates too — no deadlock
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("JUDGE-PATCH-STALE", p.stdout)
        plan_file = TMP / "plan-judge-round.json"
        p = run_wave("order", "20", "--plan", str(plan_file))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIsNone(json.loads(plan_file.read_text())["repos"]["o/r"]["judges"]["20"]["flag"],
                          "every command that re-runs judge_check accepts the round verdict")
        p = run_wave("judge", "20", "--since")  # nothing left to cut: refuse, keep the certified delta
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("o veredito no disco já certifica este head", p.stdout)
        self.assertTrue((HANDOFFS / "judge-20.delta.patch").read_bytes(),
                        "the certified delta is not overwritten by an empty one")

    def test_a_verdict_whose_patch_sha_matches_neither_side_is_still_refused(self):
        self.round_fixture()
        body = json.loads(VERDICT.read_text())
        body["patch_sha"] = "0" * 64
        VERDICT.write_text(json.dumps(body))
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-PATCH-STALE", p.stdout, "provenance never whitewashes a patch_sha that matches nothing")

    def test_a_whole_verdict_still_validates_when_a_round_verdict_exists_next_to_it(self):
        self.round_fixture()
        run_wave("judge", "20")  # the whole cut now exists too; the round verdict still validates against the delta
        body = json.loads(VERDICT.read_text())
        body["patch_sha"] = hashlib.sha256((HANDOFFS / "judge-20.patch").read_bytes()).hexdigest()
        del body["previous"], body["recheck"]  # a whole verdict, certified against the whole patch
        VERDICT.write_text(json.dumps(body))
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertNotIn("JUDGE-PATCH-STALE", p.stdout)

    def test_the_round_template_still_hands_the_judge_the_delta_sha(self):
        text = (WAVE.parent.parent / "templates" / "judge-round.md").read_text()
        self.assertIn('"patch_sha": "{{PATCH_SHA}}"', text, "the judge's contract is unchanged: it copies the delta's sha256")
        self.assertIn("Copy it verbatim into the verdict's `patch_sha`", text)


class QuoteGrounding(unittest.TestCase):
    """#139: the quote is the tamper-evident half of the evidence gate — `judge_check` verifies it against
    the cited file, re-read read-only at the verdict's head, as a substring after one normalization: runs
    of whitespace collapse to a single space (spaces, tabs, newlines, leading and trailing); case,
    punctuation and the words themselves are compared exactly, never normalized. An invented quote is
    refused with JUDGE-EVIDENCE and the reason "quote not found in the cited file", exactly like a
    blocking finding without a quote; so is a citation to a file the verdict's head does not have. Nits
    are never grounded (#139 out of scope)."""

    def tearDown(self):
        VERDICT.unlink(missing_ok=True)

    def seed(self, findings, verdict="concerns"):
        HANDOFFS.mkdir(parents=True, exist_ok=True)
        VERDICT.write_text(json.dumps({"verdict": verdict, "head_sha": head_sha(), "reality": "clean", "findings": findings}))

    def blocking(self, **extra):
        return {"file": "g.txt", "line": 1, "severity": "blocking", "note": "the seeded fault",
                "evidence": "verified", "quote": "g", **extra}

    def test_a_real_quote_passes_the_grounding_gate(self):
        self.seed([self.blocking()], verdict="fail")
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout)
        self.assertNotIn("JUDGE-EVIDENCE", p.stdout)

    def test_an_invented_quote_is_refused(self):
        self.seed([self.blocking(quote="there is no such line in this file")])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout)
        self.assertIn("quote not found in the cited file", p.stdout)

    def test_a_quote_for_a_file_the_head_does_not_have_is_refused(self):
        self.seed([self.blocking(file="ghost.txt", line=3)])
        p = run_wave("judge", "20")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout)
        self.assertIn("ghost.txt", p.stdout, "the refusal names the file the citation points to")
        self.assertIn("quote not found in the cited file", p.stdout)

    def test_whitespace_runs_are_normalized_not_the_case_or_the_words(self):
        # the whitelist, pinned: whitespace — runs of it, any kind, at the ends too — is normalized;
        # case, punctuation and the words are compared exactly. f.txt is "one\ntwo\n" at the verdict's head.
        for good in ("one", "  one  ", "one\t", "one\ntwo", "one two", "one\ntwo\n"):
            with self.subTest(quote=good):
                self.seed([self.blocking(file="f.txt", line=1, quote=good)], verdict="fail")
                p = run_wave("judge", "20")
                self.assertIn("JUDGE-FAIL", p.stdout, p.stdout + p.stderr)
                self.assertNotIn("JUDGE-EVIDENCE", p.stdout)
        for bad in ("ONE", "One", "one!", "one two three", "tw o"):
            with self.subTest(quote=bad):
                self.seed([self.blocking(file="f.txt", line=1, quote=bad)], verdict="fail")
                p = run_wave("judge", "20")
                self.assertIn("JUDGE-EVIDENCE", p.stdout, p.stdout + p.stderr)
                self.assertIn("quote not found in the cited file", p.stdout)

    def test_merge_refuses_an_invented_quote(self):
        # ADR (a): the grounding is judged at the moment that refuses the merge, so the merge path
        # re-derives it — an invented quote never reaches a squash
        self.seed([self.blocking(quote="there is no such line in this file")])
        before = len(gh_calls())
        p = run_wave("merge", "20", "--yes")
        merges = [c for c in gh_calls()[before:] if c[:2] == ["pr", "merge"]]
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("JUDGE-EVIDENCE", p.stdout + p.stderr)
        self.assertEqual(merges, [], "nothing merged")


if __name__ == "__main__":
    unittest.main()
