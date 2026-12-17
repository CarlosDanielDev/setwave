"""`wave plan` survives its own partial runs (#164).

A real run died on a gh 503 in the reference-filling loop and left issues with unfilled
`{{key}}` bodies, no numbers.json and a re-run that refused instead of finishing. Here, against
the fake gh with state: a transient 5xx is retried; a failure past the retries still exits non-zero
naming the step and the issues it created, with the key->number map on disk; a plain re-run over an
interrupted run's directory finishes it (no new issues, labels repaired, references filled); a
same-title issue this plan did not create is still refused; a label gh dropped is applied back (or
the run fails naming the issue and the label); and every creation prints its progress line flushed,
so a caller that detaches mid-run still sees it.
"""
import json
import os
import queue
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

from helpers import TMP, WAVE, sandbox


def plan_dir(name: str, rows, deps=()) -> Path:
    d = TMP / name
    d.mkdir()
    (d / "index.tsv").write_text("".join("\t".join(r) + "\n" for r in rows))
    if deps:
        (d / "deps.tsv").write_text("".join("\t".join(x) + "\n" for x in deps))
    return d


def state_of(name: str) -> Path:
    return TMP / f"gh-state-{name}.json"


class PlanCase:  # a mixin: each class below runs as its own TestCase
    def run_plan(self, d, log, state: Path | None = None, **extra) -> subprocess.CompletedProcess:
        logf = TMP / f"gh-{log}.log"
        for f in (logf, Path(str(logf) + ".503")):
            f.unlink(missing_ok=True)
        st = state or state_of(log)
        if state is None:
            st.unlink(missing_ok=True)  # a shared state file (a re-run over the same world) is kept
        env = {**os.environ, "FAKE_GH_LOG": str(logf), "FAKE_GH_STATE": str(st), **extra}
        return subprocess.run([sys.executable, str(WAVE), "plan", str(d)], cwd=sandbox(),
                              capture_output=True, text=True, env=env)

    def calls(self, log) -> list[list[str]]:
        logf = TMP / f"gh-{log}.log"
        return [json.loads(l) for l in logf.read_text().splitlines()] if logf.exists() else []

    def issues(self, log) -> list[dict]:
        f = state_of(log)
        return json.loads(f.read_text())["issues"] if f.exists() else []

    def bodies(self, log) -> dict[str, str]:
        return {i["title"]: i["body"] for i in self.issues(log)}


class Retry(PlanCase, unittest.TestCase):
    def test_a_503_in_the_fill_step_is_retried_and_the_run_finishes(self):
        d = plan_dir("plan-t1", [["p1", "Forward ref one", "-", "-"],
                                 ["p2", "Backward ref one", "-", "-"]])
        (d / "p1.md").write_text("Blocked by {{p2}}.\n")
        (d / "p2.md").write_text("Leaf body.\n")
        p = self.run_plan(d, "t1", FAKE_GH_CREATE="40", FAKE_GH_EDIT="1", FAKE_GH_API_WRITE="1",
                          FAKE_GH_503="issue edit|1")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(json.loads((d / "numbers.json").read_text()), {"p1": 40, "p2": 41})
        bodies = self.bodies("t1")
        self.assertNotIn("{{", "".join(bodies.values()), "a body still carries an unfilled reference")
        self.assertIn("#41", bodies["Forward ref one"])
        edits = [c for c in self.calls("t1") if c[:2] == ["issue", "edit"]]
        self.assertEqual(len(edits), 2, f"the failed edit was retried once: {edits}")


class PastRetries(PlanCase, unittest.TestCase):
    def test_a_fill_that_fails_past_the_retries_names_the_step_its_issues_and_the_map(self):
        d = plan_dir("plan-t2", [["p1", "Forward ref two", "-", "-"],
                                 ["p2", "Backward ref two", "-", "-"]])
        (d / "p1.md").write_text("Blocked by {{p2}}.\n")
        (d / "p2.md").write_text("Leaf body.\n")
        p = self.run_plan(d, "t2", FAKE_GH_CREATE="40", FAKE_GH_EDIT="1", FAKE_GH_API_WRITE="1",
                          FAKE_GH_503="issue edit|99")
        self.assertNotEqual(p.returncode, 0)
        err = p.stdout + p.stderr
        self.assertIn("references", err, "the step that failed is named")
        self.assertIn("p1 -> #40", err, "the issues created so far are named")
        self.assertIn("p2 -> #41", err)
        self.assertEqual(json.loads((d / "numbers.json").read_text()), {"p1": 40, "p2": 41},
                         "the key->number map survives the failure")


