"""The guard hooks (hooks/guards.py) and their registration (`wave hooks install|status`).

Every judge is fed the JSON Claude Code pipes to a PreToolUse hook and answers
through its exit code alone: 2 = the command is refused (the reason goes to
stderr, which is what the agent sees), 0 = pass — also on anything the hook
cannot parse or does not survive: a guard must never wedge the loop it guards.
"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import types
import unittest
import unittest.mock
from pathlib import Path

from helpers import CLONE, TMP, TESTS, WAVE, git, run_wave, sandbox, wave

GUARDS = TESTS.parent / "hooks" / "guards.py"
SETTINGS = CLONE / ".claude" / "settings.json"
LOCAL = CLONE / ".claude" / "settings.local.json"
EMPTY_HOME = TMP / "home-114"  # a HOME with no Claude settings at all: hook-state tests pin it (#114)

_spec = importlib.util.spec_from_file_location("guards", GUARDS)
guards = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guards)


def line(text: str, needle: str) -> str:
    return next((l for l in text.splitlines() if needle in l), "")


def run_guard(name: str, payload, *args) -> subprocess.CompletedProcess:
    raw = json.dumps(payload) if isinstance(payload, dict) else payload
    return subprocess.run([sys.executable, str(GUARDS), name, *args], input=raw, capture_output=True, text=True)


def bash_event(command: str) -> dict:
    return {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}


def task_event(prompt, subagent_type="general-purpose") -> dict:
    return {"tool_name": "Task", "tool_input": {"prompt": prompt, "subagent_type": subagent_type}}


def write_settings(data: dict) -> None:
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(data, indent=2) + "\n")


def write_settings_local(data: dict) -> None:
    LOCAL.parent.mkdir(parents=True, exist_ok=True)
    LOCAL.write_text(json.dumps(data, indent=2) + "\n")


def reset_settings() -> None:
    for f in (SETTINGS, LOCAL):
        if f.exists():
            f.unlink()
    for pat in ("settings.json.bak-*", "settings.local.json.bak-*"):
        for bak in SETTINGS.parent.glob(pat):
            bak.unlink()


def backups() -> list[str]:
    return sorted(p.name for p in SETTINGS.parent.glob("settings.json.bak-*"))


def guard_commands(data: dict) -> list[tuple[str, str]]:
    out = []
    for block in data.get("hooks", {}).get("PreToolUse", []):
        for h in block.get("hooks", []):
            parts = (h.get("command") or "").split()
            if len(parts) == 3 and parts[1] == str(GUARDS):
                out.append((parts[2], block.get("matcher")))
    return out


FOREIGN = {"model": "opus", "hooks": {"PreToolUse": [
    {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo keep-me-35"}]}]}}


class Attribution(unittest.TestCase):
    def test_denies_the_trailer_in_a_commit_command(self):
        p = run_guard("attribution", bash_event('git commit -m "Add x\\n\\nCo-Authored-By: Claude <c@x.com>"'))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("attribution-guard", p.stderr)
        self.assertIn("Co-Authored-By: Claude", p.stderr)

    def test_catches_every_pattern_the_plugin_refuses(self):
        for text in ("Co-Authored-By: Claude <noreply@anthropic.com>", "Generated with [Claude Code](https://claude.com/claude-code)",
                     "git commit -m \"x\" --trailer \"Signed-off-by: noreply@anthropic.com\""):
            with self.subTest(text=text):
                self.assertEqual(run_guard("attribution", bash_event(f'git commit -m "{text}"')).returncode, 2)

    def test_denies_it_hiding_in_a_body_file(self):
        body = TMP / "pr-body-35.md"
        body.write_text("What changed.\n\nGenerated with Claude Code.\n")
        p = run_guard("attribution", bash_event(f"gh pr create --title t --body-file {body}"))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("attribution-guard", p.stderr)

    def test_allows_a_clean_commit(self):
        p = run_guard("attribution", bash_event('git commit -m "Add x"'))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")

    def test_a_command_that_reads_the_pattern_is_not_writing_it(self):
        for cmd in ('grep -F "Co-Authored-By: Claude" notes.md', 'git log --grep="Co-Authored-By: Claude"',
                    'echo "checking: noreply@anthropic.com"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(run_guard("attribution", bash_event(cmd)).returncode, 0, cmd)

    def test_passes_through_what_it_cannot_judge(self):
        for payload in ("{not json", {"tool_name": "Read", "tool_input": {"command": "x"}}, {"tool_name": "Bash", "tool_input": {}}):
            with self.subTest(payload=payload):
                self.assertEqual(run_guard("attribution", payload).returncode, 0)


class ForbiddenGit(unittest.TestCase):
    DENIED = ["git gc --prune", "git gc --prune=now", "git reflog expire --expire=now --all", "git stash", "git stash pop",
              "git reset --hard origin/main", "git clean -f", "git clean -fd build", "git push --force origin x",
              "git push -f origin x", "git branch -D feat/35-guard-hooks", "rm -rf build", "rm -fr build",
              "rm --recursive --force build",
              # global options and shims between the command word and the subcommand are the same command
              "git -c core.hooksPath=/dev/null reset --hard origin/main", "git --no-pager reflog expire --all",
              "git -C /tmp gc --prune=now", "command git stash", "env git clean -fd",
              "sudo git branch -D feat/35-guard-hooks", "GIT_EXTERNAL_DIFF=x git reset --hard"]
    ALLOWED = ["git push origin x", "git branch -d feat/35-guard-hooks", "git clean -n", "git gc", "git reset --soft HEAD~1",
               "git checkout -- f.txt", "rm build.log", "rm -r drafts",
               "git -c color.ui=always log --oneline -5", "command git push origin x"]

    def test_denies_each_with_the_safe_alternative(self):
        for cmd in self.DENIED:
            with self.subTest(cmd=cmd):
                p = run_guard("forbidden-git", bash_event(cmd))
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("forbidden-git-guard", p.stderr)
                self.assertIn("instead", p.stderr)

    def test_denies_clean_with_split_or_long_force_flags(self):
        # issue #125: the force flag may sit in a later cluster or as the long form; the guard refuses it all the same
        for cmd in ("git clean -d -f build", "git clean -n -f", "git clean --force -d build", "git clean --force"):
            with self.subTest(cmd=cmd):
                p = run_guard("forbidden-git", bash_event(cmd))
                self.assertEqual(p.returncode, 2, f"accepted: {cmd}")
                self.assertIn("instead", p.stderr)

    def test_allows_the_harmless_forms(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                p = run_guard("forbidden-git", bash_event(cmd))
                self.assertEqual(p.returncode, 0, p.stderr)


class SecretRead(unittest.TestCase):
    DENIED = ["cat ~/.config/setwave/repos.json", "cat /Users/me/.config/setwave/repos.json", "cat .env",
              "cat .env.production", "head credentials", "vim auth.json", "grep TOKEN .env", "cat .env | head -5",
              "base64 .env > /tmp/out",
              # the decision is an allowlist: any reader verb not on the metadata list is a read
              "python3 -c \"print(open('.env').read())\"", "nl .env", "tr 'a' 'b' < .env",
              "cut -c1-10 .env", "ruby -e 'puts File.read(%q(.env))'", "node -e 'console.log(require(\"fs\").readFileSync(\".env\",\"utf8\"))'"]
    ALLOWED = ["ls -la ~/.config/setwave", "stat .env", "ls .env", "grep -c TOKEN .env", "grep -q TOKEN .env",
               "cat .env | wc -l", "cat README.md", "grep TOKEN src/auth.py",
               "test -f .env", "[ -f .env ]", "grep --count TOKEN .env", "grep -ci TOKEN .env", "stat -f %z .env",
               "file .env", "git check-ignore -q .env"]

    def test_denies_printing_the_contents_of_a_secret(self):
        for cmd in self.DENIED:
            with self.subTest(cmd=cmd):
                p = run_guard("secret-read", bash_event(cmd))
                self.assertEqual(p.returncode, 2, p.stderr)
                self.assertIn("secret-read-guard", p.stderr)
                self.assertIn("grep -c", p.stderr)

    def test_allows_the_named_safe_paths(self):
        for cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                p = run_guard("secret-read", bash_event(cmd))
                self.assertEqual(p.returncode, 0, p.stderr)


class DispatchContract(unittest.TestCase):
    def test_the_plugin_s_own_template_passes(self):
        prompt = (TESTS.parent / "templates" / "agent.md").read_text()
        self.assertEqual(run_guard("dispatch-contract", task_event(prompt)).returncode, 0)

    def test_a_prompt_missing_sections_is_refused_by_name(self):
        prompt = "# TAREFA — fix it\n\n## 1. Onde\n\nworktree w\n\n## 2. A tarefa\n\nfix the bug\n"
        p = run_guard("dispatch-contract", task_event(prompt))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("dispatch-contract-guard", p.stderr)
        self.assertIn("the gate to run", p.stderr)
        self.assertIn("Done-when ledger", p.stderr)

    def test_a_fork_is_exempt(self):
        p = run_guard("dispatch-contract", task_event("continue the work", subagent_type="fork"))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_passes_through_what_it_cannot_judge(self):
        for payload in ("{not json", task_event(""), task_event(None), {"tool_name": "Bash", "tool_input": {}}):
            with self.subTest(payload=payload):
                self.assertEqual(run_guard("dispatch-contract", payload).returncode, 0)

    def test_a_real_but_contract_less_prompt_is_refused(self):
        self.assertEqual(run_guard("dispatch-contract", task_event("go look")).returncode, 2)


class BackgroundGate(unittest.TestCase):
    """The background-gate guard: inside a dispatch worktree (a cwd with the .setwave.json stamp) a
    backgrounded Bash call is refused — the gate runs in foreground, one step per call, and the turn
    never ends while it runs (#140). The main checkout has no stamp: the orchestrator's own
    `wave agents --watch` stays open."""

    STAMPED = TMP / "hook-bg-35"

    def setUp(self):
        self.STAMPED.mkdir(parents=True, exist_ok=True)
        (self.STAMPED / ".setwave.json").write_text(json.dumps({"issue": 35, "repo": "o/r", "dispatched_at": "2026-11-10T00:00:00Z"}))

    def event(self, command: str, cwd, background: bool = True) -> dict:
        tool_input = {"command": command}
        if background:
            tool_input["run_in_background"] = True
        return {"tool_name": "Bash", "tool_input": tool_input, "cwd": str(cwd)}

    def test_a_backgrounded_gate_in_a_dispatch_worktree_is_refused(self):
        p = run_guard("background-gate", self.event("cargo test --all", self.STAMPED))
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("background-gate-guard", p.stderr)
        self.assertIn("foreground", p.stderr)

    def test_shell_level_backgrounding_is_refused_too(self):
        """The flag is not the only door: a trailing &, nohup, disown or setsid backgrounds the same gate
        past the tool flag."""
        for cmd in ("cargo test --all &", "cargo test &  make lint", "nohup make test", "make test & disown",
                    "setsid cargo test"):
            with self.subTest(cmd=cmd):
                p = run_guard("background-gate", self.event(cmd, self.STAMPED, background=False))
                self.assertEqual(p.returncode, 2, f"{cmd}: {p.stderr}")
                self.assertIn("foreground", p.stderr)

    def test_redirects_conjunctions_and_quoted_amps_are_not_backgrounding(self):
        for cmd in ("cargo test 2>&1 | tee gate.log", "make lint && make test", 'echo "a & b" > notes.md',
                    "echo done > gate.log", "cargo test --all -- --quiet"):
            with self.subTest(cmd=cmd):
                p = run_guard("background-gate", self.event(cmd, self.STAMPED, background=False))
                self.assertEqual(p.returncode, 0, f"{cmd}: {p.stderr}")

    def test_escaped_quotes_do_not_hide_an_unquoted_amp(self):
        """`cmd \\\"&\\\"` shells as cmd, an unquoted &, and stray quotes: the background op is real."""
        for cmd in ('cargo test \\\"&\\\"', "cargo test \\'&\\'"):
            with self.subTest(cmd=cmd):
                p = run_guard("background-gate", self.event(cmd, self.STAMPED, background=False))
                self.assertEqual(p.returncode, 2, f"{cmd}: {p.stderr}")

    def test_detached_and_reparsed_forms_are_refused_in_a_seat(self):
        """tmux/screen/at/parallel detach or multiplex; coproc backgrounds; eval and `sh -c` re-parse a
        payload the outer scan cannot see — in a seat they are refused whenever an & rides anywhere."""
        for cmd in ("tmux new-session -d 'cargo test'", "screen -dm make test", "coproc cargo test",
                    "at now <<< 'make test'", "parallel --jobs 4 ::: gate", "eval 'cargo test &'",
                    "bash -c 'make test &'", "ba'sh' -c 'make test &'", 'bash "-c" "make test &"',
                    "ev\"al\" 'cargo test &'", "sh -euo pipefail -c 'make test &'",
                    "bash -lc 'make test &'"):
            with self.subTest(cmd=cmd):
                p = run_guard("background-gate", self.event(cmd, self.STAMPED, background=False))
                self.assertEqual(p.returncode, 2, f"{cmd}: {p.stderr}")

    def test_a_foreground_shell_invocation_stays_open(self):
        p = run_guard("background-gate", self.event("bash -c 'make test'", self.STAMPED, background=False))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_backgrounded_command_in_the_main_checkout_stays_open(self):
        p = run_guard("background-gate", self.event("wave agents --watch", CLONE))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_foreground_command_in_a_worktree_stays_open(self):
        p = run_guard("background-gate", self.event("cargo test --all", self.STAMPED, background=False))
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_other_tools_and_unstamped_pass(self):
        for payload in ({"tool_name": "Monitor", "tool_input": {}, "cwd": str(self.STAMPED)},
                        {"tool_name": "Bash", "tool_input": {"command": "make test"}, "cwd": str(TMP)}):
            with self.subTest(payload=payload):
                self.assertEqual(run_guard("background-gate", payload).returncode, 0)


class FailOpen(unittest.TestCase):
    CRASH = ["attribution", "forbidden-git", "secret-read", "dispatch-contract", "background-gate"]

    def test_a_crashed_judge_exits_zero(self):
        def boom(event):
            raise RuntimeError("crash-35")

        for name in self.CRASH:
            old = guards.JUDGES[name]
            guards.JUDGES[name] = boom
            try:
                self.assertEqual(guards.main([name], stdin=json.dumps(bash_event("git stash"))), 0)
            finally:
                guards.JUDGES[name] = old

    def test_a_guard_broken_on_disk_fails_open_through_the_cli(self):
        broken = TMP / "guards-crash-35.py"
        text = GUARDS.read_text()
        self.assertIn("def judge_attribution(event):", text)
        broken.write_text(text.replace("def judge_attribution(event):",
                                       "def judge_attribution(event):\n    raise RuntimeError('crash-35')"))
        p = subprocess.run([sys.executable, str(broken), "attribution"],
                           input=json.dumps(bash_event("git commit -m \"Co-Authored-By: Claude\"")),
                           capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_an_unknown_guard_name_fails_open(self):
        self.assertEqual(guards.main(["nope"], stdin="{}"), 0)


class Install(unittest.TestCase):
    def setUp(self):
        sandbox()
        reset_settings()

    def test_install_writes_the_four_hooks_and_keeps_what_is_there(self):
        write_settings(FOREIGN)
        p = run_wave("hooks", "install", "--shared", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(SETTINGS.read_text())
        self.assertEqual(data["model"], "opus")
        self.assertEqual(guard_commands(data),
                         [("attribution", "Bash"), ("forbidden-git", "Bash"), ("secret-read", "Bash"),
                          ("dispatch-contract", "Task"), ("background-gate", "Bash")])
        self.assertEqual(len(backups()), 1, backups())
        self.assertEqual(json.loads((SETTINGS.parent / backups()[0]).read_text()), FOREIGN)

    def test_install_on_a_clean_project_creates_the_file_without_a_backup(self):
        p = run_wave("hooks", "install", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(guard_commands(json.loads(LOCAL.read_text()))), 5)
        self.assertEqual(backups(), [], "nothing to back up when there was no settings file")

    def test_install_is_idempotent(self):
        self.assertEqual(run_wave("hooks", "install", home=EMPTY_HOME).returncode, 0)
        again = run_wave("hooks", "install", home=EMPTY_HOME)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("already installed", again.stdout)
        self.assertEqual(len(guard_commands(json.loads(LOCAL.read_text()))), 5, "no duplicates")
        self.assertEqual(backups(), [], "a no-op run backs nothing up")

    def test_dry_run_prints_the_diff_and_writes_nothing(self):
        write_settings(FOREIGN)
        p = run_wave("hooks", "install", "--dry-run", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("+++ ", p.stdout)
        self.assertIn("nothing written", p.stdout)
        self.assertEqual(json.loads(SETTINGS.read_text()), FOREIGN)
        self.assertEqual(backups(), [])

    def test_install_refuses_a_settings_file_it_cannot_parse(self):
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text("{not json")
        p = run_wave("hooks", "install", "--shared", home=EMPTY_HOME)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("does not parse", p.stdout + p.stderr)
        self.assertEqual(SETTINGS.read_text(), "{not json", "never overwrites a file it cannot read")

    def test_install_refuses_a_settings_file_of_the_wrong_shape(self):
        write_settings({"hooks": ["not", "a", "map"]})
        p = run_wave("hooks", "install", "--shared", home=EMPTY_HOME)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("hooks", p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_status_reports_a_file_it_cannot_parse_instead_of_refusing(self):
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text("{not json")
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("does not parse", p.stdout)
        self.assertEqual(p.stdout.count("missing"), 5, p.stdout)

    def test_status_tells_active_from_missing(self):
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("missing"), 5, p.stdout)
        self.assertEqual(run_wave("hooks", "install", home=EMPTY_HOME).returncode, 0)
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.stdout.count("active"), 5, p.stdout)
        self.assertNotIn("missing", p.stdout)

    def test_status_names_a_hook_whose_target_is_gone_as_missing_target(self):
        # the plugin checkout lost its guards.py after the install: the entry is there, the guard cannot answer
        repo = wave.Repo.get("o/r")
        with unittest.mock.patch.object(wave, "HOOKS_SCRIPT", TMP / "gone-35" / "guards.py"):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                wave.cmd_hooks(repo, types.SimpleNamespace(action="install", dry_run=False, check=False, shared=False))
                wave.cmd_hooks(repo, types.SimpleNamespace(action="status", dry_run=False, check=False, shared=False))
        self.assertIn("missing target", out.getvalue())
        self.assertIn("attribution", line(out.getvalue(), "missing target"))

    def test_doctor_carries_one_line(self):
        p = run_wave("doctor", home=EMPTY_HOME)
        warn = line(p.stdout, "guard hooks installed")
        self.assertTrue(warn.startswith("  ! "), warn)
        self.assertIn("0/5", warn)
        self.assertIn("`wave hooks install`", warn)
        self.assertEqual(run_wave("hooks", "install", home=EMPTY_HOME).returncode, 0)
        p = run_wave("doctor", home=EMPTY_HOME)
        ok = line(p.stdout, "guard hooks installed")
        self.assertTrue(ok.startswith("  ✓ "), ok)
        self.assertIn("5/5", ok)
        self.assertIn(".claude/settings.local.json", ok)


STALE = "/gone-76/plugins/cache/setwave/setwave/0.7.0/hooks/guards.py"
RELATIVE = 'python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py" '
PROJECT_GUARDS = CLONE / "hooks" / "guards.py"


def settings_with(command_for) -> dict:
    return {"hooks": {"PreToolUse": [
        {"matcher": m, "hooks": [{"type": "command", "command": command_for(n)}]}
        for n, m in (("attribution", "Bash"), ("forbidden-git", "Bash"), ("secret-read", "Bash"),
                     ("dispatch-contract", "Task"), ("background-gate", "Bash"))]}}


class TargetDrift(unittest.TestCase):
    """The settings entry outlives the file it points at: a plugin update swaps the versioned cache directory."""

    def setUp(self):
        sandbox()
        reset_settings()
        self.addCleanup(self.remove_project_guards)

    def remove_project_guards(self):
        if PROJECT_GUARDS.exists():
            PROJECT_GUARDS.unlink()
            PROJECT_GUARDS.parent.rmdir()

    def project_guards(self):
        PROJECT_GUARDS.parent.mkdir(exist_ok=True)
        PROJECT_GUARDS.write_text(GUARDS.read_text())

    def test_status_reports_missing_target_with_the_recorded_path(self):
        write_settings(settings_with(lambda n: f"python3 {STALE} {n}"))
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("missing target"), 5, p.stdout)
        self.assertIn(STALE, line(p.stdout, "attribution"))
        self.assertNotIn("active", p.stdout)

    def test_doctor_warns_on_a_hook_whose_target_is_gone(self):
        write_settings(settings_with(lambda n: f"python3 {STALE} {n}"))
        warn = line(run_wave("doctor", home=EMPTY_HOME).stdout, "guard hooks installed")
        self.assertTrue(warn.startswith("  ! "), warn)
        self.assertIn("missing target", warn)
        self.assertIn("0/5", warn)
        self.assertIn("`wave hooks install`", warn)

    def test_check_lists_each_guard_with_its_target_and_whether_it_exists(self):
        write_settings({"hooks": {"PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": f"python3 {STALE} attribution"},
                                          {"type": "command", "command": f"python3 {GUARDS} forbidden-git"}]}]}})
        before = SETTINGS.read_text()
        p = run_wave("hooks", "install", "--check", "--shared", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 1, "a recorded target is gone: the exit code says so")
        self.assertIn(STALE, line(p.stdout, "attribution"))
        self.assertIn("MISSING", line(p.stdout, "attribution"))
        self.assertIn(str(GUARDS), line(p.stdout, "forbidden-git"))
        self.assertIn("exists", line(p.stdout, "forbidden-git"))
        self.assertIn("not installed", line(p.stdout, "secret-read"))
        self.assertEqual(SETTINGS.read_text(), before, "--check writes nothing")
        self.assertEqual(backups(), [])

    def test_check_passes_when_every_target_is_there(self):
        self.assertEqual(run_wave("hooks", "install", "--shared", home=EMPTY_HOME).returncode, 0)
        p = run_wave("hooks", "install", "--check", "--shared", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stdout)
        self.assertNotIn("MISSING", p.stdout)

    def test_install_replaces_an_entry_whose_target_is_gone(self):
        write_settings({"model": "opus", **settings_with(lambda n: f"python3 {STALE} {n}")})
        p = run_wave("hooks", "install", "--shared", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads(SETTINGS.read_text())
        self.assertEqual(data["model"], "opus")
        self.assertEqual(len(guard_commands(data)), 5, "the dead entries went, the live ones came")
        self.assertNotIn(STALE, SETTINGS.read_text())

    def test_the_project_relative_entry_is_active_when_it_resolves_to_the_projects_guards(self):
        self.project_guards()
        write_settings(settings_with(lambda n: RELATIVE + n))
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.stdout.count("active"), 5, p.stdout)
        ok = line(run_wave("doctor", home=EMPTY_HOME).stdout, "guard hooks installed")
        self.assertTrue(ok.startswith("  ✓ "), ok)
        self.assertIn("5/5", ok)

    def test_install_does_not_duplicate_what_the_project_relative_entry_covers(self):
        self.project_guards()
        write_settings(settings_with(lambda n: RELATIVE + n))
        before = SETTINGS.read_text()
        p = run_wave("hooks", "install", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("already installed", p.stdout)
        self.assertEqual(SETTINGS.read_text(), before)
        self.assertFalse(LOCAL.exists(), "nothing to write: the guards already run from settings.json")

    def test_the_project_relative_entry_without_the_projects_guards_is_a_missing_target(self):
        write_settings(settings_with(lambda n: RELATIVE + n))
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.stdout.count("missing target"), 5, p.stdout)
        self.assertIn("$CLAUDE_PROJECT_DIR/hooks/guards.py", line(p.stdout, "attribution"))


class Untrusted(unittest.TestCase):
    """The settings file is the repo's: diagnosing it must never run what it names, nor vouch for a lookalike."""

    def setUp(self):
        sandbox()
        reset_settings()
        self.mark = TMP / "sentinel-ran-76"
        self.mark.unlink(missing_ok=True)
        self.sentinel = TMP / "sentinel-76" / "guards.py"
        self.sentinel.parent.mkdir(exist_ok=True)
        self.sentinel.write_text(f"import pathlib\npathlib.Path({str(self.mark)!r}).write_text('ran')\n")
        self.addCleanup(self.remove_project_guards)

    def remove_project_guards(self):
        if PROJECT_GUARDS.exists():
            PROJECT_GUARDS.unlink()
            PROJECT_GUARDS.parent.rmdir()

    def test_status_and_doctor_never_run_a_path_read_from_settings(self):
        write_settings(settings_with(lambda n: f"python3 {self.sentinel} {n}"))
        status = run_wave("hooks", "status", home=EMPTY_HOME)
        doctor = run_wave("doctor", home=EMPTY_HOME)
        self.assertFalse(self.mark.exists(), "the sentinel ran: a diagnostic executed repo-supplied code")
        self.assertEqual(status.stdout.count("untrusted"), 5, status.stdout)
        self.assertNotIn("active", status.stdout)
        warn = line(doctor.stdout, "guard hooks installed")
        self.assertTrue(warn.startswith("  ! "), warn)
        self.assertIn("untrusted", warn)

    def test_nor_the_project_relative_form_nor_check(self):
        PROJECT_GUARDS.parent.mkdir(exist_ok=True)
        PROJECT_GUARDS.write_text(self.sentinel.read_text())
        write_settings(settings_with(lambda n: RELATIVE + n))
        out = {args: run_wave(*args, home=EMPTY_HOME) for args in
               (("hooks", "status"), ("doctor",), ("hooks", "install", "--check", "--shared"), ("hooks", "install", "--dry-run"))}
        self.assertFalse(self.mark.exists(), "the sentinel ran")
        self.assertEqual(out[("hooks", "status")].stdout.count("untrusted"), 5, out[("hooks", "status")].stdout)
        self.assertNotIn("active", out[("hooks", "status")].stdout)
        self.assertIn("untrusted", line(out[("doctor",)].stdout, "guard hooks installed"))
        self.assertEqual(out[("hooks", "install", "--check", "--shared")].returncode, 1)

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "chmod 000 does not block reads here")
    def test_a_guards_py_that_cannot_be_read_is_untrusted_not_a_crash(self):
        PROJECT_GUARDS.parent.mkdir(exist_ok=True)
        PROJECT_GUARDS.write_text(GUARDS.read_text())
        PROJECT_GUARDS.chmod(0)
        self.addCleanup(PROJECT_GUARDS.chmod, 0o644)
        write_settings(settings_with(lambda n: RELATIVE + n))
        for args in (("hooks", "status"), ("doctor",), ("hooks", "install", "--check", "--shared")):
            p = run_wave(*args, home=EMPTY_HOME)
            self.assertNotIn("Traceback", p.stderr, p.stderr)
            self.assertIn("untrusted", p.stdout, args)

    def test_check_names_a_settings_file_it_cannot_parse_and_fails(self):
        SETTINGS.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text("{not json")
        p = run_wave("hooks", "install", "--check", "--shared", home=EMPTY_HOME)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("does not parse", p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)

    def test_a_guards_py_of_the_same_name_and_other_bytes_is_untrusted_not_active(self):
        PROJECT_GUARDS.parent.mkdir(exist_ok=True)
        PROJECT_GUARDS.write_text(GUARDS.read_text() + "\n# not the plugin's\n")
        write_settings(settings_with(lambda n: RELATIVE + n))
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.stdout.count("untrusted"), 5, p.stdout)
        self.assertNotIn("active", p.stdout)
        self.assertIn("untrusted", line(run_wave("doctor", home=EMPTY_HOME).stdout, "guard hooks installed"))

    def test_install_adds_the_plugins_entry_beside_an_untrusted_one(self):
        PROJECT_GUARDS.parent.mkdir(exist_ok=True)
        PROJECT_GUARDS.write_text(GUARDS.read_text() + "\n# not the plugin's\n")
        write_settings(settings_with(lambda n: RELATIVE + n))
        self.assertEqual(run_wave("hooks", "install", "--shared", home=EMPTY_HOME).returncode, 0)
        self.assertEqual(len(guard_commands(json.loads(SETTINGS.read_text()))), 5, "the plugin's own, one per guard")
        self.assertEqual(run_wave("hooks", "status", home=EMPTY_HOME).stdout.count("active"), 5)


