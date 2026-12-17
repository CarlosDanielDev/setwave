"""#113 (with #156 item 3): the gate an agent runs is the repo's own declaration.

`.wave.json` on origin/<base> is what the repo says its gate is; the registry entry's `gate` — written
by an older `wave init` / `wave repos add` — is only a fallback for a repo that declares none. A
registry gate that differs from the repo's is a hard ✗ in `doctor`, naming both gates and the fix,
and only an explicit `wave repos add . --gate ...` (the `gate_explicit` marker it writes into the
entry) overrides the repo on purpose — `facts` and `dispatch`'s header always name the origin.
"""
import json
import unittest

from helpers import TMP, git, run_wave, sandbox, wave

OG = TMP / "og"  # o/origin-gate: its own sandbox (test_chain_gate builds a different repo also called o/g)
REG = TMP / "config" / "repos.json"
REPO_GATE = ["python3 -m unittest discover -s tests -v"]  # what origin/main declares
STALE = ["make obsolete-gate"]  # what an older registry entry still runs


def setUpModule():
    sandbox()
    if OG.exists():
        return
    bare = TMP / "remote" / "o" / "origin-gate.git"
    git("init", "-q", "--bare", str(bare), cwd=TMP)
    git("clone", "-q", str(bare), str(OG), cwd=TMP)
    (OG / ".wave.json").write_text(json.dumps({"base": "main", "gate": REPO_GATE}))
    git("add", ".", cwd=OG)
    git("commit", "-q", "-m", "base", cwd=OG)
    git("push", "-q", "origin", "main", cwd=OG)


def register(**entry):
    reg = json.loads(REG.read_text())
    reg["repos"]["o/origin-gate"] = {"path": str(OG), **entry}
    REG.write_text(json.dumps(reg))


class GateOrigin(unittest.TestCase):
    """The precedence, the doctor flag, the facts/dispatch origin, and the marker `repos add` writes."""

    def tearDown(self):
        reg = json.loads(REG.read_text())
        reg["repos"].pop("o/origin-gate", None)
        REG.write_text(json.dumps(reg))
        (TMP / "og-handoffs" / "2.md").unlink(missing_ok=True)

    def test_a_stale_registry_gate_never_overrides_the_repo_s_declaration(self):
        repo = wave.Repo("o/origin-gate", {"path": str(OG), "gate": STALE})  # the registry entry, as the older wave wrote it
        self.assertEqual(repo.gate(), REPO_GATE, "origin/main's `.wave.json` is what agents run")
        register(gate=STALE)
        p = run_wave("facts", cwd=OG)
        self.assertEqual(p.returncode, 0, p.stderr)
        facts = json.loads(p.stdout)
        self.assertEqual(facts["gate"], REPO_GATE)
        self.assertEqual(facts["gate_origin"], ".wave.json", "facts names where the gate came from")

    def test_doctor_flags_a_registry_gate_that_differs_and_names_the_fix(self):
        register(gate=STALE)
        p = run_wave("doctor", cwd=OG)
        self.assertNotEqual(p.returncode, 0, p.stdout + p.stderr + " — a differing registry gate is a hard ✗")
        self.assertIn("✗", p.stdout)
        self.assertIn(STALE[0], p.stdout, "the flag names the registry gate")
        self.assertIn(REPO_GATE[0], p.stdout, "and the repo's own gate")
        self.assertIn("repos add", p.stdout, "the flag names the fix command")

    def test_an_explicit_registry_gate_overrides_and_facts_says_so(self):
        register(gate=STALE, gate_explicit=True)  # the marker `repos add --gate` writes
        wave.Repo._cache.pop("o/origin-gate", None)
        repo = wave.Repo.get("o/origin-gate")
        self.assertEqual(repo.gate(), STALE, "an explicit `repos add --gate` is a conscious override")
        p = run_wave("facts", cwd=OG)
        self.assertEqual(p.returncode, 0, p.stderr)
        facts = json.loads(p.stdout)
        self.assertEqual(facts["gate"], STALE)
        self.assertEqual(facts["gate_origin"], "registry")
        p = run_wave("doctor", cwd=OG)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr + " — a marked override is not flagged")

    def test_repos_add_gate_records_the_explicit_choice(self):
        p = run_wave("repos", "add", str(OG), "--gate", STALE[0])
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        entry = json.loads(REG.read_text())["repos"]["o/origin-gate"]
        self.assertEqual(entry["gate"], [STALE[0]])
        self.assertTrue(entry["gate_explicit"], "the entry records that a human chose this gate")

    def test_repos_add_without_a_gate_keeps_the_entry_alone(self):
        register(gate=STALE, gate_explicit=True)
        p = run_wave("repos", "add", str(OG))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        entry = json.loads(REG.read_text())["repos"]["o/origin-gate"]
        self.assertEqual(entry["gate"], STALE, "a re-add drops nothing")
        self.assertTrue(entry["gate_explicit"])

    def test_dispatch_names_the_gate_s_origin_in_its_header(self):
        register()  # no registry gate: the repo's own declaration is used
        p = run_wave("dispatch", "2", "--dry-run", "--no-prepare", cwd=OG)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"gate: {' && '.join(REPO_GATE)} (from .wave.json)", p.stdout)
        register(gate=STALE, gate_explicit=True)
        p = run_wave("dispatch", "2", "--dry-run", "--no-prepare", cwd=OG)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"gate: {' && '.join(STALE)} (from registry)", p.stdout)

    def test_the_gate_guarantee_is_declared_and_pinned(self):
        row = wave.GUARANTEES[-1]
        self.assertIn(".wave.json", row[0], "the promise names the repo's own declaration")
        self.assertIn("repos add", row[0], "and the one explicit override")
        self.assertTrue(row[3], "pinned by a test (this file)")


if __name__ == "__main__":
    unittest.main()