class Resume(PlanCase, unittest.TestCase):
    def test_a_rerun_finishes_an_interrupted_run_without_creating_anything(self):
        d = plan_dir("plan-t3", [["p1", "Forward ref three", "bug", "-"],
                                 ["p2", "Backward ref three", "-", "p1"]],
                     deps=[["p2", "p1"]])
        (d / "p1.md").write_text("Unblocks {{p2}}.\n")
        (d / "p2.md").write_text("Depends on {{p1}}.\n")
        shared = TMP / "gh-state-t3.json"
        shared.unlink(missing_ok=True)
        common = {"FAKE_GH_CREATE": "40", "FAKE_GH_API_WRITE": "1", "FAKE_GH_EDIT": "1"}
        p1 = self.run_plan(d, "t3a", state=shared, FAKE_GH_503="issue edit|99", **common)
        self.assertNotEqual(p1.returncode, 0, p1.stdout + p1.stderr)
        self.assertEqual(json.loads((d / "numbers.json").read_text()), {"p1": 40, "p2": 41},
                         "the interrupted run left its key->number map")
        before = json.loads(shared.read_text())
        p2 = self.run_plan(d, "t3b", state=shared, **common)
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        after = json.loads(shared.read_text())["issues"]
        self.assertEqual([i["number"] for i in after], [i["number"] for i in before["issues"]],
                         "the re-run created no new issue")
        self.assertEqual([i["labels"] for i in after], [i["labels"] for i in before["issues"]],
                         "the re-run changed no label")
        self.assertFalse([c for c in self.calls("t3b") if c[:2] == ["issue", "create"]])
        self.assertFalse([c for c in self.calls("t3b") if c[0] == "api" and "POST" in c],
                         "existing links are not re-posted")
        bodies = {i["title"]: i["body"] for i in json.loads(shared.read_text())["issues"]}
        self.assertNotIn("{{", "".join(bodies.values()), "a body still carries an unfilled reference")
        self.assertIn("#41", bodies["Forward ref three"])


class Foreign(PlanCase, unittest.TestCase):
    def test_a_same_title_issue_this_plan_did_not_create_is_still_refused(self):
        d = plan_dir("plan-t4", [["f1", "An open issue that is not an epic", "-", "-"]])
        (d / "f1.md").write_text("Body.\n")
        p = self.run_plan(d, "t4", FAKE_GH_CREATE="50", FAKE_GH_EDIT="1", FAKE_GH_API_WRITE="1")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("already exist", p.stdout + p.stderr)
        self.assertFalse((d / "numbers.json").exists(), "nothing was recorded for a refused plan")


class Labels(PlanCase, unittest.TestCase):
    def test_a_label_gh_dropped_is_added_back(self):
        d = plan_dir("plan-t5", [["p1", "Labelled leaf five", "bug,perf", "-"]])
        (d / "p1.md").write_text("Body.\n")
        p = self.run_plan(d, "t5", FAKE_GH_CREATE="60", FAKE_GH_EDIT="1", FAKE_GH_DROP_LABEL="perf")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.issues("t5")[0]["labels"], ["bug", "perf"], "the dropped label was applied")
        self.assertTrue([c for c in self.calls("t5") if "--add-label" in c],
                        "the fix went through gh issue edit --add-label")

    def test_a_label_that_cannot_be_added_fails_the_run_naming_issue_and_label(self):
        d = plan_dir("plan-t5b", [["p1", "Labelled leaf five b", "bug,perf", "-"]])
        (d / "p1.md").write_text("Body.\n")
        p = self.run_plan(d, "t5b", FAKE_GH_CREATE="62", FAKE_GH_DROP_LABEL="perf")
        self.assertNotEqual(p.returncode, 0, "a missing label never reports success")
        err = p.stdout + p.stderr
        self.assertIn("'perf'", err, "the missing label is named")
        self.assertIn("62", err, "the issue is named")


class Progress(PlanCase, unittest.TestCase):
    def test_each_creation_prints_flushed_while_the_run_is_still_going(self):
        d = plan_dir("plan-t6", [["q1", "Gated leaf one", "-", "-"],
                                 ["q2", "Gated leaf two", "-", "-"]])
        (d / "q1.md").write_text("Body.\n")
        (d / "q2.md").write_text("Body.\n")
        gate = TMP / "t6-gate"
        gate.unlink(missing_ok=True)
        env = {**os.environ, "FAKE_GH_LOG": str(TMP / "gh-t6.log"), "FAKE_GH_STATE": str(state_of("t6")),
               "FAKE_GH_CREATE": "70", "FAKE_GH_GATE": f"Gated leaf two::{gate}"}
        proc = subprocess.Popen([sys.executable, str(WAVE), "plan", str(d)], cwd=sandbox(),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(l) for l in proc.stdout], daemon=True).start()
        got_q1 = False
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and proc.poll() is None:
                try:
                    line = lines.get(timeout=0.2)
                except queue.Empty:
                    continue
                if line.startswith("q1 -> #"):
                    got_q1 = True
                    break
            self.assertTrue(got_q1, "the first creation's progress line never arrived mid-run")
            self.assertIsNone(proc.poll(), "progress arrived only after the run had ended")
        finally:
            gate.touch()
            proc.wait(timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr.read())


if __name__ == "__main__":
    unittest.main()
