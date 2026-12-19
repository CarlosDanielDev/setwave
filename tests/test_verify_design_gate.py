"""#179: `wave verify` calls the design gate of setdesign (ADR 0001, option A; contract in
setdesign/docs/GATE-CONTRACT.md) when the repo declares `design_gate` in `.wave.json`.

setwave carries the hook and no design logic: it hands the gate the issue, its labels, the changed paths
and a tree of the PR head, and reads one JSON line plus an exit code. The plugin here is a stub that
speaks the contract; what the checks inside decide is setdesign's business. o/dg is the world: PR 91's
issue carries `interface`, PR 92 is a plain script change, PR 93 touches a stylesheet without the label.
Run: python3 -m unittest tests.test_verify_design_gate
"""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from helpers import TMP, git, run_wave, sandbox, wave  # noqa: E402

DG = TMP / "dg"
REG = TMP / "config" / "repos.json"
PLUGIN = TMP / "dg-plugin"  # what `design_gate` points at: a stand-in for an installed setdesign
CALLS = PLUGIN / "calls.jsonl"

STUB = r'''#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
root = os.path.dirname(here)
mode = json.load(open(os.path.join(root, "mode.json")))
a = sys.argv[1:]
arg = lambda k: a[a.index(k) + 1] if k in a else None
diff = arg("--diff")
with open(os.path.join(root, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": a, "diff": open(diff).read().split() if diff else None,
                        "target_files": sorted(os.listdir(arg("--target"))) if arg("--target") else None}) + "\n")
if "raw" in mode:
    print(mode["raw"])
else:
    print(json.dumps({"schema": 1, "status": mode["status"], "issue": int(arg("--issue")), "triggered": mode.get("triggered", True),
                      "trigger": "label", "checks": mode.get("checks", []), "ui_files": [], "warnings": mode.get("warnings", [])}))
sys.exit(mode.get("exit", 0))
'''


def setUpModule():
    sandbox()
    if not DG.exists():
        bare = TMP / "remote" / "o" / "dg.git"
        git("init", "-q", "--bare", str(bare), cwd=TMP)
        git("clone", "-q", str(bare), str(DG), cwd=TMP)
        (DG / ".wave.json").write_text(json.dumps({"base": "main"}))
        git("add", ".", cwd=DG)
        git("commit", "-q", "-m", "base", cwd=DG)
        git("push", "-q", "origin", "main", cwd=DG)
        for branch, path in (("feat/91-screen", "Hero.tsx"), ("feat/92-script", "run.sh"), ("feat/93-style", "site.css")):
            git("checkout", "-q", "-b", branch, "main", cwd=DG)
            (DG / path).write_text(f"{path}\n")
            git("add", ".", cwd=DG)
            git("commit", "-q", "-m", f"{branch}: {path}", cwd=DG)
            git("push", "-q", "origin", branch, cwd=DG)
            git("checkout", "-q", "main", cwd=DG)
    reg = json.loads(REG.read_text())
    reg["repos"]["o/dg"] = {"path": str(DG)}
    REG.write_text(json.dumps(reg))
    (PLUGIN / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (PLUGIN / ".claude-plugin" / "plugin.json").write_text('{"name": "setdesign"}\n')
    (PLUGIN / "scripts").mkdir(exist_ok=True)
    (PLUGIN / "scripts" / "design_gate.py").write_text(STUB)


def repo_with(plugin: Path | None = PLUGIN) -> "wave.Repo":
    entry = {"path": str(DG)}
    if plugin is not None:
        entry["design_gate"] = str(plugin)
    return wave.Repo("o/dg", entry)


def pr(n: int, branch: str) -> dict:
    return {"number": n, "headRefName": branch, "baseRefName": "main", "body": f"## Done when\n\n- [ ] it works — prova: `true` — owner: implementer\n\nCloses #{n}\n\n## Simplify\n\nno findings\n", "title": "t", "mergeable": "MERGEABLE"}


def set_mode(**mode):
    (PLUGIN / "mode.json").write_text(json.dumps(mode))
    CALLS.unlink(missing_ok=True)


def calls() -> list[dict]:
    return [json.loads(l) for l in CALLS.read_text().splitlines()] if CALLS.exists() else []


class VerifyCallsTheDesignGate(unittest.TestCase):
    def setUp(self):
        set_mode(status="pass")

    def test_an_interface_issue_hands_the_gate_its_labels_diff_and_tree(self):
        r = wave.verify_one(repo_with(), pr(91, "feat/91-screen"))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["design_gate"]["status"], "pass")
        (c,) = calls()
        a = c["argv"]
        self.assertEqual(a[a.index("--issue") + 1], "91")
        self.assertEqual(sorted(a[a.index("--labels") + 1].split(",")), ["interface", "story"])
        self.assertEqual(a[a.index("--plugin") + 1], str(PLUGIN))
        self.assertEqual(c["diff"], ["Hero.tsx"], "the changed paths of the PR, one per line")
        self.assertIn("Hero.tsx", c["target_files"], "the target is the PR head's tree, not the main checkout")

    def test_a_failing_gate_fails_verify_and_the_evidence_travels(self):
        ev = "Hero.tsx:3: purple-gradient: banned"
        set_mode(status="fail", exit=1, checks=[{"name": "slop", "script": "scripts/slop_check.py", "exit": 1, "evidence": ev}])
        r = wave.verify_one(repo_with(), pr(91, "feat/91-screen"))
        self.assertFalse(r["ok"])
        self.assertFalse(r["ok_beyond_ci"])
        self.assertEqual(r["design_gate"]["status"], "fail")
        self.assertEqual(r["design_gate"]["checks"][0]["evidence"], ev)
        self.assertIn(ev, "\n".join(wave.design_gate_flags(r)))
        self.assertIn(ev, (wave.CONFIG_DIR / "log.jsonl").read_text(), "the evidence is in the run log, the ledger of what verify saw")

    def test_every_way_the_gate_cannot_answer_is_red(self):
        for label, mode in (("exit 127", dict(raw="", exit=127)), ("exit 2", dict(raw="", exit=2)),
                            ("no JSON", dict(raw="Traceback...", exit=0)), ("pass but exit 1", dict(status="pass", exit=1)),
                            ("status error", dict(status="error", exit=0))):
            with self.subTest(label):
                set_mode(**mode)
                r = wave.verify_one(repo_with(), pr(91, "feat/91-screen"))
                self.assertFalse(r["ok"], r)
                self.assertTrue(wave.design_gate_flags(r))

    def test_a_missing_plugin_stops_an_interface_issue_with_a_clear_message(self):
        r = wave.verify_one(repo_with(TMP / "not-installed"), pr(91, "feat/91-screen"))
        self.assertFalse(r["ok"])
        self.assertEqual(r["design_gate"]["status"], "plugin_missing")
        self.assertIn("not-installed", "\n".join(wave.design_gate_flags(r)))

    def test_a_warning_without_the_label_never_blocks(self):
        set_mode(status="skipped", triggered=False, warnings=["site.css looks like UI but the issue has no `interface` label"])
        r = wave.verify_one(repo_with(), pr(93, "feat/93-style"))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["design_gate"]["warnings"], ["site.css looks like UI but the issue has no `interface` label"])
        self.assertIn("no `interface` label", "\n".join(wave.design_gate_flags(r)))