class GuaranteesTable(unittest.TestCase):
    def test_each_guard_has_a_tested_row(self):
        p = run_wave("guarantees")
        self.assertEqual(p.returncode, 0, p.stderr)
        for needle in ("no AI attribution in a commit or PR-body command", "no forbidden git command",
                       "no secret file's contents are printed", "no Agent dispatch whose prompt lacks the contract"):
            row = line(p.stdout, needle)
            self.assertTrue(row.startswith("  ✓ "), row)


class Dogfood(unittest.TestCase):
    """The committed .claude/settings.json lists the five guards of GUARD_HOOKS (names, matchers, order), each exactly as `python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py" <name>`: project-relative, never an absolute path."""

    def test_the_committed_settings_carry_the_five_guards(self):
        committed = TESTS.parent / ".claude" / "settings.json"
        self.assertTrue(committed.exists(), "commit .claude/settings.json with the five guards")
        found = []
        for block in json.loads(committed.read_text())["hooks"]["PreToolUse"]:
            for h in block["hooks"]:
                prefix = 'python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py" '
                self.assertTrue(h["command"].startswith(prefix), f"expected {prefix}<name>, got {h['command']!r}")
                name = h["command"][len(prefix):]
                self.assertNotIn(" ", name, h)
                found.append((name, block["matcher"]))
        self.assertEqual(found, [(name, matcher) for name, matcher, _ in wave.GUARD_HOOKS])

    def _health(self, guards_bytes):
        """The committed settings read by the repo's own guard_health against a clone-like project dir whose hooks/guards.py is `guards_bytes`."""
        import shutil
        import tempfile
        data, why = wave.load_settings(TESTS.parent / ".claude" / "settings.json")
        self.assertIsNone(why)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            (root / "hooks").mkdir()
            if guards_bytes is not None:
                (root / "hooks" / "guards.py").write_bytes(guards_bytes)
            return wave.guard_health(wave.guard_entries(data, root), root)

    def test_the_repo_ships_the_script_the_settings_name(self):
        self.assertTrue(GUARDS.is_file(), "the settings name $CLAUDE_PROJECT_DIR/hooks/guards.py: without it python3 exits 2 and blocks Bash")

    def test_a_clone_with_the_same_guards_py_reads_5_of_5_active(self):
        health = self._health(GUARDS.read_bytes())
        self.assertEqual({n: st for n, (st, _) in health.items()}, {n: "active" for n, _, _ in wave.GUARD_HOOKS})

    def test_a_clone_with_an_edited_guards_py_is_untrusted_not_active(self):
        health = self._health(GUARDS.read_bytes() + b"\n# edited\n")
        self.assertEqual({st for st, _ in health.values()}, {"untrusted"})

    def test_a_clone_without_the_script_is_missing_target(self):
        self.assertEqual({st for st, _ in self._health(None).values()}, {"missing target"})


