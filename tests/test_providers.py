"""Multi-provider (#165): presets and custom providers, role -> provider+model, `wave providers`, `wave spawn`,
`wave spawn --judge`, the broader AI-attribution grep, several --transcripts dirs, and the progress file.

No real agent CLI ever runs here: every subprocess test puts fake `claude`/`codex` scripts on a PATH that holds
nothing else but git and python (a shim dir), so a provider installed on the machine running the suite is never
found, and the fakes log their argv, cwd and stdin instead of calling a model.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

from helpers import CLONE, TMP, WAVE, sandbox, wave

REG = TMP / "config" / "repos.json"
HANDOFFS = TMP / "r-handoffs"
SHIM = TMP / "prov-shim"      # git + python3 only
FAKES = TMP / "prov-fakes"    # fake provider CLIs
LOG = TMP / "prov-calls.jsonl"
N = 77                        # an issue no fixture knows: spawn reads only its stamp and prompt
WT = TMP / f"r-{N}"

FAKE = r'''#!{py}
import json, os, re, sys
from pathlib import Path
argv = sys.argv[1:]
stdin = sys.stdin.read() if not sys.stdin.isatty() else ""
with open({log!r}, "a") as f:
    f.write(json.dumps({{"bin": Path(sys.argv[0]).name, "argv": argv, "cwd": os.getcwd(), "stdin": stdin}}) + "\n")
mode = os.environ.get("FAKE_JUDGE")
if mode:
    prompt = stdin or (argv[argv.index("-p") + 1] if "-p" in argv else argv[-1])
    out = re.search(r"Write `([^`]+judge-\d+\.json)`", prompt).group(1)
    sha = re.search(r'"head_sha": "([0-9a-f]{{40}})"', prompt).group(1)
    psha = re.search(r'"patch_sha": "([0-9a-f]{{64}})"', prompt).group(1)
    reality = re.search(r'"reality": "(clean|MAJOR|BLOCKER)"', prompt).group(1)
    if mode != "none":
        findings = [] if mode == "pass" else [{{"file": "g.txt", "line": 1, "severity": "blocking", "note": "fake fault",
                                                "evidence": "verified", "quote": "g"}}]
        verdict = json.dumps({{"verdict": mode, "head_sha": sha, "patch_sha": psha, "reality": reality, "findings": findings}})
        if "--tools" in argv:  # the claude judge has no write tool: its verdict is its stdout, fenced the way models do
            print("```json\n" + verdict + "\n```")
        else:
            Path(out).write_text(verdict)
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
'''


def setUpModule():
    sandbox()
    for d in (SHIM, FAKES):
        d.mkdir(exist_ok=True)
    for tool in ("git", "python3"):
        link = SHIM / tool
        if not link.exists():
            link.symlink_to(shutil.which(tool) if tool == "git" else sys.executable)
    for name in ("claude", "codex"):
        f = FAKES / name
        f.write_text(FAKE.format(py=sys.executable, log=str(LOG)))
        f.chmod(0o755)
    WT.mkdir(exist_ok=True)
    HANDOFFS.mkdir(exist_ok=True)
    (HANDOFFS / f"{N}.md").write_text("# TASK $(touch /tmp/pwned-77) {worktree} `rm -rf /`\n")
    (WT / wave.STAMP).write_text(json.dumps({"issue": N, "repo": "o/r", "prompt": str(HANDOFFS / f"{N}.md")}))


def tearDownModule():
    shutil.rmtree(WT, ignore_errors=True)
    declare(None)


def declare(providers):
    reg = json.loads(REG.read_text())
    entry = reg["repos"]["o/r"]
    if providers is None:
        entry.pop("providers", None)
    else:
        entry["providers"] = providers
    REG.write_text(json.dumps(reg))


def env_with(fakes: bool = True, **extra) -> dict:
    """A PATH with the fake gh, git, python and (optionally) the fake providers — never a real agent CLI."""
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "OPENCODE", "CURSOR_AGENT", "CODEX_THREAD_ID", "CODEX_SANDBOX")}
    env["PATH"] = os.pathsep.join(([str(FAKES)] if fakes else []) + [str(WAVE.parent.parent / "tests" / "bin"), str(SHIM),
                                                                     "/usr/bin", "/bin"])
    env.update(extra)
    return env


def run(*args, fakes=True, **extra):
    LOG.unlink(missing_ok=True)
    return subprocess.run([sys.executable, str(WAVE), *args], cwd=CLONE, capture_output=True, text=True,
                          env=env_with(fakes, **extra))


def calls() -> list[dict]:
    return [json.loads(x) for x in LOG.read_text().splitlines()] if LOG.exists() else []


class Resolve(unittest.TestCase):
    def env(self, **extra):
        return env_with(True, **extra)

    def test_a_role_is_a_name_a_name_and_model_or_an_object(self):
        self.assertEqual(wave.parse_role("codex", "implementer"), ("codex", None))
        self.assertEqual(wave.parse_role("claude:sonnet", "judge"), ("claude", "sonnet"))
        self.assertEqual(wave.parse_role("opencode:anthropic/claude-sonnet-4", "judge"),
                         ("opencode", "anthropic/claude-sonnet-4"))
        self.assertEqual(wave.parse_role({"name": "codex", "model": "gpt-5"}, "judge"), ("codex", "gpt-5"))
        self.assertEqual(wave.parse_role(None, "judge"), ("auto", None))
        for bad in (3, "", {"model": "x"}, ["codex"]):
            with self.subTest(bad=bad), self.assertRaisesRegex(SystemExit, "PROVIDER-INVALID"):
                wave.parse_role(bad, "judge")

    def test_unknown_and_missing_providers_refuse_early_by_name(self):
        with self.assertRaisesRegex(SystemExit, "PROVIDER-UNKNOWN"):
            wave.resolve_role({"providers": {"implementer": "nope"}}, "implementer", env=self.env())
        with self.assertRaisesRegex(SystemExit, "PROVIDER-NOT-FOUND"):
            wave.resolve_role({"providers": {"implementer": "opencode"}}, "implementer", env=self.env())

    def test_auto_takes_the_host_then_the_first_installed(self):
        r = wave.resolve_role({}, "implementer", env=self.env(CODEX_THREAD_ID="t"))
        self.assertEqual((r["name"], r["origin"]), ("codex", "auto (host)"))
        r = wave.resolve_role({}, "implementer", env=self.env())
        self.assertEqual((r["name"], r["origin"]), ("claude", "auto (first installed)"))
        r = wave.resolve_role({}, "judge", env=self.env(OPENCODE="1"))  # a host that is not installed is not the host
        self.assertEqual(r["name"], "claude")
        with self.assertRaisesRegex(SystemExit, "PROVIDER-NONE"):
            wave.resolve_role({}, "judge", env=env_with(False))
        self.assertIsNone(wave.resolve_role({}, "judge", env=env_with(False), strict_auto=False))

    def test_config_and_flag_carry_the_model(self):
        r = wave.resolve_role({"providers": {"judge": "claude:sonnet"}}, "judge", env=self.env())
        self.assertEqual((r["name"], r["model"], r["origin"]), ("claude", "sonnet", "config"))
        r = wave.resolve_role({"providers": {"judge": "claude:sonnet"}}, "judge", env=self.env(), name="codex", model="m")
        self.assertEqual((r["name"], r["model"], r["origin"]), ("codex", "m", "flag"))

    def test_custom_providers_accept_only_the_three_placeholders(self):
        cfg = {"providers": {"mine": {"command": ["claude", "--x", "{prompt}", "--m={model}", "{worktree}"]}, "implementer": "mine:m1"}}
        r = wave.resolve_role(cfg, "implementer", env=self.env())
        argv = wave.build_argv(r, "implementer", {"prompt": "P {model}", "worktree": "/w", "handoffs": "", "gitdir": "", "out": ""})
        self.assertEqual(argv, ["claude", "--x", "P {model}", "--m=m1", "/w"], "one pass: the prompt is never re-scanned")
        for cmd, code in ((["x", "{secret}"], "PROVIDER-PLACEHOLDER"), (["x", "{out}"], "PROVIDER-PLACEHOLDER"),
                          ([], "PROVIDER-INVALID"), ("x {prompt}", "PROVIDER-INVALID"), (["x", ""], "PROVIDER-INVALID")):
            with self.subTest(cmd=cmd), self.assertRaisesRegex(SystemExit, code):
                wave.provider_table({"providers": {"mine": {"command": cmd}}})
        with self.assertRaisesRegex(SystemExit, "PROVIDER-INVALID"):
            wave.provider_table({"providers": {"codex": {"command": ["x"]}}})
        r = wave.resolve_role({"providers": {"mine": {"command": ["claude", "{model}"]}, "judge": "mine"}}, "judge", env=self.env())
        with self.assertRaisesRegex(SystemExit, "PROVIDER-NO-MODEL"):
            wave.build_argv(r, "judge", {"prompt": "", "worktree": "", "handoffs": "", "gitdir": "", "out": ""})
        self.assertTrue(wave.provider_table({"providers": {"pipe": {"command": ["claude"]}}})["pipe"]["stdin"],
                        "no {prompt}: the prompt goes on stdin")

    def test_no_preset_bypasses_and_the_judge_never_gets_the_implementers_approval(self):
        for name, spec in wave.PROVIDERS.items():
            with self.subTest(name=name):
                joined = " ".join(spec["implementer"] + spec["judge"])
                self.assertNotIn("dangerously", joined)
                self.assertNotIn("bypassPermissions", joined)
                for flag in ("--auto", "--force", "workspace-write", "Bash"):
                    self.assertNotIn(flag, " ".join(spec["judge"]), f"{name}: the judge never gets {flag}")
        self.assertIn("Read,Grep,Glob", wave.PROVIDERS["claude"]["judge"])
        self.assertNotIn("Write", " ".join(wave.PROVIDERS["claude"]["judge"]), "the verdict is stdout, no write tool")
        self.assertEqual(wave.PROVIDERS["codex"]["judge"][wave.PROVIDERS["codex"]["judge"].index("-s") + 1], "read-only")


class Attribution(unittest.TestCase):
    POSITIVE = ["Co-Authored-By: Claude <noreply@anthropic.com>", "co-authored-by: Claude Opus 5.5 <x@y>",
                "Co-authored-by: Codex <codex@openai.com>", "Co-authored-by: OpenAI Codex <x@y>",
                "Co-authored-by: Gemini <gemini@google.com>", "Co-authored-by: Copilot <175728472+Copilot@users.noreply.github.com>",
                "Co-authored-by: Cursor Agent <cursoragent@cursor.com>", "Co-authored-by: opencode <noreply@opencode.ai>",
                "Co-authored-by: aider (gpt-4o) <noreply@aider.chat>", "Co-authored-by: Amp <amp@ampcode.com>",
                "Co-authored-by: Crush <crush@charm.land>", "Co-authored-by: Goose <goose@block.xyz>",
                "Co-authored-by: Continue <x@continue.dev>", "Co-authored-by: devin-ai-integration[bot] <x@y>",
                "🤖 Generated with [Claude Code](https://claude.com/claude-code)", "Generated with Codex",
                "Generated by Gemini CLI", "Generated with [opencode](https://opencode.ai)", "noreply@openai.com"]
    NEGATIVE = ["written with care", "Co-authored-by: Jane Doe <jane@example.com>", "continue with the plan",
                "Generated with make", "the amplifier and the goose feathers", "Co-authored-by: Ana <ana@cursor.io>",
                "Co-authored-by: OpenBot <335604065+openbotgit[bot]@users.noreply.github.com>", "generated with care"]

    def test_every_provider_is_caught(self):
        for line in self.POSITIVE:
            with self.subTest(line=line):
                self.assertTrue(wave.ATTRIBUTION.search(line), line)

    def test_prose_and_human_co_authors_are_not(self):
        for line in self.NEGATIVE:
            with self.subTest(line=line):
                self.assertIsNone(wave.ATTRIBUTION.search(line), line)


class SmallContracts(unittest.TestCase):
    def test_transcripts_take_several_dirs(self):
        self.assertEqual(wave.transcript_dirs(None), [])
        self.assertEqual(wave.transcript_dirs("/a,/b"), [Path("/a"), Path("/b")])
        self.assertEqual(wave.transcript_dirs(["/a", "/b,/c"]), [Path("/a"), Path("/b"), Path("/c")])
        self.assertEqual(wave.transcript_dirs(Path("/a")), [Path("/a")])

    def test_gemini_md_and_cursor_rules_are_rule_files(self):
        d = TMP / "prov-profile"
        (d / ".cursor" / "rules").mkdir(parents=True, exist_ok=True)
        (d / "GEMINI.md").write_text("rules\n")
        rules = wave.detect_profile(d, {})["phases"]["rules"]["provider"]
        self.assertEqual(rules, ["GEMINI.md", ".cursor/rules"])

    def test_the_progress_file_lives_outside_the_worktree_and_the_prompt_names_it(self):
        repo = wave.Repo.get("o/r")
        f = wave.progress_file(repo, 2)
        self.assertNotIn(str(repo.worktree(2)), str(f.parent))
        self.assertEqual(f.parent, repo.handoffs)
        iss = {"number": 2, "title": "t", "html_url": "https://github.com/o/r/issues/2", "body": ""}
        out = wave.render_prompt(repo, iss, "feat/2-t", "0" * 40, 2)
        self.assertIn(str(f), out)
        self.assertNotIn("{{", out, "every placeholder of agent.md is filled")
        tpl = (WAVE.parent.parent / "templates" / "agent.md").read_text()
        self.assertIn("When your host lets you message the orchestrator", tpl, "SendMessage is the optional channel")
        self.assertIn("**Always** append it", tpl, "the file is the contract on every host")

    def test_agents_shows_the_last_milestone(self):
        repo = wave.Repo.get("o/r")
        HANDOFFS.mkdir(exist_ok=True)
        wave.progress_file(repo, 9).write_text("2026-12-15T00:00:00Z recon: read x\n2026-12-15T00:05:00Z red: 2 tests\n\n")
        try:
            self.assertEqual(wave.last_milestone(repo, 9), "2026-12-15T00:05:00Z red: 2 tests")
            self.assertIsNone(wave.last_milestone(repo, 12345))
        finally:
            wave.progress_file(repo, 9).unlink()

    def test_the_whole_judge_prompt_fills_every_placeholder(self):
        repo = wave.Repo.get("o/r")
        HANDOFFS.mkdir(exist_ok=True)
        patch = HANDOFFS / "judge-99.patch"
        patch.write_text("diff --git a/x b/x\n+y\n")
        try:
            text = wave.render_judge_prompt(repo, 99, 4, "a" * 40, patch, wave.judge_reality(patch.read_text()),
                                            HANDOFFS / "judge-99.issue.md")
        finally:
            patch.unlink()
        self.assertNotIn("{{", text)
        for part in (str(patch), "a" * 40, str(HANDOFFS / "judge-99.json"), "judge-99.issue.md", '"reality": "clean"'):
            self.assertIn(part, text)
        self.assertRegex(text, r'"patch_sha": "[0-9a-f]{64}"')


class ProvidersCmd(unittest.TestCase):
    def tearDown(self):
        declare(None)

    def test_the_table_and_the_json(self):
        p = run("providers", "--json")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        data = json.loads(p.stdout)
        rows = {r["name"]: r for r in data["providers"]}
        self.assertEqual(set(rows), set(wave.PROVIDERS))
        self.assertTrue(rows["claude"]["installed"])
        self.assertFalse(rows["opencode"]["installed"])
        self.assertEqual(data["roles"]["implementer"]["provider"], "claude")
        self.assertEqual(data["roles"]["implementer"]["origin"], "auto (first installed)")
        declare({"judge": "codex:gpt-5"})
        p = run("providers")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("judge: codex (model gpt-5; origin config)", p.stdout)
        self.assertIn("read-only barrier: read-only OS sandbox", p.stdout)

    def test_a_broken_config_shows_its_code_per_role(self):
        declare({"implementer": "nope"})
        p = run("providers")
        self.assertIn("implementer: PROVIDER-UNKNOWN", p.stdout)


class Spawn(unittest.TestCase):
    def setUp(self):  # a run stamps the provider it used: every test starts from the dispatch's own stamp
        (WT / wave.STAMP).write_text(json.dumps({"issue": N, "repo": "o/r", "prompt": str(HANDOFFS / f"{N}.md")}))

    def tearDown(self):
        declare(None)

    def test_dry_run_prints_the_argv_and_runs_nothing(self):
        p = run("spawn", str(N), "--dry-run")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn(f"claude -p '<contents of {HANDOFFS / f'{N}.md'}>'", p.stdout)
        self.assertIn(f"cwd {WT}", p.stdout)
        self.assertEqual(calls(), [], "a dry run runs nothing")

    def test_json_is_the_manifest(self):
        p = run("spawn", str(N), "--json", "--provider", "codex", "--model", "gpt-5")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        m = json.loads(p.stdout)
        self.assertEqual((m["provider"], m["model"], m["cwd"], m["prompt"], m["stdin"]),
                         ("codex", "gpt-5", str(WT), str(HANDOFFS / f"{N}.md"), True))
        self.assertEqual(m["argv"][:4], ["codex", "exec", "-m", "gpt-5"])
        self.assertEqual(m["argv"][-1], "-")
        self.assertEqual(calls(), [])

    def test_the_cli_runs_in_the_worktree_and_its_exit_code_is_ours(self):
        p = run("spawn", str(N), FAKE_EXIT="7")
        self.assertNotEqual(p.returncode, 7)
        self.assertIn("PROVIDER-IMPLEMENTER-UNSAFE", p.stdout + p.stderr, "no OS sandbox, no explicit opt-in: refused")
        self.assertEqual(calls(), [], "refused before anything ran")
        p = run("spawn", str(N), "--unsafe-implementer", FAKE_EXIT="7")
        self.assertEqual(p.returncode, 7, p.stdout + p.stderr)
        (c,) = calls()
        prompt = (HANDOFFS / f"{N}.md").read_text()
        self.assertEqual(c["argv"][:2], ["-p", prompt], "the prompt is one argv item, verbatim: no shell, no tokens")
        self.assertEqual(Path(c["cwd"]).resolve(), WT.resolve())
        self.assertFalse(Path("/tmp/pwned-77").exists(), "the prompt's $(...) never ran")
        self.assertEqual(json.loads((WT / wave.STAMP).read_text())["provider"], "claude")

    def test_codex_reads_the_prompt_on_stdin(self):
        declare({"implementer": "codex"})
        p = run("spawn", str(N))
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        (c,) = calls()
        self.assertEqual(c["stdin"], (HANDOFFS / f"{N}.md").read_text())
        self.assertIn("workspace-write", c["argv"])
        self.assertEqual(c["argv"][-1], "-")

    def test_no_dispatch_no_spawn(self):
        p = run("spawn", "12345", "--dry-run")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("SPAWN-NO-DISPATCH", p.stdout + p.stderr)

    def test_a_named_provider_missing_refuses(self):
        p = run("spawn", str(N), "--dry-run", "--provider", "opencode")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("PROVIDER-NOT-FOUND", p.stdout + p.stderr)


class SpawnJudge(unittest.TestCase):
    VERDICT = HANDOFFS / "judge-20.json"

    def tearDown(self):
        for f in ("judge-20.json", "judge-20.prev.json"):
            (HANDOFFS / f).unlink(missing_ok=True)
        declare(None)

    def test_a_valid_pass_exits_zero_and_the_claude_judge_has_no_write_tool(self):
        p = run("spawn", "--judge", "20", FAKE_JUDGE="pass")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        (c,) = calls()
        self.assertEqual(c["argv"][c["argv"].index("--tools") + 1], "Read,Grep,Glob")
        self.assertNotIn("acceptEdits", c["argv"])
        self.assertEqual(json.loads(self.VERDICT.read_text())["verdict"], "pass", "its stdout, unfenced, is the verdict")
        self.assertEqual(Path(c["cwd"]).resolve(), CLONE.resolve())
        prompt = c["argv"][1]
        self.assertNotIn("{{", prompt)
        self.assertIn("judge-20.issue.md", prompt, "the issue body is on disk for a judge without gh")

    def test_a_blocking_verdict_exits_one(self):
        p = run("spawn", "--judge", "20", FAKE_JUDGE="fail")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-FAIL", p.stdout)

    def test_an_old_verdict_never_stands_in_for_a_run_that_wrote_none(self):
        run("spawn", "--judge", "20", FAKE_JUDGE="pass")
        self.assertTrue(self.VERDICT.exists())
        p = run("spawn", "--judge", "20", FAKE_JUDGE="none")
        self.assertEqual(p.returncode, 1, p.stdout + p.stderr)
        self.assertIn("JUDGE-MISSING", p.stdout)
        self.assertTrue((HANDOFFS / "judge-20.prev.json").exists(), "moved aside, never deleted")

    def test_a_judge_held_by_the_prompt_alone_needs_the_owners_explicit_flag(self):
        declare({"mine": {"command": ["codex", "{prompt}"]}, "judge": "mine"})
        p = run("spawn", "--judge", "20", FAKE_JUDGE="pass")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("PROVIDER-JUDGE-UNSAFE", p.stdout + p.stderr)
        self.assertEqual(calls(), [], "refused before anything ran")
        p = run("spawn", "--judge", "20", "--unsafe-judge", FAKE_JUDGE="pass")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_auto_never_picks_a_prompt_only_judge(self):
        only = TMP / "prov-only-opencode"
        only.mkdir(exist_ok=True)
        (only / "opencode").write_text("#!/bin/sh\n")
        (only / "opencode").chmod(0o755)
        env = {"PATH": str(only), "OPENCODE": "1"}
        self.assertEqual(wave.resolve_role({}, "implementer", env=env)["name"], "opencode")
        with self.assertRaisesRegex(SystemExit, "PROVIDER-NONE"):
            wave.resolve_role({}, "judge", env=env)

    def test_dry_run_writes_the_prompt_and_runs_nothing(self):
        p = run("spawn", "--judge", "20", "--dry-run", "--provider", "codex")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(calls(), [])
        self.assertIn("read-only", p.stdout)
        text = (HANDOFFS / "judge-20.prompt.md").read_text()
        self.assertIn("Your final message IS the verdict", text, "codex returns the verdict as its last message")


class DispatchAndDoctor(unittest.TestCase):
    def tearDown(self):  # the state every other dispatch test starts from: no #2 worktree, branch or prompt
        declare(None)
        wt = TMP / "r-2"
        if wt.exists():
            head = subprocess.run(["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(CLONE), "worktree", "remove", "--force", str(wt)], capture_output=True)
            if head and head != "HEAD":
                subprocess.run(["git", "-C", str(CLONE), "branch", "-D", head], capture_output=True)
        shutil.rmtree(wt, ignore_errors=True)
        (HANDOFFS / "2.md").unlink(missing_ok=True)

    def test_dispatch_stamps_the_provider_and_model(self):
        declare({"implementer": "claude:sonnet"})
        p = run("dispatch", "2", "--force", "--no-prepare")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        stamp = json.loads((TMP / "r-2" / wave.STAMP).read_text())
        self.assertEqual((stamp["provider"], stamp["model"]), ("claude", "sonnet"))
        self.assertIn("Provider: `claude`, model `sonnet` (config)", (HANDOFFS / "2.md").read_text())

    def test_dispatch_refuses_an_unknown_provider_before_any_worktree(self):
        declare({"implementer": "nope"})
        p = run("dispatch", "2", "--force", "--no-prepare")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("PROVIDER-UNKNOWN", p.stdout + p.stderr)

    def test_doctor_names_a_configured_provider_that_is_not_installed(self):
        declare({"judge": "opencode"})
        p = run("doctor")
        self.assertRegex(p.stdout, r"✗ provider for `judge` is installed: PROVIDER-NOT-FOUND")


class Docs(unittest.TestCase):
    REPO = WAVE.parent.parent

    def test_the_readme_matrix_is_honest(self):
        text = (self.REPO / "README.md").read_text()
        self.assertIn("## Any provider", text)
        for part in ("verified locally", "**custom**", "the prompt is the only barrier", "`wave providers",
                     "`wave spawn <issue>`", "`wave spawn --judge <PR>", "native install", "no row was run end-to-end"):
            self.assertIn(part, text, part)
        for name in wave.PROVIDERS:
            self.assertIn(f"| `{name}` |", text, f"the matrix has a row for {name}")

    def test_the_skill_keeps_the_native_path_and_adds_the_neutral_one(self):
        text = (self.REPO / "skills" / "wave" / "SKILL.md").read_text()
        self.assertIn("## Hosts and providers", text)
        for part in ("wave spawn <N>", "wave spawn --judge <PR>", "spawn **the plugin's `judge` agent per PR**",
                     "one `Agent` (general-purpose) per prompt file", ".progress.log"):
            self.assertIn(part, text, part)


class Pinned(unittest.TestCase):
    def test_the_new_contracts_are_guarantee_rows_pinned_by_a_test(self):
        for needle in ("PROVIDER-UNKNOWN", "wave spawn <issue>", "wave spawn --judge", "AI attribution of any provider"):
            rows = [g for g in wave.GUARANTEES if needle in g[0]]
            with self.subTest(needle=needle):
                self.assertTrue(rows, f"a guarantee row names {needle}")
                self.assertTrue(rows[0][3], "pinned by a test")
                self.assertIn("tests/test_providers.py", rows[0][2])


if __name__ == "__main__":
    unittest.main()