class AnIssueWithoutInterfaceIsUntouched(unittest.TestCase):
    """The regression the owner asked for: no label and no UI in the diff is exactly what ran before."""

    def setUp(self):
        set_mode(status="fail", exit=1)  # a gate that would refuse everything: it must not even be asked to speak

    def test_verify_is_the_same_dict_with_or_without_the_field(self):
        without = wave.verify_one(repo_with(None), pr(92, "feat/92-script"))
        set_mode(status="skipped", triggered=False)
        with_field = wave.verify_one(repo_with(), pr(92, "feat/92-script"))
        self.assertEqual(with_field, without)
        self.assertNotIn("design_gate", with_field)
        self.assertEqual(wave.design_gate_flags(with_field), [])

    def test_a_repo_without_the_field_never_runs_the_gate(self):
        r = wave.verify_one(repo_with(None), pr(91, "feat/91-screen"))
        self.assertNotIn("design_gate", r)
        self.assertEqual(calls(), [])

    def test_handoff_and_gate_list_are_byte_identical(self):
        a, b = repo_with(None), repo_with()
        iss = {"number": 92, "title": "A script", "body": "Plain issue.\n", "html_url": "https://github.com/o/dg/issues/92", "labels": []}
        self.assertEqual(wave.handoff_block(a, iss), wave.handoff_block(b, iss))
        self.assertEqual(a.gate(), b.gate())
        self.assertEqual(a.gate_sources(), b.gate_sources())
        self.assertEqual(a.gate_origin(), b.gate_origin())


class FactsAccuseAMissingPlugin(unittest.TestCase):
    def facts(self, plugin):
        reg = json.loads(REG.read_text())
        reg["repos"]["o/dg"] = {"path": str(DG), **({"design_gate": str(plugin)} if plugin else {})}
        REG.write_text(json.dumps(reg))
        p = run_wave("facts", "o/dg")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        return json.loads(p.stdout)

    def tearDown(self):
        reg = json.loads(REG.read_text())
        reg["repos"]["o/dg"] = {"path": str(DG)}
        REG.write_text(json.dumps(reg))

    def test_facts_names_the_missing_plugin(self):
        f = self.facts(TMP / "not-installed")
        self.assertFalse(f["design_gate"]["present"])
        self.assertIn("not-installed", f["design_gate"]["problem"])

    def test_facts_confirms_an_installed_plugin(self):
        f = self.facts(PLUGIN)
        self.assertEqual((f["design_gate"]["present"], f["design_gate"].get("problem")), (True, None))

    def test_facts_has_no_design_key_without_the_field(self):
        self.assertNotIn("design_gate", self.facts(None))


if __name__ == "__main__":
    unittest.main()