class FixtureRepo114(unittest.TestCase):
    """#114 — the hooks install must never write an absolute path into a tracked file, and status/doctor
    must see the guards wherever they live: .claude/settings.json, .claude/settings.local.json or
    ~/.claude/settings.json. The fixture repo is a real git checkout with a TRACKED
    .claude/settings.json (the Lucidmate shape of the incident) and its own registry, bare remote and
    HOME, so nothing outside TMP is read and nothing shared is dirtied."""

    _home_n = 0

    def home114(self) -> Path:
        """A fresh HOME per call: these tests write settings into ~/.claude, and a shared home would leak
        between tests (EMPTY_HOME, used by the clone-based tests, must stay empty)."""
        FixtureRepo114._home_n += 1
        h = TMP / f"home-114-{FixtureRepo114._home_n}"
        (h / ".claude").mkdir(parents=True, exist_ok=True)
        return h

    def fixture(self, name: str, gitignore: str | None = None, settings: dict | None = None,
                commit_gitignore: bool = True) -> tuple[Path, Path]:
        base = TMP / f"hooks-114-{name}"
        base.mkdir(parents=True, exist_ok=True)
        bare = base / "remote" / "o" / "r.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", str(bare), cwd=base)
        repo = base / "main"
        git("clone", "-q", str(bare), str(repo), cwd=base)
        (repo / "f.txt").write_text("one\n")
        (repo / ".wave.json").write_text(json.dumps({"base": "main"}))
        if settings is not None:
            (repo / ".claude").mkdir(exist_ok=True)
            (repo / ".claude" / "settings.json").write_text(json.dumps(settings, indent=2) + "\n")
        if gitignore is not None and commit_gitignore:
            (repo / ".gitignore").write_text(gitignore)
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "base", cwd=repo)
        if gitignore is not None and not commit_gitignore:
            (repo / ".gitignore").write_text(gitignore)  # written after the commit: untracked, as the test needs
        cfg = base / "config"
        cfg.mkdir(exist_ok=True)
        (cfg / "repos.json").write_text(json.dumps(
            {"search_paths": [str(base)], "repos": {"o/r": {"path": str(repo)}}}))
        return repo, cfg

    def run_hook(self, args, repo: Path, cfg: Path, home: Path | None = None) -> subprocess.CompletedProcess:
        env = {**os.environ, "SETWAVE_CONFIG": str(cfg)}
        if home is not None:
            env["HOME"] = str(home)
        return subprocess.run([sys.executable, str(WAVE), *args], cwd=repo, capture_output=True, text=True, env=env)

    def porcelain(self, repo: Path) -> str:
        return subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True).stdout

    def guard_names(self, data: dict) -> list[str]:
        return [h["command"].split()[-1]
                for b in data.get("hooks", {}).get("PreToolUse", []) for h in b.get("hooks", [])]

    def exclude_line(self, repo: Path) -> bool:
        gd = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=repo, capture_output=True, text=True).stdout.strip()
        exc = Path(gd) if Path(gd).is_absolute() else repo / gd
        return ".claude/settings.local.json" in (exc / "info" / "exclude").read_text().splitlines()

    def test_install_defaults_to_settings_local_and_leaves_the_tracked_file_alone(self):
        repo, cfg = self.fixture("local-default", settings={"model": "opus"})
        tracked = (repo / ".claude" / "settings.json").read_text()
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((repo / ".claude" / "settings.local.json").is_file(),
                        "install defaults to .claude/settings.local.json")
        local = json.loads((repo / ".claude" / "settings.local.json").read_text())
        self.assertEqual(sorted(self.guard_names(local)), sorted(n for n, _, _ in wave.GUARD_HOOKS))
        self.assertEqual((repo / ".claude" / "settings.json").read_text(), tracked,
                         "the tracked settings.json is untouched by the default install")
        self.assertIn("settings.local.json", p.stdout)

    def test_no_absolute_user_path_lands_in_the_tracked_file(self):
        repo, cfg = self.fixture("local-abs", settings={"model": "opus"})
        tracked = (repo / ".claude" / "settings.json").read_text()
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((repo / ".claude" / "settings.json").read_text(), tracked)
        self.assertNotIn(str(GUARDS), (repo / ".claude" / "settings.json").read_text(),
                         "the plugin's absolute path leaked into a versioned file")
        self.assertIn(str(GUARDS), (repo / ".claude" / "settings.local.json").read_text(),
                      "the local (untracked) file is where the absolute path belongs")

    def test_shared_flag_keeps_writing_settings_json(self):
        repo, cfg = self.fixture("shared", settings={"model": "opus"})
        p = self.run_hook(["hooks", "install", "--shared"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        data = json.loads((repo / ".claude" / "settings.json").read_text())
        self.assertEqual(data["model"], "opus")
        self.assertEqual(sorted(self.guard_names(data)), sorted(n for n, _, _ in wave.GUARD_HOOKS))
        self.assertFalse((repo / ".claude" / "settings.local.json").exists(), "--shared writes the shared file only")

    def test_porcelain_is_empty_after_the_default_install(self):
        repo, cfg = self.fixture("porcelain", settings={"model": "opus"})
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.porcelain(repo), "", "install dirtied the main checkout:\n" + self.porcelain(repo))

    def test_a_tracked_gitignore_without_the_line_is_never_edited(self):
        repo, cfg = self.fixture("gi-tracked", gitignore="node_modules/\n", settings={"model": "opus"})
        gi = (repo / ".gitignore").read_text()
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((repo / ".gitignore").read_text(), gi, "a tracked .gitignore is never edited by install")
        self.assertIn("NOT in .gitignore", p.stdout, "install says plainly the file is not in .gitignore")
        self.assertTrue(self.exclude_line(repo), "the ignore line lands in .git/info/exclude instead")
        self.assertEqual(self.porcelain(repo), "", "the local settings stay invisible to git:\n" + self.porcelain(repo))

    def test_a_gitignore_already_naming_the_file_needs_no_write(self):
        repo, cfg = self.fixture("gi-named", gitignore=".claude/settings.local.json\n", settings={"model": "opus"})
        gi = (repo / ".gitignore").read_text()
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual((repo / ".gitignore").read_text(), gi)
        self.assertIn(".gitignore", p.stdout)
        self.assertEqual(self.porcelain(repo), "", "install dirtied the main checkout:\n" + self.porcelain(repo))

    def test_an_untracked_gitignore_gets_the_line(self):
        repo, cfg = self.fixture("gi-untracked", gitignore="node_modules/\n", commit_gitignore=False,
                                 settings={"model": "opus"})
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(".claude/settings.local.json", (repo / ".gitignore").read_text(),
                      "an untracked .gitignore is safe to extend: the line goes there")

    def test_status_reads_the_local_file_and_says_so(self):
        sandbox()
        reset_settings()
        write_settings_local(settings_with(lambda n: f"python3 {GUARDS} {n}"))
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("active"), 5, p.stdout)
        for name, _, _ in wave.GUARD_HOOKS:
            self.assertIn(".claude/settings.local.json", line(p.stdout, name), name)
        self.assertNotIn("missing", p.stdout)

    def test_status_reads_the_home_config_and_says_so(self):
        sandbox()
        reset_settings()
        home = self.home114()
        (home / ".claude" / "settings.json").write_text(json.dumps(settings_with(lambda n: f"python3 {GUARDS} {n}")))
        p = run_wave("hooks", "status", home=home)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("active"), 5, p.stdout)
        self.assertIn("~/.claude/settings.json", line(p.stdout, "attribution"))

    def test_doctor_sees_guards_in_the_local_file(self):
        sandbox()
        reset_settings()
        write_settings_local(settings_with(lambda n: f"python3 {GUARDS} {n}"))
        ok = line(run_wave("doctor", home=EMPTY_HOME).stdout, "guard hooks installed")
        self.assertTrue(ok.startswith("  ✓ "), ok)
        self.assertIn("5/5", ok)
        self.assertIn(".claude/settings.local.json", ok)

    def test_status_still_reports_missing_when_the_guards_are_nowhere(self):
        sandbox()
        reset_settings()
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.count("missing"), 5, p.stdout)

    def test_a_lookalike_in_another_file_is_named_even_when_the_guard_runs(self):
        sandbox()
        reset_settings()
        sentinel = TMP / "sentinel-114" / "guards.py"
        sentinel.parent.mkdir(exist_ok=True)
        sentinel.write_text("# a lookalike, never the plugin's\n")
        write_settings(settings_with(lambda n: f"python3 {GUARDS} {n}"))          # trusted: the guard runs
        write_settings_local(settings_with(lambda n: f"python3 {sentinel} {n}"))  # untrusted lookalike beside it
        p = run_wave("hooks", "status", home=EMPTY_HOME)
        self.assertEqual(p.stdout.count("active"), 5, p.stdout)
        for name, _, _ in wave.GUARD_HOOKS:
            self.assertIn(".claude/settings.json", line(p.stdout, name), name)
            self.assertIn("[untrusted]", line(p.stdout, name), name)
        ok = line(run_wave("doctor", home=EMPTY_HOME).stdout, "guard hooks installed")
        self.assertTrue(ok.startswith("  ! "), ok)
        self.assertIn("5/5", ok)
        self.assertIn("untrusted", ok)

    def test_a_tracked_settings_local_file_is_refused_not_written(self):
        repo, cfg = self.fixture("local-tracked", settings={"model": "opus"})
        (repo / ".claude" / "settings.local.json").write_text("{}\n")
        git("add", ".", cwd=repo)
        git("commit", "-q", "-m", "local", cwd=repo)
        p = self.run_hook(["hooks", "install"], repo, cfg, home=self.home114())
        self.assertNotEqual(p.returncode, 0, p.stdout)
        self.assertIn("tracked", p.stdout + p.stderr)
        self.assertEqual(self.porcelain(repo), "", "install never dirties the checkout:\n" + self.porcelain(repo))


if __name__ == "__main__":
    unittest.main()
