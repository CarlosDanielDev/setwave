#!/usr/bin/env python3
"""wave — drive an epic of GitHub issues through worktrees, PRs and merges: any repo, any account, any stack.

State lives in GitHub (sub-issues, `blocked_by`, PRs) and in git (worktrees,
branches), never in a chat. This script reads that state and performs the
deterministic steps; judgement (dispatching agents, asking the owner before a
merge) stays with the Claude session running `/wave`.

Multi-repo: an epic's sub-issues and blockers may live in other repositories;
every node carries its own repo. Multi-account: each repo may name the `gh`
account that owns it; calls for that repo run with that account's token
(`gh auth token --user`), the global `gh` state is never switched.

Registry: ~/.config/setwave/repos.json
    {"search_paths": ["~/projects"],
     "repos": {"owner/name": {"path": "/abs/checkout", "account": "ghuser",
                              "base": "main", "gate": [...], "protected": [...], "serial": ["src/store/mod.rs"],
                              "worktree_prefix": "../name-"}}}
A repo not in the registry is found by scanning search_paths for a checkout
whose origin matches, then cached. A `.wave.json` at a repo root supplies the
same per-repo keys (gate, protected, base, worktree_prefix). `wave init` proposes
those keys on a repo's first run and marks the accepted answer `confirmed_at`.

Refs: issues and PRs are `owner/name#N`; a bare `#N`/`N` means the repo of the
current directory. Stdlib only. Needs `gh` (logged in), `git` >= 2.38, optional `codegraph`.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path

HERE = Path(__file__).resolve().parent
TEMPLATES = (HERE.parent / "templates") if (HERE.parent / "templates").exists() else HERE / "templates"
CONFIG_DIR = Path(os.environ.get("SETWAVE_CONFIG", Path.home() / ".config" / "setwave"))
REGISTRY = CONFIG_DIR / "repos.json"

# AI attribution of any agent provider (#165): a Co-authored-by trailer whose NAME (the part before `<`) names an
# AI tool, a "Generated with/by [X]" line naming one, or the vendors' noreply addresses. Names only, never a bare
# word in prose: "written with care" or a human co-author never match (tests/test_providers.py pins both sides).
AI_NAMES = (r"claude|anthropic|codex|openai|chatgpt|gpt|gemini|copilot|cursor|opencode|aider|amp|crush|goose|"
            r"continue|devin")
ATTRIBUTION = re.compile(rf"co-authored-by:[^<\n]*?\b(?:{AI_NAMES})\b|generated (?:with|by) \[?(?:{AI_NAMES})\b"
                         r"|noreply@(?:anthropic|openai)\.com", re.I)
CLOSES = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?::\s*|\s+)(?:([\w.-]+/[\w.-]+))?#(\d+)\b", re.I)
# the version line of the serial manifests: it only moves in a Release PR (#58)
VERSION_LINE = re.compile(r'"version"\s*:')
# textual dependencies `wave adopt` wires as real blocked_by: a verb, then a ref — a bare #N is this repo's
# issue, owner/name#N another repo's. A ref with no verb in front of it is a mention, not a dependency.
DEPENDS = re.compile(r"\b(?:depends on|blocked by|needs|after)\s+((?:[\w.-]+/[\w.-]+)?)#(\d+)", re.I)
BRANCH_IN_BODY = re.compile(r"git worktree add -b\s+(\S+)")
# what a branch token from a body may look like before `branch_for` passes it to `git worktree add -b`:
# letters, digits, `/`, `.`, `_`, `-`, first char alphanumeric, at most 128 chars. A conservative charset,
# not full refname law — git still refuses a bad name (`..`, trailing `.lock`) at `worktree add` itself,
# and the point here is the shell metacharacters a body must never carry into the argv (#146 review).
REFNAME_OK = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9/._-]{0,127}\Z")
CODEGRAPH_IN_BODY = re.compile(r'codegraph explore "([^"]+)"')
REF = re.compile(r"^(?:(?P<slug>[\w.-]+/[\w.-]+))?#?(?P<n>\d+)$")
ORIGIN = re.compile(r"[:/]([^/:]+)/([^/]+?)(?:\.git)?/?$")
# CI steps that are actions: the ones that are gates in practice, and the command each runs. Keys are
# lowercase `owner/repo` without `@ref`. An action in neither table is named by `doctor`, never guessed.
GATE_ACTIONS = {
    "embarkstudios/cargo-deny-action": "cargo deny check",
    "golangci/golangci-lint-action": "golangci-lint run",
    "actions-rs/clippy-check": "cargo clippy --all-targets -- -D warnings",
}
# setup and plumbing, not gates (fnmatch patterns); a repo adds its own with `ignore_actions` in .wave.json
IGNORE_ACTIONS = ["actions/checkout", "actions/setup-*", "actions/cache", "actions/cache/*", "actions/upload-artifact",
                  "actions/download-artifact", "dtolnay/rust-toolchain", "swatinem/rust-cache"]
# agent liveness, inferred from the newest trace its work left in the worktree (an agent that dies stops writing):
# changed less than WORKING_MIN minutes ago = working, up to DEAD_MIN = quiet, more and no PR = likely dead.
# `worktree_state` adds the process probe: quiet with no live process is `stalled` — a signal at WORKING_MIN,
# not DEAD_MIN — and busy is `working` however long the gate runs without touching a tracked file
WORKING_MIN = 10
DEAD_MIN = 30
STAMP = ".setwave.json"  # written by dispatch into each worktree, excluded from git: issue, repo, dispatched_at, prompt, resumes, respawns, resources, addendum, budget
TOKENS = ".setwave-tokens.jsonl"  # the agent's usage lines ({"at", "tokens"} cumulative), excluded from git: what `wave stats` reads as spend vs the budget ceiling
# dispatches over a worktree without a new commit on its branch — a plain resume and a respawn with a new strategy
# count alike: at RETRY_CEILING of them, the agent is agent-exhausted — dispatch refuses a further one and
# `wave sweep --fix` escalates to the owner; nothing is ever closed by itself
RETRY_CEILING = 3
# more parallel agents than this once hit the API rate limit and left a half-extracted crate in the shared cargo cache
MAX_BATCH = 6
# the read commands gather their per-repo / per-PR facts through a thread pool capped here: the work is
# subprocesses (gh, git), so the threads only overlap the waits — output and ordering stay the serial command's (#167)
DATA_WORKERS = 8
REPO_LOCK = threading.RLock()  # guards Repo._cache/_tokens and the lazy fills of the checkout scan (reentrant: Repo.get's constructor reaches _env under it)
# the agent skills a handoff names when the repo declares and detects none (`phases.agent_skills` in .wave.json wins)
# (the plugin ships the `setwave:*` ones; the rest are host-only and the prompt says to use them only if present)
DEFAULT_SKILLS = ["setwave:caveman (ultra)", "setwave:ponytail", "setwave:architecture-designer",
                  "graphify", "team-agent-orchestration", "superpowers:test-driven-development", "poka-yoke"]
# a registry package in Cargo.lock: name, version, then a registry or sparse-index source (git and path packages are not cached there)
LOCK_PACKAGE = re.compile(r'\[\[package\]\]\s*\nname = "([^"]+)"\s*\nversion = "([^"]+)"\s*\nsource = "(?:registry|sparse)\+')
# `order --run-gate` checks each simulated step out into a detached worktree named so; `doctor` reports any it finds
CHAIN_GATE_PREFIX = "setwave-chain-gate-"


# ---------------------------------------------------------------- plumbing

def run(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> tuple[int, str, str]:
    p = subprocess.run(cmd, cwd=cwd, env=env, text=True, capture_output=True)
    return p.returncode, p.stdout, p.stderr


def sh(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> str:
    rc, out, err = run(cmd, cwd, env)
    if rc != 0:
        raise SystemExit(f"$ {' '.join(cmd)}\n{out}{err}")
    return out


def sh_ok(cmd: list[str], cwd: Path | None = None, env: dict | None = None) -> tuple[bool, str]:
    rc, out, err = run(cmd, cwd, env)
    return rc == 0, out + err


def sh_retry(cmd: list[str], env: dict | None = None) -> str:
    """`sh` that retries a transient gh failure — an HTTP 5xx is the server's side, not ours (#164) —
    pausing between tries; 401/403/404/422 and everything else raise on the first try, as before.
    `wave plan` used to die on one 503 in its reference-filling loop, leaving issues with unfilled
    {{key}} bodies and no numbers.json behind."""
    delays = (0.5, 2.0)
    for i in range(len(delays) + 1):
        try:
            return sh(cmd, env=env)
        except SystemExit as e:
            if i == len(delays) or not re.search(r"HTTP 5\d\d", str(e)):
                raise
            time.sleep(delays[i])


def token_of(slug: str, account: str) -> str:
    """The account's token, from `gh auth token` stdout only: gh writes update notices and keyring
    warnings to stderr, and one of those concatenated into GH_TOKEN silently 401s every later gh
    call for the repo (#27). A failing command keeps stderr for its message — never stdout, which
    may hold a token; a stdout that is not exactly one non-empty line is refused, never stored."""
    rc, out, err = run(["gh", "auth", "token", "--user", account])
    if rc != 0:
        raise SystemExit(f"{slug}: account {account} is not logged in to gh (`gh auth login`)\n{err.strip() or '(gh printed nothing to stderr)'}")
    lines = out.splitlines()
    if len(lines) != 1 or not lines[0].strip():
        raise SystemExit(f"{slug}: `gh auth token --user {account}` printed something that is not a token "
                         f"({len(lines)} line(s)) — nothing stored; check the account name and `gh auth status`")
    return lines[0].strip()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def slug_of_url(url: str) -> str | None:
    m = ORIGIN.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def slug_of_api(url: str) -> str:
    return "/".join(url.rstrip("/").split("/")[-2:])


# ---------------------------------------------------------------- registry

def load_registry() -> dict:
    if REGISTRY.exists():
        reg = json.loads(REGISTRY.read_text())
    else:
        reg = {}
    reg.setdefault("search_paths", ["~/projects"])
    reg.setdefault("repos", {})
    return reg


def save_registry(reg: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(json.dumps(reg, indent=2, sort_keys=True) + "\n")


_CHECKOUT_SCANS: dict[str, dict[str, tuple[str, Path]]] = {}  # search path -> {dir name: (slug, resolved path)}, per process


def scan_checkouts(base: str) -> dict[str, tuple[str, Path]]:
    """Every checkout directly under one search path, `{dir name: (its slug, resolved path)}` — scanned once
    per process: `find_checkouts` used to re-run `git remote get-url origin` for every directory on every
    lookup, and the parallel commands reach it many times at once (#167). `clone_repo` drops the cache, so
    a checkout it creates is found like any other."""
    got = _CHECKOUT_SCANS.get(base)
    if got is None:
        with REPO_LOCK:
            got = _CHECKOUT_SCANS.get(base)
            if got is None:
                got = {}
                root = Path(base).expanduser()
                if root.exists():
                    for d in sorted(root.iterdir()):
                        if not (d / ".git").is_dir():
                            continue
                        ok, url = sh_ok(["git", "remote", "get-url", "origin"], cwd=d)
                        slug = slug_of_url(url) if ok else None
                        if slug:
                            got[d.name] = (slug, d.resolve())
                _CHECKOUT_SCANS[base] = got
    return got


def find_checkouts(reg: dict, slug: str) -> list[Path]:
    """Every checkout under the search paths whose origin is slug, sorted: [0] is the one the registry takes."""
    found = []
    for base in reg["search_paths"]:
        for _name, (here, path) in scan_checkouts(base).items():
            if here == slug:
                found.append(path)
    return found


def clone_repo(reg: dict, slug: str) -> Path:
    """The missing checkout goes into the first search path: size-checked first, never shallow.

    `gh repo clone` copies the whole history (no --depth is ever passed: worktrees, `merge-tree` and
    `--merged` read it); above `clone_ask_over_mb` (registry, default 500) the tool stops and hands
    the command back — cloning is safe but not free, and where big things go is the user's call.
    """
    if "/" not in slug:
        raise SystemExit(f"{slug}: not an owner/name slug — refs are owner/name#N")
    if not reg.get("search_paths"):
        raise SystemExit(f"no search paths in {REGISTRY}: set \"search_paths\" there — the first is where a clone goes")
    dest = Path(reg["search_paths"][0]).expanduser() / slug.split("/")[1]
    env = dict(os.environ)
    account = reg["repos"].get(slug, {}).get("account")
    if account:
        env["GH_TOKEN"] = token_of(slug, account)
    ok, out = sh_ok(["gh", "repo", "view", slug, "--json", "diskUsage"], env=env)
    if not ok:
        raise SystemExit(f"{slug}: cannot read its size (`gh repo view {slug} --json diskUsage`)\n{out}")
    mb = json.loads(out).get("diskUsage", 0) / 1024
    print(f"{slug} is {mb:.1f} MB on GitHub", file=sys.stderr)  # progress is never stdout: `--json` consumers parse stdout
    ask_over = reg.get("clone_ask_over_mb", 500)
    if mb > ask_over:
        raise SystemExit(f"{slug} is over the {ask_over} MB this tool clones without asking — cloning is safe but not free, "
                         f"and where big things go is your call:\n  gh repo clone {slug} {dest}\n"
                         f"then `wave.py repos add {dest} --slug {slug}`")
    dest.parent.mkdir(parents=True, exist_ok=True)
    ok, out = sh_ok(["gh", "repo", "clone", slug, str(dest)], env=env)
    if not ok:
        raise SystemExit(f"`gh repo clone {slug} {dest}` failed:\n{out}")
    ok, shallow = sh_ok(["git", "rev-parse", "--is-shallow-repository"], cwd=dest)
    if ok and shallow.strip() == "true":
        raise SystemExit(f"{dest} is a shallow clone: worktrees, `merge-tree` and `--merged` need history — "
                         "remove it and clone again without --depth")
    print(f"cloned {slug} into {dest}", file=sys.stderr)
    _CHECKOUT_SCANS.clear()  # the scan is per process: a checkout this clone created must be found by the next one
    return dest


def not_cloned(reg: dict, slug: str) -> str:
    dest = Path(reg["search_paths"][0]).expanduser() / slug.split("/")[-1] if reg.get("search_paths") else f"<dir>/{slug.split('/')[-1]}"
    return (f"{slug}: not cloned — a command that only reads does not clone it; "
            f"`gh repo clone {slug} {dest}` then `wave.py repos add {dest} --slug {slug}`, or run `next`, `dispatch`, `prepare` or `prompt`")


# ---------------------------------------------------------------- repo

def endpoint_missing(msg: str) -> bool:
    """Whether a gh failure names the route, not the network: GitHub answered 404/422 (`not found` style),
    so the endpoint itself is unsupported — safe to stop asking it for the rest of the process (#167)."""
    return bool(re.search(r"HTTP 404|HTTP 422|not found", msg, re.I))


class Repo:
    _cache: dict[str, "Repo"] = {}
    _tokens: dict[str, str] = {}

    @classmethod
    def get(cls, slug: str, read: bool = False) -> "Repo":
        """The repo for a slug. `read=True` is for commands that only look: a repo with no checkout is
        `not cloned` (an error naming the commands that fix it), and nothing is cloned or registered.
        The parallel commands reach here from several threads at once: the lookup may repeat its work
        on a race, but only one instance per slug ever lands in the cache (#167)."""
        got = cls._cache.get(slug)
        if got is not None:
            return got
        reg = load_registry()
        entry = reg["repos"].get(slug, {})
        if "path" not in entry or not Path(entry["path"]).exists():
            found = find_checkouts(reg, slug)
            if found:
                entry["path"] = str(found[0])
                if len(found) > 1:
                    print(f"{slug}: {len(found)} checkouts — using {found[0]}, also at "
                          f"{', '.join(map(str, found[1:]))}; the registry keeps this one")
            elif read:
                raise SystemExit(not_cloned(reg, slug))
            else:
                entry["path"] = str(clone_repo(reg, slug))
            if not read:
                with REPO_LOCK:  # the parallel commands reach the write mode too: one registry write at a time
                    reg["repos"][slug] = entry
                    save_registry(reg)
        with REPO_LOCK:  # the constructor gh's for the base: once, under the lock, never duplicated
            return cls._cache.setdefault(slug, cls(slug, entry))

    @classmethod
    def from_cwd(cls, path: str | None = None) -> "Repo":
        start = Path(path or os.getcwd()).resolve()
        ok, top = sh_ok(["git", "rev-parse", "--show-toplevel"], cwd=start)
        if not ok:
            raise SystemExit("not inside a git repo; pass --repo <path> or use owner/name#N refs")
        root = Path(top.strip())
        # inside a linked worktree the toplevel is the worktree: the registry names the main checkout, the one
        # the common git dir belongs to, so a command run in a worktree never re-points it (a submodule keeps its toplevel)
        common = (root / sh(["git", "rev-parse", "--git-common-dir"], cwd=root).strip()).resolve()
        root = common.parent if common.name == ".git" else root
        slug = slug_of_url(sh(["git", "remote", "get-url", "origin"], cwd=root))
        if not slug:
            raise SystemExit("cannot parse origin url")
        reg = load_registry()
        entry = reg["repos"].setdefault(slug, {})
        if entry.get("path") != str(root):
            entry["path"] = str(root)
            save_registry(reg)
        cls._cache[slug] = cls(slug, entry)
        return cls._cache[slug]

    def __init__(self, slug: str, entry: dict):
        self.slug = slug
        self.owner, self.name = slug.split("/")
        self.root = Path(entry["path"])
        local = self.root / ".wave.json"
        self.local_cfg: dict | None = json.loads(local.read_text()) if local.exists() else None
        self.entry = {k: v for k, v in entry.items() if k != "path"}
        self.cfg = {**(self.local_cfg or {}), **self.entry}
        self.account = self.cfg.get("account")
        self.env = self._env()
        self.base = self.cfg.get("base") or json.loads(self.gh(["repo", "view", slug, "--json", "defaultBranchRef"]))["defaultBranchRef"]["name"]
        self._load_cfg()
        self.handoffs = self.root.parent / f"{self.root.name}-handoffs"
        self._prs: list[dict] | None = None
        self._pr_states: dict[str, dict] | None | bool = False  # False: not asked yet; None: gh failed
        self._pr_full = False  # the list filled PR_LIST_LIMIT: a branch it does not name is asked for alone
        self._pr_heads: dict[str, dict | None] = {}
        self._no_deps = False  # the blocked_by endpoint answered "not found": unsupported here, asked once per process
        self._no_parent = False  # the parent endpoint: the same, so one unsupported answer is never re-asked per issue

    def _load_cfg(self) -> None:
        """`.wave.json` as origin/<base> has it, the tree every worktree is cut from: the main checkout is
        never worked in, so it falls behind. Its working-tree copy counts only when origin has none; the
        registry fills the keys the repo leaves out — but the gate is the repo's own declaration (#113): a
        registry `gate` only stands when the repo declares none, or when the entry carries the `gate_explicit`
        marker that `repos add --gate` writes (a conscious override, never a stale copy)."""
        ok, text = self.git_ok(["show", f"origin/{self.base}:.wave.json"])
        try:
            self.remote_cfg: dict | None = json.loads(text) if ok else None
        except json.JSONDecodeError as e:
            raise SystemExit(f"{self.slug}: origin/{self.base}:.wave.json is not valid JSON ({e}): fix it on {self.base}")
        self.cfg = {**(self.remote_cfg if ok else self.local_cfg or {}), **self.entry}
        declared = (self.remote_cfg if ok else self.local_cfg or {}).get("gate")
        if self.entry.get("gate") and declared and not self.entry.get("gate_explicit"):
            self.cfg["gate"] = declared  # the repo's declaration wins over a stale registry gate (#113)
        where = [f"origin/{self.base}:.wave.json" if ok else "working tree .wave.json" if self.local_cfg is not None else "",
                 f"registry ({', '.join(sorted(self.entry))})" if self.entry else ""]
        self.cfg_source = " + ".join(w for w in where if w) or "none (defaults)"
        self.protected: list[str] = list(self.cfg.get("protected", []))
        self.resources: dict[str, list[str]] = dict(self.cfg.get("resources") or {})

    def _env(self) -> dict:
        env = dict(os.environ)
        if self.account:
            with REPO_LOCK:
                if self.account not in Repo._tokens:
                    Repo._tokens[self.account] = token_of(self.slug, self.account)
                env["GH_TOKEN"] = Repo._tokens[self.account]
        return env

    # -- gh / git for this repo
    def gh(self, args: list[str]) -> str:
        return sh_retry(["gh"] + args, env=self.env)

    def gh_ok(self, args: list[str]) -> tuple[bool, str]:
        return sh_ok(["gh"] + args, env=self.env)

    def api(self, path: str, method: str = "GET", fields: dict | None = None, paginate: bool = False):
        cmd = ["api", "-X", method, path]
        for k, v in (fields or {}).items():
            cmd += ["-F" if isinstance(v, int) else "-f", f"{k}={v}"]
        if paginate:
            ok, out = self.gh_ok(cmd + ["--paginate", "--slurp"])
            if ok:
                pages = json.loads(out) if out.strip() else []
                return [x for page in pages for x in (page if isinstance(page, list) else [page])]
            out = self.gh(cmd + ["--paginate"])
            items = []
            for chunk in re.findall(r"\[.*?\](?=\[|\s*$)", out, re.S):
                items += json.loads(chunk)
            return items
        out = self.gh(cmd)
        return json.loads(out) if out.strip() else None

    def git(self, args: list[str], cwd: Path | None = None) -> str:
        return sh(["git"] + args, cwd=cwd or self.root, env=self.env)

    def git_ok(self, args: list[str], cwd: Path | None = None) -> tuple[bool, str]:
        return sh_ok(["git"] + args, cwd=cwd or self.root, env=self.env)

    # -- facts
    def worktree(self, n: int) -> Path:
        prefix = self.cfg.get("worktree_prefix")
        if prefix:
            p = Path(prefix).expanduser()
            p = p if p.is_absolute() else (self.root / p)
            return p.parent.resolve() / f"{p.name}{n}"
        return self.root.parent / f"{self.root.name}-{n}"

    def ci_gate(self) -> tuple[list[tuple[str, str]], list[str]]:
        """The gate commands CI runs, each with its source (`run:` or `uses:`), and the `uses:` steps that
        neither GATE_ACTIONS nor the ignore list (IGNORE_ACTIONS + `ignore_actions`) knows: only the owner can say what those run."""
        cmds: list[tuple[str, str]] = []
        unknown: list[str] = []
        own = self.cfg.get("ignore_actions", [])
        ignore = [p.lower() for p in IGNORE_ACTIONS + ([own] if isinstance(own, str) else list(own))]  # a bare string is one pattern, not its letters
        wf_dir = self.root / ".github" / "workflows"
        for wf in sorted(wf_dir.glob("*.y*ml")) if wf_dir.exists() else []:
            for line in wf.read_text().splitlines():
                m = re.match(r"\s*(?:-\s*)?(run|uses):\s*(.+?)\s*$", line)
                if not m:
                    continue
                kind, val = m.groups()
                if kind == "run":
                    if re.match(r"(cargo|npm|pnpm|yarn|bun|pytest|python -m|uv run|go |make|mix|gradle|\./gradlew|swift|xcodebuild|dotnet|flutter|dart)", val) and val not in [c for c, _ in cmds]:
                        cmds.append((val, "run:"))
                    continue
                action = re.sub(r"\s+#.*$", "", val).strip("'\"")
                name = action.split("@")[0].lower()
                if name.startswith("./.github/workflows/"):
                    continue  # a local reusable workflow: its file is in wf_dir and is read on its own
                if name in GATE_ACTIONS:
                    if GATE_ACTIONS[name] not in [c for c, _ in cmds]:
                        cmds.append((GATE_ACTIONS[name], "uses:"))
                elif not any(fnmatch(name, p) or fnmatch(action.lower(), p) for p in ignore) and action not in unknown:
                    unknown.append(action)
        return cmds, unknown

    def gate(self) -> list[str]:
        return [c for c, _ in self.gate_sources()]

    def gate_origin(self) -> str:
        """Where the gate in use was declared: the repo's own `.wave.json`, a registry entry's explicit
        `--gate` override (#113), CI, or the manifest — `facts` and `dispatch`'s header name it."""
        if self.cfg.get("gate"):
            return "registry" if self.entry.get("gate_explicit") and self.entry.get("gate") else ".wave.json"
        src = self.gate_sources()[0][1] if self.gate_sources() else ""
        return "CI" if src in ("run:", "uses:") else "manifest" if src == "manifest" else "none"

    def gate_sources(self) -> list[tuple[str, str]]:
        """(command, source): source is `config` (.wave.json or the registry), `run:` or `uses:` (CI), or `manifest`."""
        if self.cfg.get("gate"):
            return [(c, "config") for c in self.cfg["gate"]]
        cmds = self.ci_gate()[0]
        if cmds:
            return cmds
        return [(c, "manifest" if not c.startswith("<") else "none") for c in self._manifest_gate()]

    def _manifest_gate(self) -> list[str]:
        r = self.root
        if (r / "Cargo.toml").exists():
            return ["cargo fmt --check", "cargo clippy --all-targets -- -D warnings", "cargo test"]
        if (r / "package.json").exists():
            scripts = json.loads((r / "package.json").read_text()).get("scripts", {})
            pm = "pnpm" if (r / "pnpm-lock.yaml").exists() else "yarn" if (r / "yarn.lock").exists() else "bun" if (r / "bun.lockb").exists() else "npm"
            picked = [f"{pm} run {s}" for s in ("lint", "typecheck", "test", "build") if s in scripts]
            return picked or [f"{pm} test"]
        if (r / "pyproject.toml").exists():
            return ["ruff check .", "pytest"]
        if (r / "go.mod").exists():
            return ["go vet ./...", "go test ./..."]
        if (r / "Package.swift").exists():
            return ["swift build", "swift test"]
        make = [f"make {t}" for t in GATE_TARGETS if t in makefile_targets(r)]
        if make:
            return make
        return ["<no gate found: read the repo, decide, and write it to .wave.json>"]

    def gate_proposal(self) -> tuple[list[str] | None, str, str]:
        """The gate candidates in the order init offers them — CI `run:`/`uses:` (#3), then the Makefile's
        test/check/lint/ci targets, then the manifest scripts, and last the commands the rule files' code
        blocks name — with how the winner was read: detected (a file says so) or guessed (convention).
        Detection reads; it never runs a candidate to see whether it works."""
        ci = self.ci_gate()[0]
        if ci:
            return [c for c, _ in ci], "detected", ".github/workflows `run:`/`uses:`"
        mk = [f"make {t}" for t in GATE_TARGETS if t in makefile_targets(self.root)]
        if mk:
            return mk, "detected", "Makefile targets test/check/lint/ci"
        r = self.root
        if (r / "package.json").exists():
            try:
                scripts = json.loads((r / "package.json").read_text()).get("scripts", {})
            except ValueError:
                scripts = {}
            pm = "pnpm" if (r / "pnpm-lock.yaml").exists() else "yarn" if (r / "yarn.lock").exists() else "bun" if (r / "bun.lockb").exists() else "npm"
            picked = [f"{pm} run {s}" for s in ("lint", "typecheck", "test", "build") if s in scripts]
            if picked:
                return picked, "detected", "package.json scripts"
            return [f"{pm} test"], "guessed", "package.json names no scripts: the runner's default test"
        if (r / "Cargo.toml").exists():
            return ["cargo fmt --check", "cargo clippy --all-targets -- -D warnings", "cargo test"], "guessed", "Cargo.toml: the Rust convention, nothing read"
        if (r / "pyproject.toml").exists():
            return ["ruff check .", "pytest"], "guessed", "pyproject.toml: the Python convention, nothing read"
        if (r / "go.mod").exists():
            return ["go vet ./...", "go test ./..."], "guessed", "go.mod: the Go convention, nothing read"
        if (r / "Package.swift").exists():
            return ["swift build", "swift test"], "guessed", "Package.swift: the Swift convention, nothing read"
        docs = [(c, w) for c, w in doc_commands(self.root) if w != "Makefile"]
        if docs:
            return [c for c, _ in docs], "detected", "the code blocks of " + ", ".join(sorted({w for _, w in docs}))
        return None, "guessed", "no gate found anywhere — a gate is never guessed, only named"

    def has_codegraph(self) -> bool:
        return (self.root / ".codegraph").exists()

    def has_ci_workflows(self) -> bool:
        """Any workflow file in origin/<base>'s .github/workflows — the tree the PRs and the merges are cut
        from, not a checkout that may sit on an old branch. When git cannot tell, True: a read failure keeps
        the wait alive, it is never classified NO-CI (#97)."""
        ok, out = self.git_ok(["ls-tree", "-r", "--name-only", f"origin/{self.base}", "--", ".github/workflows/"])
        if not ok:
            return True
        return any(l.strip().endswith((".yml", ".yaml")) for l in out.splitlines())

    def actions_enabled(self) -> bool | None:
        """GitHub's Actions on/off for this repo (the `enabled` of the actions permissions API). None when gh
        cannot read it (no scope, API down): callers keep waiting, never NO-CI on a read failure (#97)."""
        ok, out = self.gh_ok(["api", f"repos/{self.slug}/actions/permissions"])
        if not ok:
            return None
        try:
            return bool(json.loads(out).get("enabled"))
        except ValueError:
            return None

    def ci_expected(self) -> bool:
        """Whether this repo can produce a check at all: Actions is enabled and origin/<base> carries workflow
        files. Actions off is NO-CI even with the files still on disk — the incident behind #97. A read failure
        answers True: the wait survives, a tool failure is never classified NO-CI. Deliberately not cached:
        origin/<base> moves after every merge in the same command, and the workflow state moves with it."""
        if self.actions_enabled() is False:
            return False
        return self.has_ci_workflows()

    def profile(self) -> dict:
        """The repo's own orchestration: detect_profile's phases plus the gate and the worktree location,
        which read the config and CI that only this class sees."""
        p = detect_profile(self.root, self.cfg)
        gate = [(c, s) for c, s in self.gate_sources() if not c.startswith("<")]
        p["phases"]["gate"] = {"provider": [c for c, _ in gate],
                               "source": {"config": "declared"}.get(gate[0][1], "detected") if gate else "default"}
        prefix = self.cfg.get("worktree_prefix")
        p["phases"]["worktree"] = ({"provider": prefix, "source": "declared"} if prefix
                                   else {"provider": "../<repo>-<N>", "source": "default"})
        return p

    def fetch(self) -> None:
        self.git(["fetch", "-q", "--prune", "origin"])
        self._load_cfg()  # origin/<base> may carry a newer .wave.json now

    def origin_sha(self) -> str:
        return self.git(["rev-parse", "--short", f"origin/{self.base}"]).strip()

    # -- github reads
    def issue(self, n: int) -> dict:
        return self.api(f"repos/{self.slug}/issues/{n}")

    def sub_issues(self, n: int) -> list[dict]:
        return self.api(f"repos/{self.slug}/issues/{n}/sub_issues?per_page=100", paginate=True) or []

    def blocked_by(self, n: int) -> list[dict]:
        """The issues blocking `n`, from the paginated endpoint directly: the cheap probe this used to make
        before the real call doubled every read (#167). An endpoint GitHub does not support (404/422, "not
        found" style) is asked once per repo and process, then answers `[]` like the probe did; any other
        gh failure is "absent" too, exactly as before."""
        if self._no_deps:
            return []
        try:
            return self.api(f"repos/{self.slug}/issues/{n}/dependencies/blocked_by?per_page=100", paginate=True) or []
        except SystemExit as e:
            if endpoint_missing(str(e)):
                self._no_deps = True
            return []

    def parent(self, n: int) -> dict | None:
        """The issue's parent (the sub-issue API's read end), or None when it has none — or the server has no
        such endpoint. The unsupported endpoint is asked once per repo and process (#167), like `blocked_by`."""
        if self._no_parent:
            return None
        try:
            return self.api(f"repos/{self.slug}/issues/{n}/parent")
        except SystemExit as e:
            if endpoint_missing(str(e)):
                self._no_parent = True
            return None

    def open_prs(self) -> list[dict]:
        if self._prs is None:
            self._prs = json.loads(self.gh(["pr", "list", "-R", self.slug, "--state", "open", "--limit", "200",
                                            "--json", "number,title,headRefName,baseRefName,body,mergeable,url"]))
        return self._prs

    def merged_prs(self, search: str) -> list[dict]:
        return json.loads(self.gh(["pr", "list", "-R", self.slug, "--state", "merged", "--limit", "100", "--search", search,
                                   "--json", "number,body,headRefName"]))

    def pr_states(self) -> dict[str, dict] | None:
        """head branch -> its newest PR ({number, state, headRefName}), any state, from ONE `gh pr list`; None when gh
        failed (asked once, the failure kept: a state is then `unknown`, never a guess). GitHub is the truth here: a
        squash merge and a remote branch deleted after the merge are both invisible to `git branch --merged`."""
        if self._pr_states is False:
            ok, out = self.gh_ok(["pr", "list", "-R", self.slug, "--state", "all", "--limit", str(PR_LIST_LIMIT),
                                  "--json", "number,state,headRefName"])
            try:
                prs = json.loads(out) if ok else None
            except ValueError:
                prs = None
            self._pr_full = prs is not None and len(prs) >= PR_LIST_LIMIT  # maybe cut short: see pr_of
            self._pr_states = None if prs is None else {}
            for pr in prs or []:
                self._pr_states.setdefault(pr["headRefName"], pr)  # newest first
            note_pr_states(self.slug, self._pr_states)  # the local cache `agents --line` reads, so the line never gh's
        return self._pr_states

    def pr_of(self, branch: str) -> tuple[bool, dict | None]:
        """(known, the newest PR with this head, or None for no PR). Unknown when gh failed. A list that filled the
        limit may be missing the branch's PR, so a branch it does not name is asked for alone (`--head`, cached)."""
        prs = self.pr_states()
        if prs is None:
            return False, None
        if branch in prs or not self._pr_full:
            return True, prs.get(branch)
        if branch not in self._pr_heads:
            ok, out = self.gh_ok(["pr", "list", "-R", self.slug, "--state", "all", "--head", branch,
                                  "--limit", "200", "--json", "number,state,headRefName"])
            try:
                found = json.loads(out) if ok else None
            except ValueError:
                found = None
            self._pr_heads[branch] = None if found is None else (found[0] if found else {})
        got = self._pr_heads[branch]
        return got is not None, got or None

    def refresh_prs(self) -> None:
        """Forget every cached PR answer, so the next read re-asks GitHub: `agents --watch` calls this each
        cycle, so a PR opened mid-watch is seen at the next poll instead of staying invisible while a
        write-once cache answers for it (#115, #140). A read that then fails answers `unknown` for that
        cycle — blind, never a guess."""
        self._prs = None
        self._pr_states = False
        self._pr_full = False
        self._pr_heads = {}

    def pr_checks(self, n: int) -> dict[str, str] | None:
        """name -> bucket: pass | fail | pending | skipping | cancel (gh's own normalisation). None when gh
        cannot read the checks at all: a tool failure is never 'no checks', so no caller classifies it as
        green or NO-CI (#97)."""
        ok, out = self.gh_ok(["pr", "checks", str(n), "-R", self.slug, "--json", "name,bucket"])
        if ok and out.strip():
            return {c["name"]: c["bucket"] for c in json.loads(out)}
        ok, out = self.gh_ok(["pr", "checks", str(n), "-R", self.slug])
        if not ok:
            return None
        res = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                res[parts[0]] = parts[1]
        return res


# ---------------------------------------------------------------- profile

GATE_TARGETS = ("test", "check", "lint", "ci")  # Makefile targets offered as gate candidates, in this order
# GEMINI.md: Gemini CLI's default context file (https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/gemini-md.md);
# .cursor/rules: the rules dir cursor-agent globs (`*/**/.cursor/rules/**/*.mdc`, read off the installed binary)
RULE_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", "CONTRIBUTING.md", ".cursor/rules")
KNOWN_INTERPRETERS = {"python3", "python", "bash", "sh", "zsh", "node", "ruby", "perl"}
SKILLS_OF_A_PHASE = {"define", "kickoff", "issue-handoff"}  # named by their own phase, not by the skills line
# gate-shaped commands, the same family `ci_gate` reads from workflow `run:` lines (plus `ruff`): what the
# docs may promise. Anything else in a CLAUDE.md is prose, not a gate candidate.
DOC_GATE_CMD = re.compile(r"((?:cargo|npm|pnpm|yarn|bun|pytest|python3? -m|uv run|go |make|mix|gradle|\./gradlew|"
                          r"swift|xcodebuild|dotnet|flutter|dart|ruff)\b.*)$")


def makefile_targets(root: Path) -> list[str]:
    """Every runnable target the root Makefile defines (a `name:` line at column 0), in file order."""
    mk = root / "Makefile"
    if not mk.exists():
        return []
    out = []
    for line in mk.read_text(errors="replace").splitlines():
        m = re.match(r"([^\s:=][^:=]*?)\s*:{1,2}(?:\s|$)", line)
        for t in m.group(1).split() if m else []:
            if not t.startswith((".", "%", "$")) and t not in out:
                out.append(t)
    return out


def _stems(d: Path) -> list[str]:
    """Names of the files in d, extension dropped, sorted — the `.claude/commands`, `agents` and
    `issue-templates` convention is one definition per file."""
    return sorted(p.stem for p in d.iterdir() if p.is_file() and not p.name.startswith(".")) if d.is_dir() else []


def _skill_names(root: Path) -> list[str]:
    """Skill names under `.claude/skills/`: a directory is one skill, so is a bare `.md` file."""
    d = root / ".claude" / "skills"
    if not d.is_dir():
        return []
    return sorted(p.name if p.is_dir() else p.stem for p in d.iterdir() if not p.name.startswith("."))


def _src(declared: bool, detected: bool) -> str:
    return " + ".join(label for label, on in (("declared", declared), ("detected", detected)) if on) or "default"


def hook_health(root: Path) -> list[dict]:
    """Every hook the repo declares — files under `.claude/hooks/` and the commands `.claude/settings.json`
    registers — with whether it can run. A hook that is not executable, or whose interpreter is missing,
    fails silently for every agent meant to trip on it. A file a settings command runs through an
    interpreter (`python3 x.py`) needs no executable bit."""
    wired: set[str] = set()
    commands: list[tuple[str, str | None, str | None, str | None]] = []
    data, _ = load_settings(root / ".claude" / "settings.json")
    if isinstance(data, dict):
        for blocks in (data.get("hooks") or {}).values():
            for b in blocks if isinstance(blocks, list) else []:
                if not isinstance(b, dict):
                    continue
                for h in b.get("hooks") or []:
                    cmd = h.get("command") if isinstance(h, dict) else None
                    if cmd is not None and not isinstance(cmd, str):
                        commands.append((str(cmd), None, None, "command is not a string"))
                        continue
                    if not cmd:
                        continue
                    try:
                        toks = shlex.split(cmd)
                    except ValueError as e:
                        commands.append((cmd, None, None, f"cannot parse the command ({e})"))
                        continue
                    interp = Path(toks[0]).name if toks and Path(toks[0]).name in KNOWN_INTERPRETERS else None
                    script = next((t for t in (toks[1:] if interp else toks)
                                   if "/" in t or t.endswith((".py", ".sh", ".js", ".ts"))), None)
                    commands.append((cmd, interp, script, None))
                    if interp and script:
                        p = Path(script)
                        wired.add((p if p.is_absolute() else root / p).resolve().as_posix())
    out = []
    d = root / ".claude" / "hooks"
    if d.is_dir():
        for f in sorted(p for p in d.iterdir() if p.is_file()):
            why = None
            interp = None
            first = f.read_text(errors="replace").splitlines()[:1]
            if first and first[0].startswith("#!"):
                toks = first[0][2:].split()
                tok = toks[1] if toks and toks[0].endswith("env") and len(toks) > 1 else (toks[0] if toks else None)
                interp = Path(tok).name if tok else None
            if f.resolve().as_posix() not in wired and not os.access(f, os.X_OK):
                why = "not executable (chmod +x)"
            elif interp and shutil.which(interp) is None:
                why = f"interpreter `{interp}` is not on PATH"
            out.append({"path": f.relative_to(root).as_posix(), "interpreter": interp, "ok": why is None, "why": why})
    for cmd, interp, script, broken in commands:
        why = broken
        if interp and shutil.which(interp) is None:
            why = f"interpreter `{interp}` is not on PATH"
        elif script:
            sp = Path(script)
            if not sp.is_absolute():
                sp = root / sp
            if not sp.exists():
                why = f"names `{script}`, which does not exist"
        out.append({"path": script or cmd, "command": cmd, "interpreter": interp, "ok": why is None, "why": why})
    return out


def doc_commands(root: Path) -> list[tuple[str, str]]:
    """(command, where): the gate-shaped commands the repo's own docs tell people to run — the Makefile's
    gate targets and the fenced command lines of the rule files. `doctor` warns when the gate does not
    contain one: the docs promise it, the gate never runs it."""
    out = [(f"make {t}", "Makefile") for t in GATE_TARGETS if t in makefile_targets(root)]
    for doc in [f for f in RULE_FILES if (root / f).exists()]:
        fence = False
        try:
            lines = (root / doc).read_text(errors="replace").splitlines()
        except OSError:
            continue  # a rule file that is a directory or unreadable: doctor has enough to say already
        for line in lines:
            if line.strip().startswith("```"):
                fence = not fence
            elif fence:
                m = DOC_GATE_CMD.match(line.strip().lstrip("$ ").strip())
                if m and m.group(1).strip() not in [c for c, _ in out]:
                    out.append((m.group(1).strip(), doc))
    return out


def detect_profile(root: Path, cfg: dict) -> dict:
    """The repo's own orchestration, by name and location, per phase: what `.wave.json` `phases` declares
    is `declared`, a known name on disk is `detected`, what remains is the plugin's `default`. Detection
    reads the checkout's working tree; the gate and the worktree location are added by `Repo.profile`."""
    declared = cfg.get("phases")
    if declared is None:
        declared = {}
    elif not isinstance(declared, dict):
        raise SystemExit(f"{root}/.wave.json: `phases` must be an object with one key per phase "
                         f"(define, handoff, kickoff, sync, rules, agent_skills, review, enforcement), "
                         f"got {type(declared).__name__}")
    for key in ("rules", "agent_skills"):
        if key in declared and not isinstance(declared[key], list):
            raise SystemExit(f"{root}/.wave.json: `phases.{key}` must be a list of names, got {type(declared[key]).__name__}")

    def phase(name: str, detected=None, default=None):
        if declared.get(name):
            return {"provider": declared[name], "source": "declared"}
        if detected:
            return {"provider": detected, "source": "detected"}
        return {"provider": default if default is not None else [], "source": "default"}

    skills = _skill_names(root)
    commands = _stems(root / ".claude" / "commands")
    agents = _stems(root / ".claude" / "agents")
    templates = _stems(root / ".claude" / "issue-templates")
    targets = makefile_targets(root)
    hooks = hook_health(root)
    handoff = next((p for p in (root / ".claude" / "skills" / "issue-handoff" / "SKILL.md",
                                root / ".claude" / "skills" / "issue-handoff.md") if p.exists()), None)
    declared_rules = [r for r in declared.get("rules", []) if isinstance(r, str)] \
        if isinstance(declared.get("rules"), list) else []
    found_rules = [f for f in RULE_FILES if (root / f).exists()]
    declared_skills = [s for s in declared.get("agent_skills", []) if isinstance(s, str)] \
        if isinstance(declared.get("agent_skills"), list) else []
    extra_skills = declared_skills + [s for s in skills if s not in SKILLS_OF_A_PHASE and s not in declared_skills]
    kick = None
    if not declared.get("kickoff"):
        kick = "kickoff" if "kickoff" in skills else next((c for c in commands if c.startswith("start-")), None)
    phases = {
        "define": phase("define",
                        detected="define" if "define" in skills else ("issue-templates" if templates else None),
                        default="templates/issue-contract.md + `wave plan`"),
        "handoff": phase("handoff", detected="issue-handoff" if handoff else None, default="`wave prepare` (#14)"),
        "kickoff": phase("kickoff", detected=kick, default="the agent prompt's step 0"),
        "sync": phase("sync",
                      detected="make sync" if "sync" in targets else ("sync-main" if "sync-main" in commands else None),
                      default="git fetch --prune"),
        "rules": {"provider": declared_rules + [f for f in found_rules if f not in declared_rules],
                  "source": _src(bool(declared_rules), bool(found_rules))},
        "agent_skills": {"provider": extra_skills,
                         "source": _src(bool(declared_skills), bool([s for s in skills if s not in SKILLS_OF_A_PHASE]))},
        "review": phase("review", detected=[a for a in agents if fnmatch(a, "*review*") or fnmatch(a, "*-qa*")] or None,
                        default="poka-yoke re-audit before the PR"),
        "enforcement": phase("enforcement", detected=list(dict.fromkeys(h["path"] for h in hooks)) or None,
                             default="none (the gate is the enforcement)"),
    }
    if handoff and phases["handoff"]["source"] == "detected":
        phases["handoff"]["text"] = handoff.relative_to(root).as_posix()
    return {"phases": phases, "skills": skills, "commands": commands, "agents": agents,
            "hooks": hooks, "issue_templates": templates, "makefile_targets": targets}


def profile_skills(p: dict) -> list[str]:
    """The repo's own skills in the order the profile gives them: what `phases.agent_skills` declares and
    the detection found, plus the kickoff/define/handoff providers when one is detected by name."""
    ph = p["phases"]
    skills = list(ph["agent_skills"]["provider"])
    for name in ("kickoff", "define", "handoff"):
        prov = ph[name]
        if prov["source"] == "detected" and prov["provider"] not in skills:
            skills.append(prov["provider"])
    return skills


def agent_skills(repo: "Repo") -> list[str]:
    """The one list of skills a handoff and the prompt's section 0 both name: the repo's own, else the default stack."""
    return profile_skills(repo.profile()) or DEFAULT_SKILLS


def skill_list(skills: list[str]) -> str:
    """Skills as the Skill tool names them, backticked; a trailing "(level)" stays outside the name."""
    return ", ".join(re.sub(r"^(\S+)( \(.*\))?$", r"`\1`\2", s) for s in skills)


def profile_prompt(p: dict) -> str:
    """The `{{PROFILE}}` block of the agent prompt: what the repo itself provides for each phase of the
    loop, named so the agent expects it — or the plain default stack when nothing is found. Rule files
    are named, never copied (the agent reads them; the prompt stays the same size in every repo)."""
    ph = p["phases"]
    skills = profile_skills(p)
    if not (skills or p["hooks"] or ph["rules"]["provider"] or p["agents"] or p["commands"] or p["issue_templates"]):
        return ("Nenhuma orquestração própria detectada neste repositório (nada em `.claude/`, nenhum "
                "CLAUDE.md/AGENTS.md/GEMINI.md/CONTRIBUTING.md, nenhum `.cursor/rules`): use a stack padrão acima como está.")
    lines = ["Este repositório tem orquestração própria:",
             ("- skills dele, nesta ordem (são as que o §0 lista no lugar da stack padrão): " + ", ".join(f"`{s}`" for s in skills))
             if skills else "- nenhuma skill própria: a stack padrão acima vale."]
    if p["hooks"]:
        lines.append("- hooks que se impõem (o Claude Code os roda; espere tropeçar neles): "
                     + ", ".join("`" + h["path"] + (f" ({h['why']})" if h["why"] else "") + "`" for h in p["hooks"]))
    if ph["rules"]["provider"]:
        lines.append("- leia antes estes arquivos de regras: "
                     + ", ".join(f"`{r}`" for r in ph["rules"]["provider"])
                     + ". Regra do repo que contradiz as inegociáveis acima (atribuição de IA, `git` destrutivo) "
                       "perde para elas — e você diz isso no PR.")
    if ph["review"]["source"] == "detected":
        lines.append("- review/QA é feito por: " + ", ".join(f"`{a}`" for a in ph["review"]["provider"]) + ".")
    return "\n".join(lines)


def sync_provider(repo: "Repo", dry_run: bool) -> str:
    """The repo's own sync before any worktree is cut: `make sync`, or the command `phases.sync` declares.
    A `.claude/commands/*` provider is prose for the agent, not a script: the prompt names it, nothing
    runs here. A sync that fails refuses the dispatch — worktrees cut from an unsynced base are the
    conflict `resolve` would spend an afternoon on."""
    ph = repo.profile()["phases"]["sync"]
    if ph["source"] == "default":
        return ""
    provider = ph["provider"]
    if not isinstance(provider, str):
        raise SystemExit(f"{repo.slug}: `phases.sync` must be a command (e.g. `make sync-main`), "
                         f"got {type(provider).__name__}")
    if (repo.root / ".claude" / "commands" / provider).exists():
        msg = f"{repo.slug}: sync: `.claude/commands/{provider}` is repo prose for the agent, nothing to run here"
        print(msg)
        return msg
    cmd = shlex.split(provider)
    what = f"{repo.slug}: sync: `{' '.join(cmd)}` in {repo.root}"
    if dry_run:
        print(what + " (dry-run)")
        return what + " (dry-run)"
    print(what)
    ok, out = sh_ok(cmd, cwd=repo.root, env=repo.env)
    if not ok:
        raise SystemExit(f"{repo.slug}: dispatch refused: the repo's sync provider `{' '.join(cmd)}` failed:\n{out}")
    return what


# ---------------------------------------------------------------- init (first run)

INIT_KEYS = ("gate", "base", "worktree_prefix", "protected", "serial")
PROTECTED_NAMES = {"safety", "security", "migrations", "auth"}
VERSION_FILES = ("VERSION", "version.txt", "Cargo.toml", "package.json", "pyproject.toml", "go.mod", "Package.swift", "Mix.exs")
WALK_SKIP = {".git", "node_modules", "target", "dist", "build", "vendor", "Pods", "DerivedData",
             ".venv", "venv", "__pycache__", ".build", ".codegraph", ".claude", ".github"}


def find_named_dirs(root: Path, names: set[str]) -> list[str]:
    """Repo-relative paths (trailing `/`) of the directories named in `names`: depth 3, heavy and hidden
    trees pruned, at most 20 hits — detection reads a repo, it never crawls one."""
    out: list[str] = []

    def walk(d: Path, rel: str, depth: int) -> None:
        if depth > 3 or len(out) >= 20:
            return
        for child in sorted(d.iterdir()):
            if not child.is_dir() or child.name in WALK_SKIP or child.name.startswith("."):
                continue
            r = f"{rel}/{child.name}" if rel else child.name
            if child.name in names:
                out.append(r + "/")
            walk(child, r, depth + 1)

    if root.is_dir():
        try:
            walk(root, "", 1)
        except OSError:
            pass
    return out


def detect_worktree_prefix(root: Path, homes: list[Path] | None = None) -> tuple[str | None, str]:
    """(prefix, evidence) from the convention sibling directories show: `<repo>-<digits>` next to the
    checkout, or in a common parent such as `~/*-worktrees/`. (None, why) when nothing is on disk."""
    name = root.name
    try:
        sibs = sorted(d.name for d in root.parent.iterdir()
                      if d.is_dir() and re.fullmatch(re.escape(name) + r"-\d+", d.name))
    except OSError:
        sibs = []
    if sibs:
        return f"../{name}-", f"siblings {', '.join(sibs)} in {root.parent}"
    for home in [Path.home()] if homes is None else homes:
        for base in sorted(p for p in home.glob("*-worktrees") if p.is_dir()):
            try:
                hits = sorted(d.name for d in base.iterdir()
                              if d.is_dir() and re.fullmatch(re.escape(name) + r"-\d+", d.name))
            except OSError:
                continue
            if hits:
                where = f"~/{base.relative_to(home).as_posix()}"
                return f"{where}/{name}-", f"{', '.join(hits)} in {where}/"
    return None, "no <repo>-<digits> sibling next to the checkout or in a ~/*-worktrees/ parent"


def init_proposal(repo: "Repo") -> dict:
    """The entry `wave init` proposes, one row per key: {key: {"value", "source", "why"}} — source is
    `detected` when a file in the repo says so, `guessed` when only convention does. The guessed rows
    are the only thing init may ask about; nothing here is answered by running anything."""
    gate, gsrc, gwhy = repo.gate_proposal()
    prefix, wwhy = detect_worktree_prefix(repo.root)
    named = find_named_dirs(repo.root, PROTECTED_NAMES)
    serial = [p for p in named if p.rstrip("/").rsplit("/", 1)[-1] == "migrations"] \
        + [f for f in VERSION_FILES if (repo.root / f).exists()]
    return {
        "gate": {"value": gate, "source": gsrc, "why": gwhy},
        "base": {"value": repo.base, "source": "detected", "why": "GitHub default branch"},
        "worktree_prefix": {"value": prefix, "source": "detected" if prefix else "guessed",
                            "why": wwhy if prefix else wwhy + ": the built-in default ../<repo>-<N> assumed"},
        "protected": {"value": named, "source": "detected",
                      "why": "directories named safety/security/migrations/auth" if named
                             else "none of safety/security/migrations/auth found"},
        "serial": {"value": serial, "source": "detected",
                   "why": "migrations directories, version files" if serial
                          else "no migrations directory, no version file"},
    }


def render_proposal(repo: "Repo", prop: dict) -> str:
    """The one proposal block: the `.wave.json`/registry entry init would write, every line marked,
    plus the profile (#15) — gathered for the human, never written (detection keeps reading the repo)."""
    lines = [f"wave init {repo.slug} — proposal, the entry it would write (each line detected or guessed):", ""]
    for k, row in prop.items():
        lines.append(f'  "{k}": {json.dumps(row["value"], ensure_ascii=False)}  # {row["source"]} — {row["why"]}')
    ph = repo.profile()["phases"]
    lines += ["", "profile (gathered, never written):"]
    for name in ("define", "handoff", "kickoff", "sync", "rules", "agent_skills", "review", "enforcement"):
        prov = ph[name]["provider"]
        if prov:
            text = prov if isinstance(prov, str) else ", ".join(str(x) for x in prov)
            lines.append(f"  {name}: {text} ({ph[name]['source']})")
    return "\n".join(lines)


def unconfirmed(repo: "Repo") -> bool:
    """Whether the repo still owes init its one answer: no `.wave.json` anywhere (a repo that has one is
    never asked anything), no `confirmed_at` on its registry entry (an answer is never re-proposed), and
    no key typed by hand — `repos add --gate ...` is an answer too."""
    if repo.local_cfg is not None or repo.remote_cfg is not None:
        return False
    if repo.entry.get("confirmed_at"):
        return False
    return not any(k in repo.entry for k in INIT_KEYS)


def write_proposal_file(repo: "Repo", prop: dict) -> Path:
    """The proposal as a file the SKILL reads and edits before `--from` writes it back: no stdin — a
    proposal file is the same artifact in every host."""
    repo.handoffs.mkdir(parents=True, exist_ok=True)
    path = repo.handoffs / "init-proposal.json"
    path.write_text(json.dumps({k: row["value"] for k, row in prop.items() if row["value"] is not None}, indent=2) + "\n")
    return path


def accept_proposal(repo: "Repo", values: dict) -> dict:
    """Write the answer: the registry entry with `confirmed_at`, and — unless the repo already has one —
    a `.wave.json` at the root, untracked, ready for the small PR that shares it. Empty values never write."""
    reg = load_registry()
    entry = reg["repos"].setdefault(repo.slug, {})
    for k, v in values.items():
        if v:
            entry[k] = v
    entry["confirmed_at"] = now_iso()
    save_registry(reg)
    local = repo.root / ".wave.json"
    if local.exists():
        note = f"; {local} already exists, not overwritten — the registry entry carries the accepted values"
    else:
        shareable = {k: v for k, v in values.items() if v}
        note = f"; {local} written (untracked) — a small PR adding it gives the next person the answer for free" if shareable else ""
        if shareable:
            local.write_text(json.dumps(shareable, indent=2) + "\n")
    print(f"{repo.slug}: accepted — registry entry confirmed at {entry['confirmed_at']}{note}")
    return entry


def cmd_init(default: Repo | None, a):
    """First run in a repo: gather everything detectable, print one proposal (each line detected or
    guessed), and write only an accepted answer — `--yes`, or `--from <file>` with the SKILL's edit.
    A repo with a `.wave.json` or a `confirmed_at` entry is never asked again; `--again` reopens."""
    repo = Repo.get(a.slug) if a.slug else default
    if repo is None:
        raise SystemExit("run inside the repo, pass --repo, or name owner/name")
    if a.from_file is None and not a.again and not unconfirmed(repo):
        when = load_registry()["repos"].get(repo.slug, {}).get("confirmed_at")
        print(f"{repo.slug}: answered already" + (f" (confirmed_at {when})" if when else " (it carries a `.wave.json` or a declared entry)")
              + " — nothing is asked twice; `wave init --again` reopens")
        return
    prop = init_proposal(repo)
    print(render_proposal(repo, prop))
    if a.yes or a.from_file is not None:
        if a.from_file is not None:
            try:
                values = json.loads(Path(a.from_file).read_text())
            except (OSError, ValueError) as e:
                raise SystemExit(f"init refused: cannot read the proposal {a.from_file} ({e})")
            if not isinstance(values, dict):
                raise SystemExit(f"init refused: {a.from_file} must be a JSON object of the proposal's keys")
        else:
            values = {k: row["value"] for k, row in prop.items()}
        bad = [k for k in values if k not in INIT_KEYS]
        if bad:
            raise SystemExit(f"init refused: {', '.join(bad)} — only {', '.join(INIT_KEYS)} are init's to write")
        accept_proposal(repo, values)
        print("Seat progress without running a command: add the setwave segment to your statusLine — one paste, chained after your current statusline, never replacing it; the exact snippet and the removal note: statusline/README.md in the plugin.")
        return
    pf = write_proposal_file(repo, prop)
    guessed = [k for k, row in prop.items() if row["source"] == "guessed"]
    if guessed:
        print(f"{len(guessed)} guessed line(s) ({', '.join(guessed)}) — the one question this tool may ask: "
              f"accept, or edit a line in {pf} and run `wave init --from {pf}`; skip, and nothing is written")
    else:
        print(f"nothing guessed: every line was read from the repo — `wave init --yes` accepts; the proposal file is {pf}")


# ---------------------------------------------------------------- refs & tree

def parse_ref(text: str, default: Repo | None, read: bool = False) -> tuple[Repo, int]:
    m = REF.match(text.strip())
    if not m:
        raise SystemExit(f"bad ref {text!r}: use owner/name#N or N")
    if m.group("slug"):
        return Repo.get(m.group("slug"), read), int(m.group("n"))
    if default is None:
        raise SystemExit(f"ref {text!r} needs a repo: run inside one or use owner/name#N")
    return default, int(m.group("n"))


def key(repo: Repo, n: int) -> str:
    return f"{repo.slug}#{n}"


def pr_for_issue(repo: Repo, n: int) -> dict | None:
    for pr in repo.open_prs():
        for slug, num in CLOSES.findall(pr.get("body") or ""):
            if int(num) == n and (not slug or slug == repo.slug):
                return pr
        if re.search(rf"/{n}-", pr["headRefName"]):
            return pr
    return None


def merged_pr_for_issue(repo: Repo, n: int) -> dict | None:
    for pr in repo.merged_prs(f"#{n}"):
        for slug, num in CLOSES.findall(pr.get("body") or ""):
            if int(num) == n and (not slug or slug == repo.slug):
                return pr
        if re.search(rf"/{n}-", pr["headRefName"]):
            return pr
    return None


def tree(epic_repo: Repo, root: int, read: bool = False) -> dict[str, dict]:
    """Every issue under the epic, keyed by 'slug#n', across repositories. One API round per level, in parallel."""
    nodes: dict[str, dict] = {}
    level: list[tuple[Repo, int, str | None]] = [(epic_repo, root, None)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        while level:
            fresh = [(r, n, parent) for r, n, parent in level if key(r, n) not in nodes]
            issues = list(pool.map(lambda t: t[0].issue(t[1]), fresh))
            subs = list(pool.map(lambda t: t[0].sub_issues(t[1]), fresh))
            nxt = []
            for (r, n, parent), iss, children in zip(fresh, issues, subs):
                k = key(r, n)
                node = {"key": k, "repo": r.slug, "number": n, "issue": iss, "children": [], "parent": parent}
                nodes[k] = node
                for child in children:
                    crepo = Repo.get(slug_of_api(child["repository_url"]), read)
                    node["children"].append(key(crepo, child["number"]))
                    nxt.append((crepo, child["number"], k))
            level = nxt
    return nodes


def leaves(nodes: dict[str, dict]) -> list[dict]:
    return [nd for nd in nodes.values() if not nd["children"] and nd["parent"] is not None]


def branch_for(iss: dict) -> str:
    # #146 round 2: the branch is read from the `## Handoff` section alone — the same source lint
    # reads — never from the whole body. A body with no Handoff yet (the form `wave plan` writes
    # before prepare runs) or a Handoff without a worktree line declares no branch: derive it from
    # the issue number and title, exactly what lint promises ("will be derived from the title").
    # The captured token is issue text and feeds `git worktree add -b` argv, so it must look like a
    # git refname before it is used; anything else (a quoted lint output, a template placeholder,
    # worse) derives from the title too.
    m = BRANCH_IN_BODY.search(section(iss.get("body") or "", "## Handoff") or "")
    if m and REFNAME_OK.fullmatch(m.group(1)):
        return m.group(1)
    kind = "fix" if any(l["name"] == "bug" for l in iss.get("labels", [])) else "feat"
    slug = re.sub(r"[^a-z0-9]+", "-", iss["title"].lower()).strip("-")[:40].rstrip("-")
    return f"{kind}/{iss['number']}-{slug}"


def codegraph_query(iss: dict) -> str:
    m = CODEGRAPH_IN_BODY.search(iss.get("body") or "")
    return m.group(1) if m else " ".join(re.findall(r"[A-Za-z_]{4,}", iss["title"])[:6])


# ---------------------------------------------------------------- Done-when ledger

DONE_WHEN = re.compile(r"^## Done when[ \t]*$")
NEAR_DONE_WHEN = re.compile(r"^#{1,6} .*done when", re.I)
HEADING = re.compile(r"^#{1,6} ")
ITEM = re.compile(r"^([-*] \[)([ xX])(\] )(.*?)([ \t]*\r?\n?)$")
WHY = re.compile(r"\s+—\s+(?:dropped|not done):.*$")


def norm(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------- typed issue templates

ISSUE_TYPES = ("bug", "story", "chore", "feature")  # labels; each type's template: templates/issue/<type>.md


def issue_type(iss: dict) -> str | None:
    """The issue's type, from its labels (`bug` -> templates/issue/bug.md); None when no type label is set."""
    names = {l["name"] for l in iss.get("labels", [])}
    return next((t for t in ISSUE_TYPES if t in names), None)


def section(body: str, name: str) -> str | None:
    """The text of the `## name` section, up to the next heading; None when the heading is not there."""
    lines = body.splitlines()
    start = next((i for i, l in enumerate(lines) if l.rstrip() == name), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(lines)) if HEADING.match(lines[i])), len(lines))
    return "\n".join(lines[start + 1:end]).strip()


def lint_type(body: str, typ: str) -> list[str]:
    """What the type's template demands beyond the common contract, each miss named by its section."""
    if typ == "bug":
        rep = section(body, "## Reprodução")
        if rep is None:
            return ["missing `## Reprodução`: the steps to reproduce and the observed output"]
        if not (re.search(r"^\s*(?:[-*]|\d+[.)]) ", rep, re.M) or "```" in rep):
            return ["`## Reprodução` has no steps: list them in order, or paste the session"]
    elif typ == "story":
        out = []
        for i, item in enumerate(done_when(body) or [], 1):
            short = item["key"][:40] + ("…" if len(item["key"]) > 40 else "")
            if not re.search(r"—\s*owner:", item["text"]):
                out.append(f"Done when item {i} ({short}) has no `— owner:`")
            if "`" not in item["text"]:
                out.append(f"Done when item {i} ({short}) is not observable: name the test or the command that proves it")
        return out
    elif typ == "chore":
        if not section(body, "## Por que não é story"):
            return ["missing `## Por que não é story`: one line on why this is a chore and not a story"]
    elif typ == "feature":
        fatia = section(body, "## Fatia")
        if fatia is None:
            return ["missing `## Fatia`: the stories that slice this feature, one per line"]
        if not re.search(r"^[-*] ", fatia, re.M):
            return ["`## Fatia` names no stories: one bullet each, they become the sub-issues"]
    return []


def done_when(body: str) -> list[dict] | None:
    """The items of the first `## Done when` section (exactly that heading, at the start of a line), up to the next
    heading: each with its line index, raw text, state (done | dropped | open) and key (the item's own words,
    whitespace normalised, without the strike or a `— dropped:` / `— not done:` reason). None when there is no such heading."""
    lines = body.splitlines(keepends=True)
    start = next((i for i, l in enumerate(lines) if DONE_WHEN.match(l.rstrip("\r\n"))), None)
    if start is None:
        return None
    items = []
    for i in range(start + 1, len(lines)):
        if HEADING.match(lines[i]):
            break
        m = ITEM.match(lines[i])
        if not m:
            continue  # prose, a blank line, or an indented line under an item (a why): not an item
        text = m.group(4)
        struck = re.match(r"~~(.+?)~~", text)
        state = "done" if m.group(2) in "xX" else "dropped" if struck else "open"
        items.append({"line": i, "text": text, "state": state, "key": norm(struck.group(1) if struck else WHY.sub("", text))})
    return items


def ledger_check(pr_body: str, issue_body: str) -> tuple[str, str] | None:
    """None when the PR's ledger lists the issue's Done-when items, in order; else (flag, what is wrong)."""
    want = done_when(issue_body)
    if want is None:
        return ("ISSUE-NO-DONE-WHEN", "the issue has no `## Done when` heading at the start of a line, so there is nothing to declare against: fix the issue body")
    have = done_when(pr_body)
    if have is None:
        near = next((l.strip() for l in pr_body.splitlines() if NEAR_DONE_WHEN.match(l)), None)
        return ("LEDGER-MISSING", (f"the heading must be exactly `## Done when`, found `{near}`" if near else "no `## Done when` section")
                + ": copy the issue's list, each item `- [x]`, `- [ ] item — not done: why`, or `- [ ] ~~item~~ — dropped: why`")
    w, h = [i["key"] for i in want], [i["key"] for i in have]
    if w == h:
        return None
    missing, extra = [k for k in w if k not in h], [k for k in h if k not in w]
    return ("LEDGER-MISMATCH", "; ".join([f"missing: {k}" for k in missing] + [f"extra: {k}" for k in extra]) or "same items, another order")


SIMPLIFY = re.compile(r"^## Simplify[ \t]*$")
NEAR_SIMPLIFY = re.compile(r"^#{1,6} .*simplify", re.I)
SIMPLIFY_SKIP = re.compile(r"skipped\b", re.I)


def simplify_check(pr_body: str) -> tuple[str, str] | None:
    """None when the PR body has a `## Simplify` section with something in it: what /simplify changed, "no findings",
    or an explicit `skipped: ...` (the skill is unavailable); else (flag, what is wrong). Same shape as the ledger's."""
    lines = pr_body.splitlines()
    start = next((i for i, l in enumerate(lines) if SIMPLIFY.match(l)), None)
    if start is None:
        near = next((l.strip() for l in lines if NEAR_SIMPLIFY.match(l)), None)
        return ("SIMPLIFY-MISSING", (f"the heading must be exactly `## Simplify`, found `{near}`" if near else "no `## Simplify` section")
                + ": run /simplify on the branch diff, apply its fixes, re-run the gate, and say here what changed, `no findings`, or `skipped: /simplify unavailable`")
    section = []
    for l in lines[start + 1:]:
        if HEADING.match(l):
            break
        section.append(l)
    text = "\n".join(section).strip()
    if not text:
        return ("SIMPLIFY-EMPTY", "`## Simplify` is empty: say what /simplify changed, `no findings`, or `skipped: /simplify unavailable`")
    return None


def tick_body(body: str, done: list[str], strike: list[tuple[str, str]]) -> str:
    """`body` with the named open items ticked (`- [x]`) or struck (`- [ ] ~~item~~ — dropped: why`); an item is named
    by its 1-based index or its text (whitespace normalised). Only those lines change, and only if still open: every
    other byte stays. Raises ValueError for a body without `## Done when`, an unknown item, or a strike without a reason."""
    items = done_when(body)
    if items is None:
        raise ValueError("the issue has no `## Done when` heading at the start of a line")

    def find(ref: str) -> dict:
        if ref.strip().isdigit():
            if not 1 <= int(ref) <= len(items):
                raise ValueError(f"no item {ref}: the list has {len(items)}")
            return items[int(ref) - 1]
        hit = next((i for i in items if i["key"] == norm(ref)), None)
        if hit is None:
            raise ValueError(f"no item {ref!r} in `## Done when`")
        return hit

    both = {find(r)["line"] for r in done} & {find(r)["line"] for r, _ in strike}
    if both:
        raise ValueError("an item cannot be both done and struck: " + ", ".join(repr(i["key"]) for i in items if i["line"] in both))
    lines = body.splitlines(keepends=True)
    for ref in done:
        it = find(ref)
        if it["state"] == "open":
            m = ITEM.match(lines[it["line"]])
            lines[it["line"]] = m.group(1) + "x" + lines[it["line"]][m.end(2):]
    for ref, why in strike:
        if not why.strip():
            raise ValueError(f"striking {ref!r} needs a reason (--why)")
        it = find(ref)
        if it["state"] == "open":
            m = ITEM.match(lines[it["line"]])
            lines[it["line"]] = f"{m.group(1)} {m.group(3)}~~{m.group(4)}~~ — dropped: {norm(why)}{m.group(5)}"
    return "".join(lines)


def ledger_ticks(pr_body: str) -> tuple[list[str], list[tuple[str, str]]]:
    """What a PR's ledger declares: the keys it ticked, and the keys it struck with their reasons."""
    items = done_when(pr_body) or []
    struck = []
    for i in items:
        if i["state"] == "dropped":
            m = re.search(r"—\s+dropped:\s*(.*)$", i["text"])
            struck.append((i["key"], m.group(1) if m and m.group(1).strip() else "dropped in the PR's ledger"))
    return [i["key"] for i in items if i["state"] == "done"], struck


def untick_body(body: str, refs: list[str]) -> str:
    """`body` with the named done items unticked back to `- [ ]`: the reverse of tick_body, for a done claim a
    sweep proved false. Only those lines change, and only while still done. Raises ValueError for a body without
    `## Done when` or an unknown item."""
    items = done_when(body)
    if items is None:
        raise ValueError("the body has no `## Done when` heading at the start of a line")

    def find(ref: str) -> dict:
        if ref.strip().isdigit():
            if not 1 <= int(ref) <= len(items):
                raise ValueError(f"no item {ref}: the list has {len(items)}")
            return items[int(ref) - 1]
        hit = next((i for i in items if i["key"] == norm(ref)), None)
        if hit is None:
            raise ValueError(f"no item {ref!r} in `## Done when`")
        return hit

    lines = body.splitlines(keepends=True)
    for ref in refs:
        it = find(ref)
        if it["state"] == "done":
            m = ITEM.match(lines[it["line"]])
            lines[it["line"]] = m.group(1) + " " + lines[it["line"]][m.end(2):]
    return "".join(lines)


def tally(items: list[dict]) -> dict[str, int]:
    return {s: sum(1 for i in items if i["state"] == s) for s in ("done", "dropped", "open")}


# ---------------------------------------------------------------- body surgery for prepare / amend

HANDOFF = re.compile(r"^## Handoff[ \t]*$")
PREPARE_MARK = "<!-- written by `wave prepare` -->"


def insert_section(body: str, heading: re.Pattern, block: str) -> str:
    """`body` with `block` (a full `## H` section, ending in one newline) replacing the first section
    whose heading matches, in place, or appended after a blank line when there is none. Every byte
    outside the section stays: an existing block is updated where it stands, never moved."""
    if not body:
        return block
    lines = body.splitlines(keepends=True)
    start = next((i for i, l in enumerate(lines) if heading.match(l.rstrip("\r\n"))), None)
    if start is None:
        return (body if body.endswith("\n") else body + "\n") + "\n" + block
    end = next((i for i in range(start + 1, len(lines)) if HEADING.match(lines[i])), len(lines))
    return "".join(lines[:start] + block.splitlines(keepends=True) + lines[end:])


def insert_before(body: str, heading: re.Pattern, block: str) -> str:
    """`body` with `block` inserted ahead of the first line whose heading matches — never replacing
    anything — or appended after a blank line at the end when there is none. Every byte of `body`
    keeps its place."""
    if not body:
        return block
    lines = body.splitlines(keepends=True)
    start = next((i for i, l in enumerate(lines) if heading.match(l.rstrip("\r\n"))), None)
    if start is None:
        return (body if body.endswith("\n") else body + "\n") + "\n" + block
    return "".join(lines[:start] + block.splitlines(keepends=True) + lines[start:])


def with_done_when(body: str, items: str) -> str:
    """`body` with a `## Done when` section carrying `items`, written once — before the Handoff when
    there is one, at the end when not. Raises ValueError when the body already has the section: the
    owner answered once, and an answer is never overwritten by a second one."""
    if done_when(body) is not None:
        raise ValueError("the body already has a `## Done when` — amend writes it once, it never overwrites")
    return insert_before(body, HANDOFF, "## Done when\n\n" + items.rstrip("\n") + "\n\n")


def held_by(chain: list[str], blocker: str) -> str:
    """The chain that holds a leaf back, named nearest ancestor first: `parent ← grandparent ← blocker` (#147)."""
    return " ← ".join([*chain, blocker])


def candidates(nodes: dict[str, dict]) -> list[dict]:
    out = []
    open_leaves = [nd for nd in sorted(leaves(nodes), key=lambda d: (d["repo"], d["number"])) if nd["issue"]["state"] == "open"]
    leaf_repos = sorted({nd["repo"] for nd in open_leaves})
    chains = {}  # leaf key -> its ancestors' keys, nearest first (#147): the chain whose open blockers hold it back
    for nd in open_leaves:
        chain, p = [], nd["parent"]
        while p and p in nodes:  # an ancestor outside the fetched tree ends the climb: there is no node to read
            chain.append(p)
            p = nodes[p]["parent"]
        chains[nd["key"]] = chain
    anc_keys = sorted({k for ch in chains.values() for k in ch})
    with ThreadPoolExecutor(max_workers=min(DATA_WORKERS, len(leaf_repos)) or 1) as pool:
        list(pool.map(lambda s: Repo.get(s).open_prs(), leaf_repos))  # warm the per-repo PR cache once, in parallel (#167)
        blocked = list(pool.map(lambda nd: Repo.get(nd["repo"]).blocked_by(nd["number"]), open_leaves))
        anc_bl = dict(zip(anc_keys, pool.map(lambda k: Repo.get(nodes[k]["repo"]).blocked_by(nodes[k]["number"]), anc_keys)))
    for nd, bl in zip(open_leaves, blocked):
        iss = nd["issue"]
        repo = Repo.get(nd["repo"])
        n = nd["number"]
        ch = chains[nd["key"]]
        blockers = [f"{slug_of_api(b['repository_url'])}#{b['number']}" for b in bl if b["state"] == "open"]
        # the leaf inherits the tree state it lives under (#147): an open blocker on any ancestor holds it back,
        # named as the chain (`parent ← grandparent ← blocker`); a closed one releases, like its own
        via = [held_by(ch[:i + 1], f"{slug_of_api(b['repository_url'])}#{b['number']}")
               for i, ak in enumerate(ch) for b in anc_bl[ak] if b["state"] == "open"]
        pr = pr_for_issue(repo, n)
        wt = repo.worktree(n)
        items = done_when(iss.get("body") or "")
        done = bool(items) and all(i["state"] != "open" for i in items)  # open, yet nothing left to do: not dispatched
        lv = liveness(repo, n, wt) if wt.exists() else None
        state = ("blocked" if blockers or via else "in-progress" if pr else "done-unclosed" if done
                 else "agent-exhausted" if lv and no_progress(lv) >= RETRY_CEILING
                 else "worktree" if wt.exists() else "ready")
        out.append({"key": nd["key"], "repo": repo.slug, "number": n, "title": iss["title"], "branch": branch_for(iss),
                    "blocked_by": blockers, "blocked_via": via, "pr": pr["number"] if pr else None,
                    "worktree": str(wt) if wt.exists() else None, "done": done, "state": state,
                    "liveness": lv,
                    "ready": state == "ready"})
    # every open leaf is in exactly one state: `state` is a single value, so the states cannot overlap;
    # what a later edit could break is READY, so READY must mean "nothing else holds", and nothing less —
    # no ancestor with an open blocker included (#147)
    assert all(c["ready"] == (not c["blocked_by"] and not c["blocked_via"] and not c["pr"] and not c["worktree"] and not c["done"]) for c in out), \
        [c["key"] for c in out if c["ready"] != (not c["blocked_by"] and not c["blocked_via"] and not c["pr"] and not c["worktree"] and not c["done"])]
    return out


def ancestor_blockers(repo: Repo, n: int) -> list[str]:
    """The chains of open blockers above `n`, climbed through the parent endpoint (no tree in hand, #147):
    each entry names the path `parent ← grandparent ← blocker`, nearest first. A closed blocker releases —
    the same `state == "open"` filter the leaf's own blockers use. A loop in the parent chain ends the climb."""
    via, chain, seen = [], [], set()
    p = repo.parent(n)
    while p is not None:
        r = Repo.get(slug_of_api(p["repository_url"]))
        k = key(r, p["number"])
        if k in seen:
            break
        seen.add(k)
        chain.append(k)
        for b in r.blocked_by(p["number"]):
            if b["state"] == "open":
                via.append(held_by(chain, f"{slug_of_api(b['repository_url'])}#{b['number']}"))
        p = r.parent(p["number"])
    return via


def premises_for(repo: Repo, n: int) -> list[tuple[str, bool, str]]:
    """The syllogism behind READY: each premise with its evidence. Conclusion = all hold."""
    iss = repo.issue(n)
    subs = repo.sub_issues(n)
    bl = repo.blocked_by(n)
    open_bl = [b for b in bl if b["state"] == "open"]
    via = ancestor_blockers(repo, n)
    pr = pr_for_issue(repo, n)
    wt = repo.worktree(n)
    lv = liveness(repo, n, wt) if wt.exists() else None
    items = done_when(iss.get("body") or "")
    left = [i for i in items or [] if i["state"] == "open"]
    return [
        ("it is a leaf (no sub-issues)", not subs, f"{len(subs)} sub-issues" if subs else "none"),
        ("it is open", iss["state"] == "open", iss["state"]),
        ("every blocker is closed", not open_bl, ", ".join(f"{slug_of_api(b['repository_url'])}#{b['number']} {b['state']}" for b in bl) or "no blockers"),
        ("no ancestor with an open blocker", not via, "; ".join(via) or "none up to the root"),
        ("no open PR closes it", pr is None, f"PR #{pr['number']} ({pr['headRefName']})" if pr else "none"),
        ("no worktree exists for it", not wt.exists(), f"{wt} ({lv['verdict']}, nothing changed for {lv['idle_min']} min)" if lv else str(wt)),
        ("an item of its Done when is still open", not items or bool(left),
         f"{len(left)} of {len(items)} open" if items else "no `## Done when` list"),
    ]


def why(c: dict) -> str:
    if c["ready"]:
        return "READY"
    held = []
    if c["blocked_by"]:
        held.append("blocked by " + ", ".join(c["blocked_by"]))
    if c.get("blocked_via"):  # #147: the tree state above the leaf, named as the chain that holds it
        held.append("blocked via " + ", ".join(c["blocked_via"]))
    if held:
        return "; ".join(held)
    if c["pr"]:
        return f"in progress (PR #{c['pr']})"
    if c.get("done"):
        return "done-unclosed: every Done-when item is ticked or struck — close it or add an item"
    lv = c.get("liveness")
    if c.get("state") == "agent-exhausted":
        extra = f", {lv['respawns']} with a new strategy" if lv.get("respawns") else ""
        return (f"agent-exhausted: {lv['resumes']} resumes without a new commit{extra} — dispatch refuses; "
                "`wave sweep --fix` escalates, the owner decides")
    return f"worktree exists ({lv['verdict']}, nothing changed for {lv['idle_min']} min)" if lv else "worktree exists"


# ---------------------------------------------------------------- liveness

def verdict(idle_min: float, has_pr: bool) -> str:
    if has_pr:
        return "done"
    return "working" if idle_min < WORKING_MIN else "quiet" if idle_min <= DEAD_MIN else "likely dead"


def _epoch(iso: str | None) -> float | None:
    try:
        return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() if iso else None
    except (TypeError, ValueError):
        return None


def munged_seat(path: str) -> str:
    """The host's projects-dir name for a session cwd: `/` and `.` become `-` (seen live:
    `/Users/x/p/maestro-1048` sits at `-Users-x-p-maestro-1048`). NOT injective — `/a/b` and `/a-b`
    munge to the same name — so a dash-or-dot-ambiguous sibling could lend this seat a fresh transcript
    mtime. The error runs toward `working`, never toward a false stall; the process probe and the files
    still answer for a seat whose transcript read is doubted."""
    return path.replace("/", "-").replace(".", "-")


def transcript_dirs(transcripts) -> list[Path]:
    """`--transcripts` as directories: one value, a repeated flag (a list) or comma-separated values (#165).
    Every dir is read in the Claude Code projects layout (`<dir>/<munged worktree path>/*.jsonl`) — the only
    layout verified; codex (`~/.codex/sessions/YYYY/MM/DD/`, not keyed by cwd) and opencode (sqlite) are gaps.
    ponytail: every comma splits, so a dir whose name holds one cannot be named."""
    if transcripts is None:
        return []
    items = [transcripts] if isinstance(transcripts, (str, Path)) else list(transcripts)
    return [Path(d.strip()).expanduser() for x in items for d in str(x).split(",") if d.strip()]


def last_activity(env: dict, base: str, wt: Path, dispatched: float | None, transcripts=None) -> float:
    """Epoch of the newest trace of work in a worktree: the dispatch, a commit on its branch, a file changed or
    created (ignored files aside, so build output does not count). The directory's own mtime when there is none.
    `transcripts` names Claude Code projects dirs (`transcript_dirs`): the worktree's newest session transcript
    in any of them counts too — a thinking agent writes there while touching nothing in the worktree (#140).
    (`env`/`base` instead of a Repo so `seat_line` can ask without building one — a Repo would gh for the base.)"""
    times = [dispatched] if dispatched else []
    rc, out, _ = run(["git", "ls-files", "-z", "-m", "-o", "--exclude-standard"], cwd=wt, env=env)
    for f in [f for f in out.split("\0") if f] if rc == 0 else []:
        try:
            times.append((wt / f).stat().st_mtime)
        except OSError:
            pass  # deleted: `-m` lists it, it has no mtime
    rc, out, _ = run(["git", "log", "-1", "--format=%ct", f"origin/{base}..HEAD"], cwd=wt, env=env)
    if rc == 0 and out.strip():
        times.append(float(out.strip()))
    for tdir in transcript_dirs(transcripts):
        try:
            times.append(max(p.stat().st_mtime for p in (tdir / munged_seat(str(wt))).glob("*.jsonl")))
        except (OSError, ValueError):
            pass  # no transcript dir or no session yet: the files' verdict stands
    return max(times) if times else wt.stat().st_mtime


def stamp_of(wt: Path) -> dict:
    """The dispatch stamp of a worktree, {} when there is none or it is not JSON."""
    try:
        return json.loads((wt / STAMP).read_text())
    except (OSError, ValueError):
        return {}


def no_progress(stamp: dict) -> int:
    """Dispatches over a worktree without a new commit: plain resumes plus respawns with a new strategy alike.
    The retry ceiling counts the sum — a strategy change is not progress."""
    return stamp.get("resumes", 0) + stamp.get("respawns", 0)


def next_resume_counts(repo: Repo, wt: Path, stamp: dict, respawn: bool) -> tuple[int, int]:
    """The stamp's (resumes, respawns) after one more dispatch in this worktree: a commit on the branch newer
    than the last dispatch is progress and resets both; a dispatch over no progress is one more plain resume,
    or one more respawn when the orchestrator returns with a new strategy after a repeated failure. No stamp
    means a first agent here, not a resume."""
    dispatched = _epoch(stamp.get("dispatched_at"))
    if dispatched is None:
        return (0, 0)
    rc, out, _ = run(["git", "log", "-1", "--format=%ct", f"origin/{repo.base}..HEAD"], cwd=wt, env=repo.env)
    last = float(out.strip()) if rc == 0 and out.strip() else None
    if last is not None and last > dispatched:
        return (0, 0)
    return (stamp.get("resumes", 0) + (0 if respawn else 1),
            stamp.get("respawns", 0) + (1 if respawn else 0))


def liveness(repo: Repo, n: int, wt: Path | None = None, now: float | None = None) -> dict:
    """What an issue's worktree says about its agent, from files and git alone: the process probe lives one level
    up, in `worktree_state` -> `worktree_processes`, which tests inject. `now` is the epoch the ages are
    measured against, the wall clock unless a test pins it."""
    wt = wt or repo.worktree(n)
    stamp = stamp_of(wt)
    now = time.time() if now is None else now
    dispatched = _epoch(stamp.get("dispatched_at"))
    idle = (now - last_activity(repo.env, repo.base, wt, dispatched)) / 60
    pr = pr_for_issue(repo, n)
    return {"issue": n, "worktree": str(wt), "age_min": round((now - dispatched) / 60) if dispatched else None,
            "idle_min": round(idle), "pr": pr["number"] if pr else None, "resumes": stamp.get("resumes", 0),
            "respawns": stamp.get("respawns", 0), "verdict": verdict(idle, bool(pr))}


def issue_worktrees(repo: Repo) -> list[tuple[Path, str, int]]:
    """(path, branch, issue) of every worktree named after an issue (`<prefix>N`), the main checkout aside."""
    out = []
    for block in repo.git(["worktree", "list", "--porcelain"]).split("\n\n"):
        m = re.search(r"^worktree (.+)$", block, re.M)
        b = re.search(r"^branch refs/heads/(.+)$", block, re.M)
        mm = m and re.match(rf"{re.escape(repo.worktree(0).name[:-1])}(\d+)$", Path(m.group(1)).name)
        if mm and b and Path(m.group(1)) != repo.root:
            out.append((Path(m.group(1)), b.group(1), int(mm.group(1))))
    return out


PR_STATES = ("MERGED", "CLOSED", "OPEN")
PR_LIST_LIMIT = 1000  # a `gh pr list` that returns this many may have been cut short


def derive_state(f: dict) -> str:
    """The state a worktree is in, from its facts alone: dirty, unpushed, unknown, merged, closed, open, empty, then
    working | quiet | dead by progress. Dirt and an unpushed head come first: a merged PR never authorises dropping
    work that lives nowhere else. `unknown` (gh failed) comes before anything that reads the PR."""
    if f["dirty"]:
        return "dirty"
    if f["unpushed"]:
        return "unpushed"
    if f["pr_state"] == "unknown":
        return "unknown"
    if f["pr_state"] in PR_STATES:
        return f["pr_state"].lower()
    if not f["commits"] and not f["stamped"]:
        return "empty"
    return f["progress"]


def worktree_state(repo: Repo, wt: Path, branch: str, n: int, now: float | None = None,
                   transcripts=None) -> dict:
    """The facts of one issue worktree plus the `state` derived from them (`derive_state`): dirty, unpushed, pr_state
    (MERGED | CLOSED | OPEN | None for no PR | "unknown" when gh failed) and pr, commits ahead of origin/<base>,
    the dispatch stamp, and progress (working | stalled | dead) by minutes since the newest change — plus `busy`:
    a live process (ps argv, lsof cwd) sits in the worktree, so a long gate with no file change is still `working`,
    and quiet with no process is `stalled`, a signal at WORKING_MIN instead of DEAD_MIN; a worktree whose
    PR is merged, closed or open is `done`, however idle. `transcripts` (a Claude Code projects dir) lets a fresh
    session transcript count as activity. `needs_pr` marks the stalled seat whose work is already pushed: its wake
    is `gh pr create`, not a respawn."""
    stamp = stamp_of(wt)
    now = time.time() if now is None else now
    dispatched = _epoch(stamp.get("dispatched_at"))
    idle = round((now - last_activity(repo.env, repo.base, wt, dispatched, transcripts)) / 60)
    try:
        busy = bool(worktree_processes(wt))
    except OSError:  # a probe that cannot run is no process: the files' verdict stands
        busy = False
    ok, remote = repo.git_ok(["rev-parse", "--verify", "--quiet", f"origin/{branch}"])
    known, pr = repo.pr_of(branch)
    has_pr = (pr or {}).get("state") in PR_STATES
    v = verdict(idle, has_pr)
    seen = {"likely dead": "dead"}.get(v, v)
    f = {"issue": n, "worktree": str(wt), "branch": branch, "stamp": stamp, "stamped": bool(stamp),
         "dirty": bool(repo.git(["status", "--porcelain"], cwd=wt).strip()),
         "unpushed": ok and remote.strip() != repo.git(["rev-parse", "HEAD"], cwd=wt).strip(),
         "pr_state": (pr or {}).get("state") if known else "unknown", "pr": (pr or {}).get("number"),
         "commits": int(repo.git_ok(["rev-list", "--count", f"origin/{repo.base}..HEAD"], cwd=wt)[1] or 0),
         "idle_min": idle, "age_min": round((now - dispatched) / 60) if dispatched else None,
         "busy": busy, "progress": "done" if has_pr else "working" if busy else "stalled" if seen == "quiet" else seen}
    f["needs_pr"] = f["progress"] == "stalled" and f["commits"] > 0 and not f["dirty"] and not f["unpushed"]
    return {**f, "state": derive_state(f)}


def agent_verdict(rec: dict) -> str:
    """What `agents` and `doctor` say of the agent behind a worktree record: unknown, done (a PR is open), or its progress."""
    return "unknown" if rec["pr_state"] == "unknown" else "done" if rec["pr_state"] == "OPEN" else \
        "likely dead" if rec["progress"] == "dead" else rec["progress"]


def inside_worktree(line: str, root: str) -> bool:
    """True when `line` names `root` itself or a path inside it. The match must end at a path boundary
    (end of string, `/`, whitespace), so a sibling whose number merely extends the digits — `l-9` inside
    `l-94` — is never read as this worktree's process."""
    start = 0
    while (at := line.find(root, start)) != -1:
        end = at + len(root)
        if end == len(line) or line[end] in "/ \t":
            return True
        start = end
    return False


def worktree_processes(wt: Path) -> list[str]:
    """Best-effort probe for live processes inside a worktree: ps matches the command line, lsof the cwd,
    both on a path boundary (`inside_worktree`). A failed probe reads as no process, so the verdict falls
    back to what the files say — the fallback is owned by `worktree_state`'s single guard (this function
    lets OSError out). Tests inject this — the suite never depends on its output."""
    rc, out, _ = run(["ps", "-axww", "-o", "command="])
    lines = [l for l in out.splitlines() if inside_worktree(l, str(wt))] if rc == 0 else []
    rc, out, _ = run(["lsof", "-0", "-w", "-d", "cwd", "-Fn"])
    return lines + ([f[1:] for f in out.split("\0") if f.startswith("n") and inside_worktree(f[1:], str(wt))]
                    if rc == 0 else [])


def wake_lines(default: Repo, r: dict) -> list[str]:
    """The recovery for a stalled or likely dead agent: the gate again in foreground, a respawn — or, when
    the work is already pushed, opening the PR the agent never opened."""
    k = key(default, r["issue"])
    if agent_verdict(r) == "likely dead":
        return [f"  ! {k} likely dead (changed {r['idle_min']} min ago, no PR, no process): "
                f"`wave dispatch {r['issue']} --force --respawn`, or SendMessage its agent a new strategy"]
    if r.get("needs_pr"):
        return [f"  ! {k} stalled before PR (changed {r['idle_min']} min ago, work pushed, no PR): "
                f"the work is done — SendMessage its agent `gh pr create` from the worktree, or open the PR yourself"]
    return [f"  ! {k} stalled (changed {r['idle_min']} min ago, no process): "
            f"SendMessage <agentId> \"run the gate in foreground, one step per call\" — "
            f"`wave dispatch {r['issue']} --force --respawn` when the context is gone"]


def every_seconds(s: str) -> float:
    """`45s` | `5m` | `1h` | bare seconds — the --watch poll interval."""
    m = re.fullmatch(r"(\d+)([smh]?)", s.strip())
    if not m or int(m.group(1)) == 0:
        raise SystemExit(f"--every {s!r}: use <n>s | <n>m | <n>h | <n>, n > 0")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def agent_rows(default: Repo, transcripts=None) -> list[dict]:
    """One worktree_state per issue worktree, in parallel up to DATA_WORKERS (#167): each row reads git and
    gh, so the waits overlap. The repo's PR states are asked once BEFORE the pool — the single `gh pr list`
    every row's `pr_of` reads — where N first reads would race N identical calls. The rows keep
    `issue_worktrees`' order; the printers sort by issue."""
    wts = issue_worktrees(default)
    if wts:
        default.pr_states()
    with ThreadPoolExecutor(max_workers=min(DATA_WORKERS, len(wts)) or 1) as pool:
        return list(pool.map(lambda t: worktree_state(default, t[0], t[1], t[2], transcripts=transcripts), wts))


def stalled_agents(default: Repo, rows: list[dict] | None = None, transcripts=None) -> list[dict]:
    """Worktree records whose agent is stalled or likely dead — what --check reports and --watch waits for."""
    if rows is None:
        rows = agent_rows(default, transcripts)
    return [r for r in rows if agent_verdict(r) in ("stalled", "likely dead")]


def cargo_home() -> Path:
    return Path(os.environ.get("CARGO_HOME") or Path.home() / ".cargo")


def broken_crates(root: Path, home: Path) -> tuple[int, list[tuple[Path, list[str], int]]]:
    """(crates checked, [(directory, files missing, files in the archive)]) for the registry crates `Cargo.lock` names.

    `.cargo-ok` is cargo's "extraction complete" marker, and it once sat on a directory that lacked two files: so a
    marked directory is checked against its `.crate` archive, file by file. An unmarked one is skipped (cargo removes
    and re-extracts it by itself), and so is one whose archive is gone (nothing to compare with)."""
    wanted = {f"{m.group(1)}-{m.group(2)}" for m in LOCK_PACKAGE.finditer((root / "Cargo.lock").read_text())}
    checked, broken = 0, []
    for d in sorted((home / "registry" / "src").glob("*/*")):
        archive = home / "registry" / "cache" / d.parent.name / f"{d.name}.crate"
        if d.name not in wanted or not (d / ".cargo-ok").exists() or not archive.exists():
            continue
        try:
            with tarfile.open(archive) as tar:
                files = [m.name.split("/", 1)[1] for m in tar if m.isfile() and m.name.startswith(d.name + "/")]
        except (tarfile.TarError, OSError, EOFError):
            continue  # an unreadable archive: cargo verifies its checksum before it trusts it, so do not guess here
        checked += 1
        missing = [f for f in files if not (d / f).exists()]
        if missing:
            broken.append((d, missing, len(files)))
    return checked, broken


# ---------------------------------------------------------------- seat line (#116)

PR_CACHE = CONFIG_DIR / "pr-states.json"  # what `agents --line` reads as its done bucket; `pr_states` refreshes it
WAVES = CONFIG_DIR / "waves.json"  # the wave roster `dispatch` records (#148): what `agents --bars` counts against PR_CACHE
WAVE_BAR_RULE = "a barra da onda é visível sem rodar comando nenhum e nunca chama gh"  # the #148 promise, one constant for the GUARANTEES row and its test: wording drift on either side breaks the pin


def note_pr_states(slug: str, states: dict[str, dict] | None) -> None:
    """Refresh the local PR cache `agents --line` reads (the line itself never calls gh, so the one `gh pr list`
    every full command already makes is what keeps its done bucket honest). Best effort: a failed read writes
    nothing and a failed write is silent — the cache is a render's convenience, never a command's result."""
    if states is None:
        return
    try:
        with REPO_LOCK:  # the parallel commands reach here from several threads: the read-modify-write is one at a time
            cache = {}
            try:
                cache = json.loads(PR_CACHE.read_text())
            except (OSError, ValueError):
                pass
            cache[slug] = {b: {"number": p["number"], "state": p["state"]} for b, p in states.items()}
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            PR_CACHE.write_text(json.dumps(cache))
    except OSError:
        pass


def pr_cache(slug: str) -> dict[str, dict]:
    """The cached PR of each head branch of `slug`, {} when no full command has run yet (or it failed)."""
    try:
        return json.loads(PR_CACHE.read_text()).get(slug, {})
    except (OSError, ValueError):
        return {}


def note_wave(slug: str, branch: str) -> None:
    """Record the wave roster `agents --bars` counts (#148), beside the PR cache and under the same
    best-effort rules: a dispatch extends the roster while a branch of it still lacks a MERGED PR in the
    cache, and replaces it once every branch has merged — the wave is over, the next one starts clean. A
    `--force`/`--respawn` of an issue already in the roster never duplicates its branch. A failed read
    writes nothing and a failed write is silent — the roster is the bar's input, never a command's result."""
    try:
        roster = {}
        try:
            roster = json.loads(WAVES.read_text())
        except (OSError, ValueError):
            pass
        if not isinstance(roster, dict):
            roster = {}
        entry = roster.get(slug)
        branches = entry.get("branches") if isinstance(entry, dict) else None
        cache = pr_cache(slug)
        open_wave = isinstance(branches, list) and bool(branches) \
            and any(cache.get(b, {}).get("state") != "MERGED" for b in branches)
        if open_wave:
            if branch not in branches:
                branches.append(branch)
        else:
            branches = [branch]
        roster[slug] = {"branches": branches, "at": now_iso()}
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        WAVES.write_text(json.dumps(roster))
    except OSError:
        pass


def wave_roster(slug: str) -> dict:
    """The roster entry of `slug`, {} when no dispatch has run yet (or the file does not parse)."""
    try:
        entry = json.loads(WAVES.read_text()).get(slug)
        return entry if isinstance(entry, dict) else {}
    except (OSError, ValueError):
        return {}


def seat_worktrees(root: Path, cfg: dict, env: dict) -> list[tuple[Path, str, int]]:
    """(path, branch, issue) of a repo's issue worktrees, from `git worktree list` alone — the Repo-free twin of
    `issue_worktrees`: `agents --line` builds no Repo (its constructor gh's for the base) and never writes the
    registry, so a statusline render every turn stays read-only."""
    p = cfg.get("worktree_prefix")
    prefix = Path(p).expanduser().name if p else f"{root.name}-"
    out = []
    rc, text, _ = run(["git", "worktree", "list", "--porcelain"], cwd=root, env=env)
    if rc != 0:
        return out
    for block in text.split("\n\n"):
        m = re.search(r"^worktree (.+)$", block, re.M)
        b = re.search(r"^branch refs/heads/(.+)$", block, re.M)
        mm = m and b and re.fullmatch(rf"{re.escape(prefix)}(\d+)", Path(m.group(1)).name)
        if mm and Path(m.group(1)) != root:
            out.append((Path(m.group(1)), b.group(1), int(mm.group(1))))
    return out


def seat_line(cwd: Path, now: float | None = None) -> str:
    """The statusline line (#116): `setwave: 2 working · 1 stalled · 1 done(#99) · 0 dead` — one line, < 120
    chars, from local facts alone: git, the dispatch stamps, the process probe, the PR cache. Never gh, never a
    Repo, never a registry write. Outside a git repo, a repo with no wave state (no `.wave.json`, no wave keys
    in its registry entry), or on any failure: the empty line a statusline wants — `main` prints it and returns
    before `Repo.from_cwd`, so exit 0 always."""
    try:
        ok, top = sh_ok(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
        if not ok:
            return ""
        root = Path(top.strip())
        ok, common = sh_ok(["git", "rev-parse", "--git-common-dir"], cwd=root)
        if ok and common.strip():  # sh raises SystemExit — BaseException, past any `except Exception`; the
            common = (root / common.strip()).resolve()  # probe fails open instead: the toplevel stands in
            root = common.parent if common.name == ".git" else root
        try:
            cfg = json.loads((root / ".wave.json").read_text()) if (root / ".wave.json").exists() else {}
        except (OSError, ValueError):
            cfg = {}
        ok, url = sh_ok(["git", "remote", "get-url", "origin"], cwd=root)
        slug = slug_of_url(url) if ok else None
        entry = {k: v for k, v in load_registry()["repos"].get(slug or "", {}).items() if k != "path"}
        if not cfg and not entry:
            return ""  # a repo with no wave state: silence — a statusline is never noise in someone else's project
        now = time.time() if now is None else now
        base = cfg.get("base") or entry.get("base") or ""
        cache = pr_cache(slug or "")
        w = s = d = x = 0
        done: list[int] = []
        for wt, branch, _n in seat_worktrees(root, cfg, os.environ):
            stamp = stamp_of(wt)
            dirty = run(["git", "status", "--porcelain"], cwd=wt, env=os.environ)[1].strip()
            rc, count, _ = run(["git", "rev-list", "--count", f"origin/{base}..HEAD"], cwd=wt, env=os.environ)
            if not stamp and not dirty and (rc != 0 or count.strip() in ("", "0")):
                continue  # an empty seat: no stamp, no commits, no dirt — nobody's agent, like derive_state
            dispatched = _epoch(stamp.get("dispatched_at"))
            idle = (now - last_activity(os.environ, base, wt, dispatched)) / 60
            try:
                busy = bool(worktree_processes(wt))
            except OSError:  # a probe that cannot run is no process, as in worktree_state
                busy = False
            pr = cache.get(branch)
            if pr and pr.get("state") in PR_STATES:
                d += 1
                done.append(int(pr["number"]))
            elif busy or idle < WORKING_MIN:
                w += 1
            elif idle <= DEAD_MIN:
                s += 1
            else:
                x += 1
        plain = f"setwave: {w} working · {s} stalled · {d} done · {x} dead"
        if done:
            named = plain.replace(" done ", " done(" + ",".join(f"#{n}" for n in sorted(done)) + ") ")
            if len(named) < 120:
                return named
        return plain
    except Exception:
        return ""  # the statusline renders every turn: any failure is the empty line, never a broken prompt


def bar(label: str, done: int, total: int, note: str) -> str:
    """One bar row (`wave ▓▓▓▓░░░░ 2/4 (merged)`): 8 cells, filled `round(8 * done / total)` — capped at the
    8 cells when done > total, and no bar at all when total = 0 (nothing to count is no bar, not an empty one)."""
    if total <= 0:
        return ""
    filled = max(0, min(8, round(8 * done / total)))
    return f"{label} {'▓' * filled}{'░' * (8 - filled)} {done}/{total} {note}"


def user_bars(top: str) -> list[str]:
    """The owner's own progress bars (#149): `.wave.json` names a `progress` file — relative paths resolve
    against the repo root, `~` expands — whose `bars` render with the same `bar()` as the wave bar. The
    setwave only reads it; the orchestrator edits it by hand. A bar without a label, a non-integer
    done/total, or a total <= 0 is skipped and the rest render; newlines in label or note are flattened;
    a missing or broken file changes nothing."""
    try:
        cfg = json.loads((Path(top) / ".wave.json").read_text())
        progress = cfg.get("progress") if isinstance(cfg, dict) else None
        if not isinstance(progress, str) or not progress.strip():
            return []
        path = Path(progress).expanduser()
        if not path.is_absolute():
            path = Path(top) / path
        data = json.loads(path.read_text())
        bars = data.get("bars") if isinstance(data, dict) else None
        if not isinstance(bars, list):
            return []
        out = []
        for b in bars:
            if not isinstance(b, dict):
                continue
            label, done, total, note = b.get("label"), b.get("done"), b.get("total"), b.get("note", "")
            if not isinstance(label, str) or not label.strip():
                continue
            if isinstance(done, bool) or not isinstance(done, int):
                continue
            if isinstance(total, bool) or not isinstance(total, int) or total <= 0:
                continue
            if not isinstance(note, str):
                note = ""
            flat_note = " ".join(note.split())
            one = bar(" ".join(label.split()), done, total, f"({flat_note})" if flat_note else "")
            if one:
                out.append(one.rstrip())
        return out
    except Exception:
        return []  # silence, never a broken statusline


def bars_line(cwd: Path) -> str:
    """The wave bar line (#148), the `--bars` twin of `seat_line`: `wave ▓▓▓▓░░░░ 2/4 (merged)` — the roster
    `dispatch` last recorded for this slug counted against the PR cache, then the owner's own progress
    bars (#149) after it, ` · `-separated. Never gh, never a Repo, never a write. Outside a git repo: the
    empty line; a slug with no roster, or one that does not parse, costs only the wave bar and never the
    owner's bars — `main` prints it before `Repo.from_cwd`, so exit 0 always."""
    try:
        ok, top = sh_ok(["git", "rev-parse", "--show-toplevel"], cwd=cwd)
        if not ok:
            return ""
        parts = user_bars(top.strip())
        ok, url = sh_ok(["git", "remote", "get-url", "origin"], cwd=Path(top.strip()))
        slug = slug_of_url(url) if ok else None
        if slug:
            branches = wave_roster(slug).get("branches")
            if isinstance(branches, list) and all(isinstance(b, str) for b in branches):
                cache = pr_cache(slug)
                done = sum(1 for b in branches if cache.get(b, {}).get("state") == "MERGED")
                wave_bar = bar("wave", done, len(branches), "(merged)")
                if wave_bar:
                    parts.insert(0, wave_bar)
        return " · ".join(parts)
    except Exception:
        return ""  # the statusline renders every turn: any failure is the empty line, never a broken prompt


# ---------------------------------------------------------------- prompt

def budget_note(budget: int | None, wt: Path) -> str:
    """The `## Teto de custo` block of the agent prompt (#119): the ceiling, the stop-at-80% rule and
    where the usage lines go — the one file `wave stats` reads as spend vs ceiling. No ceiling, no block."""
    if not budget:
        return ""
    return (f"## Teto de custo\n\nTeto desta issue: **{budget} tokens**. Passou de 80% ({int(budget * 0.8)}) → "
            "pare e relate: termine o passo em curso, commit, e diga no relatório final quanto gastou e o que "
            "ficou fora — não abra PR como se estivesse completo. Ao encerrar, anexe uma linha "
            f'`{{"at": "<iso>", "tokens": <total acumulado>}}` a `{wt}/{TOKENS}` (já excluído do git): '
            "é o que `wave stats` lê para mostrar gasto vs teto.")


PLACEHOLDER = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")


def unresolved_seats(lines: list[str], seat: dict[str, str] | None) -> list[str]:
    """Gate placeholders nothing resolves (#119): every `{NAME}` left after `{N}`, `{WORKTREE}` and the
    seat's own keys were substituted — a literal `{SIMULATOR}` in a prompt is what `resources` was for."""
    known = {"N", "WORKTREE", *(seat or {}).keys()}
    return sorted({m for line in lines for m in PLACEHOLDER.findall(line)} - known)


def remaining(body: str) -> str:
    """The prompt's Remaining section: the issue's open items only, and the rule for the others."""
    items = done_when(body)
    if items is None:
        return ("A issue não tem uma linha `## Done when` no início de linha: `verify` recusará o PR com `ISSUE-NO-DONE-WHEN`. "
                "Não edite o corpo da issue; trabalhe pelo texto dela e diga isso no relatório — o dono conserta o corpo.")
    left = [i for i in items if i["state"] == "open"]
    if not left:
        return "Nada falta: todo item está marcado ou riscado (`done-unclosed`). Não implemente nada; relate e pare."
    t = tally(items)
    return ("checked is done — do not redo, do not re-verify unless the gate fails; struck is out — do not reopen.\n"
            f"({t['done']} done, {t['dropped']} dropped, {len(left)} left of {len(items)}; o ledger do PR lista os {len(items)}, na ordem da issue.)\n\n"
            + "".join(f"- [ ] {i['text']}\n" for i in left))


def seat_sub(text: str, seat: dict[str, str]) -> str:
    """`{KEY}` for every seat key — `N`, `WORKTREE` and each declared resource — becomes this agent's own value."""
    for key, value in seat.items():
        text = text.replace("{" + key + "}", value)
    return text


def seat_plan(repo: Repo, ns: list[int]) -> dict[str, dict[str, str]]:
    """A seat (one value per declared resource) for every issue of the batch: a worktree keeps the seat its
    stamp records — same tree, same simulator across --force and --respawn — a seat another worktree's
    stamp holds is not free, a pool that cannot seat every issue refuses the dispatch with the
    count, and seats are keyed by the full ref (owner/name#N) — two repos dispatching the same
    issue number never trade seats."""
    for name, values in repo.resources.items():
        if not (isinstance(name, str) and name.isupper() and isinstance(values, list) and values
                and all(isinstance(v, str) and v for v in values)):
            raise SystemExit(f'{repo.slug}: `resources` must be {{"NAME": ["value", ...]}} — '
                             f"an UPPERCASE name and a non-empty list of values; `{name}` is not")
        if len(set(values)) != len(values):
            raise SystemExit(f"{repo.slug}: `resources.{name}` repeats a value (DUPLICATE-SEAT) — "
                             "one entry is one seat")
    free = {name: list(values) for name, values in repo.resources.items()}
    seats: dict[str, dict[str, str]] = {}
    for line in repo.git(["worktree", "list", "--porcelain"]).splitlines():
        if not line.startswith("worktree "):
            continue
        stamp = stamp_of(Path(line[len("worktree "):]))
        res = stamp.get("resources")
        if not (isinstance(res, dict) and res):
            continue
        n = stamp.get("issue")
        for name, value in [(k, str(v)) for k, v in res.items()]:
            if value in free.get(name, []):
                free[name].remove(value)  # a seat another worktree's stamp holds is spoken for
        if n in ns:
            seats[key(repo, n)] = {k: str(v) for k, v in res.items()}  # re-dispatch: the tree keeps its own seat
    pending = [n for n in ns if key(repo, n) not in seats]
    for name in repo.resources:
        if len(pending) > len(free[name]):
            raise SystemExit(f"dispatch refused: {len(pending)} issue{'s' if len(pending) > 1 else ''}, "
                             f"{len(free[name])} {name} free — enlarge the pool in `.wave.json` `resources`, "
                             "dispatch fewer issues, or `wave cleanup` a worktree that no longer needs its seat")
    for n in pending:
        seats[key(repo, n)] = {name: values.pop(0) for name, values in free.items()}
    return seats


def render_prompt(repo: Repo, iss: dict, branch: str, sha: str, parallel: int, seat: dict[str, str] | None = None, budget: int | None = None) -> str:
    tpl = (TEMPLATES / "agent.md").read_text()
    n = iss["number"]
    gate = [seat_sub(g, {"N": str(n), "WORKTREE": str(repo.worktree(n)), **(seat or {})}) for g in repo.gate()]
    left = unresolved_seats(gate, seat)
    if left:
        raise SystemExit("prompt refused: the gate carries {" + ", {".join(left) + "} and no seat resolves it — "
                         "declare them under `resources` in `.wave.json` (one value per parallel agent) or fix the gate")
    fields = {
        "WAVE": str(Path(__file__).resolve()), "REMAINING": remaining(iss.get("body") or "").rstrip("\n"),
        "N": str(n), "TITLE": iss["title"], "URL": iss["html_url"], "REPO": repo.slug,
        "ROOT": str(repo.root), "WORKTREE": str(repo.worktree(n)), "BRANCH": branch,
        "BASE": repo.base, "SHA": sha, "DATE": datetime.now().strftime("%Y-%m-%d"),
        "GATE": "\n".join(gate), "GATE_ONE_LINE": " && ".join(gate),
        "PROTECTED": ", ".join(f"`{p}`" for p in repo.protected) or "(nenhum declarado em .wave.json / registro)",
        "CODEGRAPH_QUERY": codegraph_query(iss),
        # the single owner of the CodeGraph policy: the template keeps only the invariant tail
        "CODEGRAPH_NOTE": "o repo tem `.codegraph/`; comece por `codegraph explore \"...\"` antes de grep/Read"
                          if repo.has_codegraph()
                          else ("sem índice no repo, mas `codegraph` está no PATH: rode `codegraph init .` na worktree primeiro, depois comece por `codegraph explore \"...\"`"
                                if sh_ok(["which", "codegraph"])[0]
                                else "sem `codegraph` no host: comece por Grep/Read — nada aqui depende dele"),
        "ACCOUNT": f"conta gh `{repo.account}` (use `GH_TOKEN=$(gh auth token --user {repo.account})` nos comandos gh)" if repo.account else "conta gh ativa",
        "PROFILE": profile_prompt(repo.profile()),
        "SKILLS": skill_list(agent_skills(repo)),
        "PREPARED": prepared_note(iss.get("body") or ""),
        "PARALLEL": str(max(parallel - 1, 0)),
        "BUDGET": budget_note(budget, repo.worktree(n)),
        "PROVIDER": provider_note(repo),
        "PROGRESS": str(progress_file(repo, n)),
    }
    return fill_template(tpl, fields)


def fill_template(tpl: str, fields: dict[str, str]) -> str:
    """The one `{{KEY}}` substitution every prompt template goes through."""
    for k, v in fields.items():
        tpl = tpl.replace("{{" + k + "}}", v)
    return tpl


# ---------------------------------------------------------------- commands

def cmd_repos(default: Repo | None, a):
    reg = load_registry()
    if a.action == "list":
        print(json.dumps(reg, indent=2))
        return
    if a.action == "add":
        root = Path(a.path).expanduser().resolve()
        slug = a.slug or slug_of_url(sh(["git", "remote", "get-url", "origin"], cwd=root))
        entry = reg["repos"].setdefault(slug, {})
        entry["path"] = str(root)
        for k in ("account", "base", "worktree_prefix"):
            if getattr(a, k):
                entry[k] = getattr(a, k)
        if a.gate:
            entry["gate"] = a.gate
            entry["gate_explicit"] = True  # #113: the marker — only an explicit --gate overrides the repo's .wave.json
        if a.protected:
            entry["protected"] = a.protected
        save_registry(reg)
        print(f"registered {slug} -> {root}" + (f" (account {a.account})" if a.account else ""))
        return
    if a.action == "scan":
        added = 0
        also: dict[str, list[Path]] = {}
        for base in reg["search_paths"]:
            for d in sorted(Path(base).expanduser().glob("*")):
                if not (d / ".git").is_dir():
                    continue
                ok, url = sh_ok(["git", "remote", "get-url", "origin"], cwd=d)
                slug = slug_of_url(url) if ok else None
                if not slug:
                    continue
                entry = reg["repos"].get(slug)
                here = d.resolve()
                if entry is None or "path" not in entry or not Path(entry["path"]).exists():
                    # a new repo, or a registered one whose path is gone — the same repair Repo.get makes
                    if entry is None:
                        reg["repos"][slug] = {"path": str(here)}
                    else:
                        entry["path"] = str(here)
                    added += 1
                elif Path(entry["path"]).resolve() != here:
                    also.setdefault(slug, []).append(here)  # the registry wins; a second checkout is reported, not chosen
        save_registry(reg)
        for slug, paths in sorted(also.items()):
            print(f"{slug}: another checkout at {', '.join(map(str, paths))} — the registry keeps {reg['repos'][slug]['path']}")
        print(f"scanned {reg['search_paths']}: {added} new, {len(reg['repos'])} total")


def cmd_facts(default: Repo | None, a):
    repos = [Repo.get(s) for s in a.slugs] if a.slugs else [default] if default else []
    for r in repos:
        design = design_gate_facts(r)  # only a repo that declares `design_gate` carries the key (#179)
        print(json.dumps({"slug": r.slug, "root": str(r.root), "account": r.account or "(active)", "base": r.base,
                          "config_source": r.cfg_source, "gate": r.gate(), "gate_origin": r.gate_origin(), "gate_sources": dict(r.gate_sources()), "protected": r.protected, "codegraph": r.has_codegraph(),
                          "profile": r.profile(),
                          "worktree_example": str(r.worktree(1)), "handoffs": str(r.handoffs),
                          **({"design_gate": design} if design else {})}, indent=2))


def cmd_next(default: Repo | None, a):
    repo, epic = parse_ref(a.epic, default)
    nodes = tree(repo, epic)
    cands = candidates(nodes)
    ready = [c for c in cands if c["ready"]][: a.batch]
    if a.json:
        print(json.dumps({"ready": ready, "all": cands}, indent=2))
        return
    print(f"epic {key(repo, epic)} — {len(leaves(nodes))} leaf issues across {len({nd['repo'] for nd in nodes.values()})} repo(s), {len(cands)} open")
    for c in cands:
        print(f"  {c['key']:<40} {why(c):<36} {c['title'][:60]}")
    print(f"\nnext wave (batch {a.batch}): " + (" ".join(c["key"] for c in ready) if ready else "nothing ready"))


def epics_of(repo: Repo) -> list[dict]:
    """The repo's open epic roots: an open issue that has sub-issues or carries the `epic` label, minus
    every issue that is itself a sub-issue — only roots count. Every issue is fetched (`--state all`) so
    the open filter is enforced here, not assumed from the query: a closed epic can never slip in."""
    found = json.loads(repo.gh(["issue", "list", "-R", repo.slug, "--state", "all", "--limit", "500",
                                "--json", "number,title,labels,state"]))
    open_issues = [i for i in found if i["state"] == "open"]
    with ThreadPoolExecutor(max_workers=12) as pool:
        subs = list(pool.map(lambda i: repo.sub_issues(i["number"]), open_issues))
    child = {(slug_of_api(c["repository_url"]), int(c["number"])) for ss in subs for c in ss}
    return [iss for iss, ss in zip(open_issues, subs)
            if (ss or "epic" in {l["name"] for l in iss.get("labels", [])})
            and (repo.slug, iss["number"]) not in child]


def epic_stats(repo: Repo, iss: dict) -> dict:
    """One `wave epics` row: the epic's leaves and where they stand (the `candidates` states, summed),
    and the date of the newest `wave status --post` comment — the paper trail left on the epic."""
    nodes = tree(repo, iss["number"], read=True)
    cands = candidates(nodes)
    lvs = leaves(nodes)
    comments = repo.api(f"repos/{repo.slug}/issues/{iss['number']}/comments?per_page=100", paginate=True) or []
    last = max((c["created_at"] for c in comments if (c.get("body") or "").startswith("## wave status")), default=None)
    return {"epic": key(repo, iss["number"]), "repo": repo.slug, "number": iss["number"], "title": iss["title"],
            "leaves": len(lvs), "closed": sum(1 for nd in lvs if nd["issue"]["state"] == "closed"),
            "ready": sum(1 for c in cands if c["ready"]), "blocked": sum(1 for c in cands if c["state"] == "blocked"),
            "in_progress": sum(1 for c in cands if c["state"] == "in-progress"),
            "last_status": last, "command": f"/setwave:wave {key(repo, iss['number'])}"}


def cmd_epics(default: Repo | None, a):
    """`wave epics`: every open epic across the registry's repos (or --slug / --repo for one), readiest first."""
    if a.slug and getattr(a, "repo", None):
        raise SystemExit("give --slug or --repo, not both")
    if a.slug:
        found = [epic_stats(Repo.get(a.slug, True), iss) for iss in epics_of(Repo.get(a.slug, True))]
    elif getattr(a, "repo", None):
        r = Repo.from_cwd(a.repo)
        found = [epic_stats(r, iss) for iss in epics_of(r)]
    else:
        def scan(slug: str) -> tuple[list[dict], str | None]:
            try:  # one stale checkout or unreadable repo must not blind the whole overview: name it, move on
                r = Repo.get(slug, True)
                return [epic_stats(r, iss) for iss in epics_of(r)], None
            except SystemExit as e:
                why = str(e).strip().splitlines()[-1] if str(e).strip() else str(e)
                if why.startswith(f"{slug}: not cloned"):  # the message already names the slug; any other error keeps its own text
                    why = why.removeprefix(f"{slug}: ")
                return [], f"skip {slug}: {why}"
        slugs = sorted(load_registry()["repos"])
        got = []
        with ThreadPoolExecutor(max_workers=DATA_WORKERS) as pool:  # the repos' data is fetched in parallel (#167)
            got = list(pool.map(scan, slugs))
        for _rows, skip in got:  # every skip prints after the phase, in the slugs' alphabetical order
            if skip:
                print(skip, file=sys.stderr)
        found = [s for rows, _skip in got for s in rows]
    found.sort(key=lambda s: (-s["ready"], s["repo"], s["number"]))
    if a.json:
        print(json.dumps(found, indent=2))
        return
    if not found:
        print("no open epics — an epic is an open issue with sub-issues or the `epic` label; `wave plan` creates one")
        return
    print(f"{len(found)} open epic(s) across {len({s['repo'] for s in found})} repo(s), readiest first")
    for s in found:
        print(f"  {s['epic']}  {s['title']} — ready {s['ready']} · blocked {s['blocked']} · in progress {s['in_progress']}"
              f" · leaves {s['closed']}/{s['leaves']} closed · last status {s['last_status'] or 'never'}"
              f" — {s['command']}")


def flagged_budget(a) -> int | None:
    """`--budget`, validated: a positive token count or nothing — the `.wave.json` default may then speak.
    A nonsense flag must refuse here, not reach the prompt as a ceiling `stats` silently drops (#120)."""
    b = getattr(a, "budget", None)
    if b is not None and b <= 0:
        raise SystemExit(f"--budget must be a positive number of tokens — `{b}` is not")
    return b


def budget_of(a, repo: Repo) -> int | None:
    """The issue's token ceiling: `--budget` wins over the `budget` key of .wave.json. Both are validated
    positive on every path that renders or stamps them — dispatch and `wave prompt` alike (#120, round 2):
    a config of `-5` or `"lots"` refuses here, it never reaches `budget_note` as a ceiling."""
    b = flagged_budget(a)
    if b:
        return b
    raw = repo.cfg.get("budget")
    if raw is not None and (not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0):
        raise SystemExit(f"{repo.slug}: `budget` must be a positive number of tokens — `{raw}` is not")
    return raw


def zone_of(repo: Repo) -> int:
    """The smart zone (#121): `smart_zone` in .wave.json, validated exactly like `budget` — a positive
    number of tokens or nothing, DEFAULT_ZONE speaking when absent. A bad value refuses wherever
    budget's would: dispatch, before any worktree exists, and `wave prompt` too."""
    raw = repo.cfg.get("smart_zone")
    if raw is not None and (not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0):
        raise SystemExit(f"{repo.slug}: `smart_zone` must be a positive number of tokens — `{raw}` is not")
    return raw or DEFAULT_ZONE


def zone_or_none(repo: Repo) -> int | None:
    """zone_of without the refusal, for read-only prints (`stats`, `agents`): diagnostics never die
    on config, so an invalid value simply carries no zone clause."""
    raw = repo.cfg.get("smart_zone")
    if raw is None:
        return DEFAULT_ZONE
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None


def cmd_dispatch(default: Repo | None, a):
    targets = [parse_ref(r, default) for r in a.issues]
    if not a.dry_run and not a.force:
        class _D: batch = len(targets)
        try:
            cmd_doctor(default, _D())
        except SystemExit:
            raise SystemExit("dispatch refused: doctor found a hard failure (pass --force only if you have read it and disagree)")
        for repo, n in targets:
            bad = [t for t, ok, _ in premises_for(repo, n) if not ok]
            if bad:
                raise SystemExit(f"dispatch refused: {key(repo, n)} is not ready — {'; '.join(bad)}. `wave why {key(repo, n)}`")
    seats: dict[str, dict[str, str]] = {}
    impl: dict[str, dict | None] = {}
    for repo in {r for r, _ in targets}:
        left = unresolved_seats(repo.gate(), {k: "" for k in repo.resources})
        if left:
            raise SystemExit(f"dispatch refused: the gate of {repo.slug} carries "
                             f"{', '.join('{' + x + '}' for x in left)} and no seat resolves it — declare `resources` "
                             "in `.wave.json` (one value per parallel agent) or fix the gate")
        budget_of(a, repo)  # the flag and the config value validated before any worktree exists
        impl[repo.slug] = resolve_role(repo.cfg, "implementer", strict_auto=False)  # a named provider refuses here (#165)
        zone_of(repo)  # `smart_zone` validated the same way, the same moment (#121)
        repo.fetch()
        sync_provider(repo, a.dry_run)
        repo.handoffs.mkdir(exist_ok=True)
        seats.update(seat_plan(repo, [n for rr, n in targets if rr.slug == repo.slug]))
        if a.warm:  # archives downloaded once, here, so the worktrees' parallel builds only extract
            if not (repo.root / "Cargo.toml").exists():
                print(f"{repo.slug}: --warm: no Cargo.toml, nothing to fetch")
                continue
            if a.dry_run:
                print(f"{repo.slug}: --warm: would run `cargo fetch` in {repo.root}")
                continue
            ok, out = sh_ok(["cargo", "fetch"], cwd=repo.root) if shutil.which("cargo") else (False, "cargo is not on PATH")
            if not ok:
                raise SystemExit(f"dispatch refused: `cargo fetch` failed in {repo.root}, no worktree created:\n{out}")
            print(f"{repo.slug}: cargo fetch in {repo.root}: done")
    for repo, n in targets:
        iss = repo.issue(n)
        if not a.no_prepare and not a.dry_run and "## Handoff" not in (iss.get("body") or ""):
            try:
                iss, _, _ = prepare_issue(repo, n, comment_gaps=bool(repo.cfg.get("prepare_comments")))
                print(f"{key(repo, n)}: no `## Handoff` in the body — prepare wrote it")
            except SystemExit as e:  # the write is an upgrade, not a precondition: the prompt carries the same facts
                print(f"{key(repo, n)}: no `## Handoff` in the body and prepare could not write it "
                      f"({str(e).strip().splitlines()[-1] if str(e).strip() else e}) — dispatching anyway", file=sys.stderr)
        elif a.dry_run and not a.no_prepare and "## Handoff" not in (iss.get("body") or ""):
            print(f"{key(repo, n)}: dry run, nothing written; a real dispatch would run `wave prepare {n}` first")
        branch = branch_for(iss)
        wt = repo.worktree(n)
        sha = repo.origin_sha()
        resumes, respawns = 0, 0
        if not a.dry_run:
            if wt.exists():
                lv = liveness(repo, n, wt)  # --force over a live agent would put a second one in the same tree: say what this one looks like
                print(f"{key(repo, n)}: worktree exists at {wt}, keeping it ({lv['verdict']}, changed {lv['idle_min']} min ago)"
                      + (" — respawn with a new strategy" if a.respawn else ""))
                resumes, respawns = next_resume_counts(repo, wt, stamp_of(wt), a.respawn)  # a dispatch over a worktree is a resume, or a respawn when --respawn says this one returns with a new strategy; a commit since the last one is progress
                if resumes + respawns > RETRY_CEILING:
                    raise SystemExit(f"{key(repo, n)}: agent-exhausted: {resumes + respawns - 1} dispatches without a new commit "
                                     f"({resumes} resumes, {respawns} respawns; nothing changed for {lv['idle_min']} min) — "
                                     f"dispatch refused; `wave sweep <epic> --fix` comments the escalation, the owner decides")
            else:
                ok, out = repo.git_ok(["worktree", "add", "-q", "-b", branch, str(wt), f"origin/{repo.base}"])
                if not ok:
                    print(f"{key(repo, n)}: worktree add failed:\n{out}")
                    continue
                if sh_ok(["which", "codegraph"])[0]:
                    sh_ok(["codegraph", "init", "."], cwd=wt)
        path = repo.handoffs / f"{n}.md"
        addendum_src = a.addendum or (stamp_of(wt).get("addendum") if wt.exists() else None)
        addendum_file = Path(addendum_src).expanduser() if addendum_src else None
        if addendum_file and not addendum_file.is_file():
            raise SystemExit(f"dispatch refused: addendum {addendum_file} is not a file")
        addendum = addendum_file.read_text() if addendum_file else ""
        budget = budget_of(a, repo)  # --budget wins over the .wave.json default, both validated
        zone = zone_of(repo)  # the same validated default `dispatch` applies, like budget (#121)
        size = issue_size(iss.get("body") or "")
        path.write_text(render_prompt(repo, iss, branch, sha, len(targets), seats.get(key(repo, n)), budget=budget) + addendum)
        if not a.dry_run:  # the stamp `agents`, `doctor` and the retry ceiling read; a re-dispatch (--force) is a new agent, so a new stamp
            stamp = {"issue": n, "repo": repo.slug, "dispatched_at": now_iso(), "prompt": str(path),
                     "resumes": resumes, "respawns": respawns}
            if seats.get(key(repo, n)):
                stamp["resources"] = seats[key(repo, n)]
            if budget:
                stamp["budget"] = budget
            if impl.get(repo.slug):  # what `wave spawn` runs; none when auto found no CLI (the host spawns natively)
                stamp["provider"], stamp["model"] = impl[repo.slug]["name"], impl[repo.slug]["model"]
            if addendum_file:
                stamp["addendum"] = str(addendum_file)
            (wt / STAMP).write_text(json.dumps(stamp, indent=2) + "\n")
            totals = getattr(a, "stamp_totals", {"resumes": 0, "respawns": 0})  # logged for `wave stats`: the waves' escalation mix
            a.stamp_totals = {"resumes": totals["resumes"] + resumes, "respawns": totals["respawns"] + respawns}
            ok, excl = repo.git_ok(["rev-parse", "--git-path", "info/exclude"], cwd=wt)  # shared by every worktree
            excl_path = wt / excl.strip()  # an absolute path stays itself
            text = excl_path.read_text() if ok and excl_path.exists() else ""
            if ok:
                missing = [f"/{f}" for f in (STAMP, TOKENS) if f"/{f}" not in text.splitlines()]
                if missing:
                    excl_path.parent.mkdir(parents=True, exist_ok=True)
                    excl_path.write_text(text + ("\n" if text and not text.endswith("\n") else "") + "\n".join(missing) + "\n")
            note_wave(repo.slug, branch)  # the roster `agents --bars` counts (#148): extends while the wave is open, replaced once it has landed
        print(f"{key(repo, n)}: {branch} -> {wt}\n    prompt: {path}   (base origin/{repo.base} = {sha})")
        print(f"    gate: {' && '.join(repo.gate())} (from {repo.gate_origin()})")
        print(f"    {size_note(size, zone)}")
        if zone_estimate(size) > zone:  # a warning, never a refusal: the budget ceiling stays the only hard brake
            print(f"    ! context estimate ~{zone_estimate(size)} tokens is over the zone of {zone} — a crude "
                  f"estimate from the issue's text, not a live context window: split this issue before dispatching it")
    print("\nDispatch one Agent (general-purpose) per prompt file, all in ONE message, each named wave-<N> (N = its issue: the host renders its native progress rows for named agents only — anonymous spawns get none); prompt = file content verbatim.")
    print("Arm the stall watchdog in the background: `wave agents --watch --once` — it exits 1 with the worktree's line at the first stall (its ending is the notification; re-arm after handling). Plain `--watch` reports each new hit and never ends; re-run `wave agents --check` on a 15–20 min timer either way.")
    print(f"Seat progress without running anything: the statusline segment — `python3 {HERE}/wave.py agents --line --bars` chained after your statusLine (never replaces it); the exact snippet ships in statusline/README.md. `--bars` adds the wave bar, counted from the roster this command records.")


def cmd_prompt(default: Repo | None, a):
    repo, n = parse_ref(a.issue, default)
    repo.fetch()
    iss = repo.issue(n)
    budget = budget_of(a, repo)  # the same validated default `dispatch` applies (#120, round 2)
    zone_of(repo)  # `smart_zone` validated on the prompt path too, exactly like budget (#121)
    print(render_prompt(repo, iss, branch_for(iss), repo.origin_sha(), a.parallel, budget=budget))


def epic_prs(default: Repo | None, epic_ref: str) -> list[tuple[Repo, dict]]:
    repo, epic = parse_ref(epic_ref, default)
    nodes = tree(repo, epic)
    out = []
    for nd in leaves(nodes):
        r = Repo.get(nd["repo"])
        pr = pr_for_issue(r, nd["number"])
        if pr:
            out.append((r, pr))
    return out


def select_prs(default: Repo | None, refs: list[str], epic: str | None) -> list[tuple[Repo, dict]]:
    """Explicit PR refs win; --epic alone selects every open PR that closes one of the epic's leaves."""
    if epic and not refs:
        return epic_prs(default, epic)
    if refs:
        out = []
        for ref in refs:
            repo, n = parse_ref(ref, default)
            pr = next((p for p in repo.open_prs() if p["number"] == n), None)
            if pr:
                out.append((repo, pr))
            else:
                print(f"{key(repo, n)}: no open PR with that number")
        return out
    if default is None:
        raise SystemExit("give PR refs or --epic")
    return [(default, p) for p in default.open_prs()]


def pr_base(repo: Repo, pr: dict) -> str:
    """Every PR-scoped diff/log cuts against the PR's own base (#143): `baseRefName` from the same API
    payload that named the head, falling back to the repo base only when GitHub answers without it.
    The default branch is wrong for a PR whose base is an orphan branch (gh-pages vs main): no merge-base
    exists, so `origin/<default>...origin/<head>` fails where git is strict and reads a whole-tree diff
    (invented protected touches, invented version bumps) where it is not. Dispatch and resolve already
    did this; judge and verify now cut the same way."""
    return pr.get("baseRefName") or repo.base


def manifest_version_changes(repo: Repo, base: str, head: str) -> list[str]:
    """The added `"version"` lines the PR's diff carries in `.claude-plugin/*.json`, as `path: line` —
    the detail a non-Release refusal names. Only added lines count: a changed version is one change,
    and the `-` side of the same hunk is that change seen from behind."""
    out = []
    path = None
    diff = repo.git(["diff", f"origin/{base}...origin/{head}", "--", ".claude-plugin/*.json"])
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            path = line.split(" b/")[-1]
        elif path and line.startswith("+") and not line.startswith("+++") and VERSION_LINE.search(line):
            out.append(f"{path}: {line[1:].strip()}")
    return out


GREEN_BUCKETS = {"pass", "success", "skipping", "skipped", "neutral"}
FAIL_BUCKETS = {"fail", "failure", "error", "cancelled", "timed_out"}


def no_ci_reason(base: str = "<base>") -> str:
    """The one statement of what NO-CI means and what --no-ci acknowledges: verify's flag, both merge
    refusals, the --no-ci help and the GUARANTEES row derive from here, so they cannot drift apart (they
    had — a commit existed only to re-sync two copies)."""
    return (f"no check on the PR and no CI that could produce one (Actions disabled on the repo, or no workflow "
            f"in origin/{base}'s .github/workflows/): there is nothing to wait for — --no-ci acknowledges a green "
            f"`order --run-gate` chain_gate, the machine-verifiable evidence, or a fenced gate run pasted in the "
            f"PR body, an unverified paste")


def classify_checks(repo: Repo, checks_error: bool, checks: dict) -> tuple[str | None, dict]:
    """The one classifier for both consumers of a PR's checks: `verify_one` (which needs the per-check dict)
    and `ci_verdict` (which needs the verdict word). Returns (verdict, bad) — verdict PASS | FAILED | NO-CI |
    None (pending), bad the checks that are not green. A gh failure is (None, {}): never green, never NO-CI (#97).
    NO-CI is not pending: no check at all on a repo with no CI that could produce one (Actions off, or no
    workflow in origin/<base>) — waiting cannot change that."""
    if checks_error:
        return None, {}
    bad = {k: v for k, v in checks.items() if v.lower() not in GREEN_BUCKETS}
    if any(v.lower() in FAIL_BUCKETS for v in checks.values()):
        return "FAILED", bad
    if checks and not bad:
        return "PASS", {}
    if not checks and not repo.ci_expected():
        return "NO-CI", {}
    return None, bad


# ---------------------------------------------------------------- design gate hook (#179)
# ADR 0001, option A: the setdesign plugin owns the design checks and the contract
# (setdesign/docs/GATE-CONTRACT.md); setwave only calls it. The repo opts in with `design_gate` in `.wave.json`
# (the directory setdesign is installed in); without the field none of this runs. There is no design logic
# here: setwave hands over the issue, its labels, the changed paths and a tree of the PR head, then reads one
# JSON line and an exit code. It knows one label, because the owner's `interface` label is what makes the gate
# binding: only then is a gate that cannot answer (not installed, exit 127/2, no JSON) red.
DESIGN_LABEL = "interface"
DESIGN_SCRIPT = Path("scripts") / "design_gate.py"
DESIGN_GREEN = ("pass", "skipped")
DESIGN_TIMEOUT = 600


def design_gate_plugin(repo: Repo) -> tuple[Path | None, str | None]:
    """(directory, None) as `.wave.json` declares it, (None, None) when the repo declares none, and (None, why)
    when the declaration is not a path."""
    raw = repo.cfg.get("design_gate")
    if raw is None:
        return None, None
    if not isinstance(raw, str) or not raw.strip():
        return None, f"`design_gate` must be the directory setdesign is installed in — `{raw}` is not"
    return Path(raw).expanduser(), None


def design_gate_facts(repo: Repo) -> dict | None:
    """What `facts` says about the hook: absent when the repo declares none, else where it points and whether
    the plugin is really there — a declared but missing plugin is accused here, not on the first interface PR."""
    plugin, problem = design_gate_plugin(repo)
    if plugin is None and problem is None:
        return None
    if plugin is not None and not (plugin / DESIGN_SCRIPT).is_file():
        problem = f"plugin missing: {plugin / DESIGN_SCRIPT} does not exist — install setdesign there or fix `design_gate` in .wave.json"
    return {"plugin": str(plugin) if plugin else None, "present": problem is None, "problem": problem}


def design_gate_run(repo: Repo, n: int, labels: list[str], files: list[str], head: str) -> dict | None:
    """The gate's answer for PR head `head` of issue #n, or None when there is nothing to say. Without the
    `interface` label the call is advisory (a contract warning may come back, nothing can fail); with it the
    answer binds: `red` is true unless the gate said pass/skipped with exit 0."""
    plugin, problem = design_gate_plugin(repo)
    if plugin is None and problem is None:
        return None
    labeled = DESIGN_LABEL in {l.lower() for l in labels}
    script = plugin / DESIGN_SCRIPT if plugin else None

    def red(status: str, why: str, rc: int | None = None) -> dict:
        return {"status": status, "exit": rc, "triggered": True, "checks": [], "warnings": [], "error": why, "red": True}

    if problem or not script.is_file():
        if not labeled:
            return None
        return red("plugin_missing", problem or f"setdesign not found: {script} does not exist — install it there or fix `design_gate` in .wave.json")
    with tempfile.TemporaryDirectory(prefix="wave-design-") as tmp:
        tree = Path(tmp) / "tree"
        tree.mkdir()
        diff = Path(tmp) / "diff.txt"
        diff.write_text("".join(f + "\n" for f in files))
        arch = subprocess.run(["git", "archive", "--format=tar", f"origin/{head}"], cwd=repo.root, env=repo.env, capture_output=True)
        if arch.returncode != 0:
            return red("error", f"could not export origin/{head} for the gate: {arch.stderr.decode(errors='replace').strip()}") if labeled else None
        with tarfile.open(fileobj=io.BytesIO(arch.stdout)) as tf:
            tf.extractall(tree, filter="data") if hasattr(tarfile, "data_filter") else tf.extractall(tree)
        cmd = [sys.executable, str(script), "--issue", str(n), "--labels", ",".join(labels), "--diff", str(diff),
               "--target", str(tree), "--plugin", str(plugin)]
        try:
            p = subprocess.run(cmd, cwd=tree, env=repo.env, capture_output=True, text=True, timeout=DESIGN_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as e:
            return red("error", f"the design gate could not run: {e}") if labeled else None
    data = None
    lines = [l for l in p.stdout.splitlines() if l.strip()]
    try:
        data = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        pass
    if not isinstance(data, dict) or data.get("schema") != 1:
        if not labeled:
            return None
        tail = " ".join((p.stdout + p.stderr).split())[-300:]
        return red("error", f"the design gate gave no schema-1 JSON line (exit {p.returncode}): {tail or 'no output'}", p.returncode)
    out = {"status": str(data.get("status", "error")), "exit": p.returncode, "triggered": bool(data.get("triggered")),
           "checks": [c for c in data.get("checks", []) if isinstance(c, dict)],
           "warnings": [w for w in data.get("warnings", []) if isinstance(w, str)], "red": False}
    if data.get("error"):
        out["error"] = str(data["error"])
    if labeled:
        out["red"] = p.returncode != 0 or out["status"] not in DESIGN_GREEN
        append_log({"at": now_iso(), "cmd": "design-gate", "repo": repo.slug, "issue": n, "head": head, "status": out["status"],
                    "exit": p.returncode, "checks": [{k: c.get(k) for k in ("name", "exit", "evidence")} for c in out["checks"]],
                    **({"error": out["error"]} if out.get("error") else {})})
    elif not out["warnings"]:
        return None
    return out


def design_gate_flags(r: dict) -> list[str]:
    """The `verify` flags of a result's design gate: DESIGN-GATE for a red answer (the failing checks with
    their evidence), DESIGN-WARN for contract warnings. Empty when the gate never spoke."""
    d = r.get("design_gate")
    if not d:
        return []
    flags = []
    if d["red"]:
        bad = [f"{c.get('name')}: {c.get('evidence') or 'exit ' + str(c.get('exit'))}" for c in d["checks"] if c.get("exit") not in (0, None)]
        flags.append(f"DESIGN-GATE[{d['status']}{'; ' + d['error'] if d.get('error') else ''}{'; ' + ' | '.join(bad) if bad else ''}]")
    flags += [f"DESIGN-WARN[{w}]" for w in d["warnings"]]
    return flags


def verify_one(repo: Repo, pr: dict, epic_nodes: dict | None = None) -> dict:
    head = pr["headRefName"]
    base = pr_base(repo, pr)  # the PR's own base for every scan below (#143); never the default branch
    # the fetch starts first, and the gh reads that do not need it run while it downloads (#167): every
    # future is collected exactly where the serial read sat, so a failure surfaces in the same order as
    # before — the fetch first, then the diffs, then the gh reads
    with ThreadPoolExecutor(max_workers=4) as pool:
        fetching = pool.submit(repo.git, ["fetch", "-q", "origin", head])
        body = pr.get("body") or ""
        n_issue = next((int(num) for _, num in CLOSES.findall(body)), None)
        checks_f = pool.submit(repo.pr_checks, pr["number"])
        subs_f = pool.submit(repo.sub_issues, n_issue) if n_issue else None
        bl_f = pool.submit(repo.blocked_by, n_issue) if n_issue else None
        fetching.result()
        commits = repo.git(["log", "--format=%B", f"origin/{base}..origin/{head}"])
        attribution = bool(ATTRIBUTION.search(body + commits))
        touched = []
        if repo.protected:
            diff = repo.git(["diff", "--name-only", f"origin/{base}...origin/{head}", "--"] + repo.protected)
            touched = [l for l in diff.splitlines() if l.strip()]
        # the version bump belongs to the owner's release ritual (a PR titled `Release ...`, as #49 was): any
        # other PR that moves the manifest version line is refused, however correct the number it carries
        version_bumps = [] if (pr.get("title") or "").startswith("Release") else manifest_version_changes(repo, base, head)
        checks = checks_f.result()
        checks_error = checks is None
        if checks_error:
            checks = {}
        ci_word, bad = classify_checks(repo, checks_error, checks)
        no_ci = ci_word == "NO-CI"
        # sibling issues that cite a file this PR touched: the next wave inherits this change
        touched_files = repo.git(["diff", "--name-only", f"origin/{base}...origin/{head}"]).split()
        siblings = []
        for nd in (epic_nodes or {}).values():
            iss = nd["issue"]
            if nd["children"] or iss["state"] != "open" or (n_issue and nd["number"] == n_issue and nd["repo"] == repo.slug):
                continue
            cited = [f for f in touched_files if f in (iss.get("body") or "")]
            if cited:
                siblings.append({"issue": nd["key"], "files": cited})
        contradictions = []
        m_branch = re.search(r"/(\d+)-", head)
        if n_issue and m_branch and int(m_branch.group(1)) != n_issue:
            contradictions.append(f"branch says #{m_branch.group(1)}, body closes #{n_issue}")
        if n_issue:
            if subs_f.result():
                contradictions.append(f"#{n_issue} is a parent, not a leaf: a PR must close a leaf")
            open_bl = [b for b in bl_f.result() if b["state"] == "open"]
            if open_bl:
                contradictions.append(f"#{n_issue} still blocked by " + ", ".join(f"#{b['number']}" for b in open_bl) + ": merging it would break the dependency order")
    # GitHub closes every ref a closing keyword names in the body *or in any commit message* once the PR merges
    log = repo.git(["log", "--format=%h%x1f%B%x1e", f"origin/{base}..origin/{head}"])
    texts = [("body", body)] + [("commit " + h, msg) for h, _, msg in (c.strip().partition("\x1f") for c in log.split("\x1e")) if h]
    refs = [(where, m.group(0), m.group(1) or repo.slug, int(m.group(2))) for where, t in texts for m in CLOSES.finditer(t)]
    own = n_issue or (int(m_branch.group(1)) if m_branch else None) or next((n for _, _, s, n in refs if s == repo.slug), None)
    closes_other = [{"where": where, "text": text} for where, text, s, n in refs if (s, n) != (repo.slug, own)]
    closes_only_in_commit = own if not n_issue and any((s, n) == (repo.slug, own) for _, _, s, n in refs) else None
    # the Done-when ledger: what the PR declares done, against the issue it closes (or its branch names)
    ledger = None
    issue_labels: list[str] = []
    if own:
        try:
            own_issue = repo.issue(own)
            issue_body = own_issue.get("body") or ""
            issue_labels = [l["name"] for l in own_issue.get("labels", [])]
        except SystemExit as e:
            ledger = {"flag": "LEDGER-MISMATCH", "detail": f"cannot read #{own} to compare with: {str(e).strip().splitlines()[-1]}"}
        else:
            hit = ledger_check(body, issue_body)
            ledger = {"flag": hit[0], "detail": hit[1]} if hit else None
    hit = simplify_check(body)  # every PR carries what /simplify found, or says it was skipped (#181)
    simplify = {"flag": hit[0], "detail": hit[1]} if hit else None
    wt = repo.worktree(n_issue) if n_issue else None
    wt_state = None
    if wt and wt.exists():
        dirty = bool(repo.git(["status", "--porcelain"], cwd=wt).strip())
        ok, unpushed = repo.git_ok(["log", "--oneline", "@{u}.."], cwd=wt)
        wt_state = {"dirty": dirty, "unpushed": bool(unpushed.strip()) if ok else None}
    design = design_gate_run(repo, own, issue_labels, touched_files, head) if own else None  # None: no hook, nothing to say (#179)
    ok = (not attribution and not touched and not bad and pr.get("mergeable") != "CONFLICTING" and not contradictions
          and not (wt_state and (wt_state["dirty"] or wt_state["unpushed"])) and not closes_other and not closes_only_in_commit
          and not ledger and not simplify and not version_bumps and not checks_error and not (design and design["red"]))
    return {**{"repo": repo.slug, "pr": pr["number"], "issue": n_issue, "head": head, "attribution": attribution,
            "protected_touched": touched, "checks_not_green": bad, "checks_error": checks_error, "no_ci": no_ci,
            "ok_beyond_ci": ok,
            "mergeable": pr.get("mergeable"),
            "worktree": wt_state, "notify_issues": siblings, "contradictions": contradictions,
            "closes_other": closes_other, "closes_only_in_commit": closes_only_in_commit, "ledger": ledger, "simplify": simplify,
            "version_bumps": version_bumps, "ledger_issue": own, "ok": ok and not no_ci},
            **({"design_gate": design} if design else {})}


VERDICTS = ("pass", "fail", "concerns")
# #135, the evidence gate: the kinds of proof a finding may cite, and the only two a blocking finding
# may stand on — `executed` (the judge ran the failing command) and `verified` (the judge read the
# fault directly in the diff or the repo). `inferred` and `proposed` are for nits.
EVIDENCE_KINDS = ("executed", "verified", "inferred", "proposed")
BLOCKING_EVIDENCE = ("verified", "executed")


def bad_ref(where: str, i: int, f) -> str | None:
    """The typed refusal for one finding-shaped entry: a path and a 1-based line, or the first reason it is not."""
    if not isinstance(f, dict) or not isinstance(f.get("file"), str) or not f["file"]:
        return f"{where}[{i}].file must be a path"
    if not isinstance(f.get("line"), int) or isinstance(f.get("line"), bool) or f["line"] < 1:
        return f"{where}[{i}].line must be a 1-based line"
    return None


def recheck_justifies_empty(v) -> bool:
    """#156: a round `concerns` may name no finding at all — a previous nit is never reopened, so when the
    delta fixed the blocking finding while an earlier nit stands, `findings: []` plus the standing `not
    fixed` in `recheck` is the honest verdict, and the recheck entry is the finding it refuses to restate."""
    rc = v.get("recheck")
    return isinstance(rc, list) and any(isinstance(r, dict) and r.get("status") == "not fixed" for r in rc)


def verdict_problems(v) -> list[str]:
    """What disqualifies `v` as a judge verdict: the enum, a full 40-hex sha, findings that cite file and a 1-based
    line, an `evidence` kind inside the enum and a `quote` that is a quoted line when present; a `fail` must name at
    least one finding, and a `concerns` too — except a round's empty one a `not fixed` in `recheck` justifies (#156).
    A `recheck` present in any verdict is format-checked here; whether a round
    verdict must carry one is `round_problems`, judged after staleness. Extra keys are tolerated. Whether a
    blocking finding's evidence is good enough is not a schema question — that is `judge_check`'s gate."""
    if not isinstance(v, dict):
        return ["the verdict is not a JSON object"]
    bad = []
    if v.get("verdict") not in VERDICTS:
        bad.append(f"verdict must be one of {'|'.join(VERDICTS)}")
    if not isinstance(v.get("head_sha"), str) or not re.fullmatch(r"[0-9a-f]{40}", v["head_sha"]):
        bad.append("head_sha must be the full 40-hex sha the patch was judged at")
    ps = v.get("patch_sha")
    if ps is not None and (not isinstance(ps, str) or not re.fullmatch(r"[0-9a-f]{64}", ps)):
        bad.append("patch_sha must be the full 64-hex sha256 of the patch that was judged")
    if v.get("reality") not in REALITY_GRADES:
        bad.append("reality must echo the mechanical fake-done scan's grade: clean|MAJOR|BLOCKER")
    fs = v.get("findings")
    if not isinstance(fs, list):
        bad.append("findings must be a list")
    else:
        for i, f in enumerate(fs):
            ref = bad_ref("findings", i, f)
            if ref:
                bad.append(ref)
            elif not isinstance(f.get("note"), str) or not f["note"]:
                bad.append(f"findings[{i}].note must say what is wrong")
            elif f.get("severity") not in ("blocking", "nit"):
                bad.append(f"findings[{i}].severity must be blocking|nit")
            elif "evidence" in f and f.get("evidence") not in EVIDENCE_KINDS:
                bad.append(f"findings[{i}].evidence must be one of {'|'.join(EVIDENCE_KINDS)}")
            elif "quote" in f and (not isinstance(f.get("quote"), str) or not f["quote"]):
                bad.append(f"findings[{i}].quote must be the excerpt of the file the finding cites")
            elif "scope" in f and not isinstance(f.get("scope"), bool):
                bad.append(f"findings[{i}].scope must be a boolean when present")
        if v.get("verdict") in ("fail", "concerns") and not fs \
                and not (v.get("verdict") == "concerns" and recheck_justifies_empty(v)):
            bad.append(f"a {v.get('verdict')} names at least one finding")
    rc = v.get("recheck")
    if rc is not None:
        if not isinstance(rc, list):
            bad.append("a round verdict answers every previous finding in `recheck`, a list of {file, line, status}")
        else:
            for i, r in enumerate(rc):
                ref = bad_ref("recheck", i, r)
                if ref:
                    bad.append(ref)
                elif r.get("status") not in ("fixed", "not fixed"):
                    bad.append(f"recheck[{i}].status must be fixed|not fixed")
    return bad


def round_problems(v) -> list[str]:
    """The round contract, judged after staleness: a round verdict names the findings it was asked to re-check
    (`previous`) and its `recheck` answers every one of them, file and line each — a short list is named.
    `v` is a schema-valid dict by the time this runs (`judge_check` runs `verdict_problems` first)."""
    prev = v.get("previous")
    bad = []
    if not isinstance(prev, list) or not prev:
        return ["a round verdict carries `previous`, the findings it was asked to re-check, and answers each in `recheck`"]
    for i, f in enumerate(prev):
        if not isinstance(f, dict) or not isinstance(f.get("file"), str) or not f["file"] \
                or not isinstance(f.get("line"), int) or isinstance(f.get("line"), bool) or f["line"] < 1:
            bad.append(f"previous[{i}] must be a finding (file, 1-based line)")
    rc = v.get("recheck")
    answered = [(r.get("file"), r.get("line")) for r in rc if isinstance(r, dict)] if isinstance(rc, list) else []
    for f in prev:
        if isinstance(f, dict) and isinstance(f.get("file"), str) and isinstance(f.get("line"), int) \
                and (f["file"], f["line"]) not in answered:
            bad.append(f"recheck does not answer previous finding {f['file']}:{f['line']}")
    return bad


def judge_patch_problems(repo: Repo, n: int, round_: bool, v: dict) -> str | None:
    """#108: the verdict certifies a diff, not just a head — the anchor chain is the patch sha, recorded
    at judge time twice: `wave judge` writes it in the sidecar (`judge-<PR>.patch.sha`, head + patch_sha)
    at cut time, and the verdict may carry the same `patch_sha`. A refusal when the patch on disk is not
    the diff the verdict certified — the sidecar head differing from the verdict's head is exactly the
    stale-patch hole a push used to slip through."""
    patch = repo.handoffs / (f"judge-{n}.delta.patch" if round_ else f"judge-{n}.patch")
    digest = hashlib.sha256(patch.read_bytes()).hexdigest() if patch.exists() else None
    if v.get("patch_sha") is not None and v["patch_sha"] != digest:
        return (f"{patch.name} on disk is not the patch this verdict judged (its patch_sha names another diff)"
                + (" — the patch is gone" if digest is None else "")
                + ": re-cut with `wave judge` and judge again")
    side = Path(f"{patch}.sha")
    if not side.exists():
        return None  # no cut recorded: nothing to compare against, the head sha still guards the verdict
    try:
        anchor = json.loads(side.read_text())
    except (OSError, json.JSONDecodeError):
        anchor = None
    if not isinstance(anchor, dict) or digest is None:
        return f"the cut anchor {side.name} is unreadable or its patch is gone: re-cut with `wave judge` and judge again"
    if anchor.get("patch_sha") != digest:
        return f"{patch.name} on disk is not the patch the last cut wrote: re-cut with `wave judge` and judge again"
    if anchor.get("head") != v["head_sha"]:
        return (f"the patch on disk was cut at {str(anchor.get('head'))[:7]}, the verdict certifies {v['head_sha'][:7]}"
                f" — the judge never read that head's diff: re-cut with `wave judge` and judge again")
    return None


def _read_anchor(side: Path) -> dict | None:
    """The cut anchor (`<patch>.sha`) if it is a readable JSON object, else None."""
    try:
        a = json.loads(side.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return a if isinstance(a, dict) else None


def verdict_is_round(repo: Repo, n: int, v: dict) -> bool:
    """#145, ADR (a) — a verdict is a round verdict by provenance, not by a schema field or the command's
    flag: its `patch_sha` is the one the delta sidecar anchor recorded (`judge-<PR>.delta.patch.sha`) and
    the anchor's head is the verdict's `head_sha`. That is exactly what the official round flow produces
    (templates/judge-round.md tells the judge to copy the delta's sha), so whole-mode `wave judge` — and
    `verify`, `order`, `merge`, which re-run `judge_check` without `--since` — validate the delta it
    certified instead of refusing it against the whole patch."""
    a = _read_anchor(repo.handoffs / f"judge-{n}.delta.patch.sha")
    return bool(a and v.get("patch_sha") == a.get("patch_sha") and v.get("head_sha") == a.get("head"))


REALITY_GRADES = ("clean", "MAJOR", "BLOCKER")

# #134, the reality gate: a mechanical fake-done scan, ported from claud-framework
# `backend/superframework/audit/reality_gate.py` (stdlib regex, zero network; there it is
# `gate_realidade`, fourteen prohibitions — the six false-completion classes a diff can carry are
# kept here, named in the table below). Every regex is written split ("lo" "rem") so this table
# never trips the gate on the very diff that ships it. A match in what the PR delivers (added
# lines + the PR body) is BLOCKER; a match only in pre-existing context lines is MAJOR and never
# refuses — it rides the judge prompt as context.
REALITY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lorem_ipsum", re.compile(r"(?i)lor" r"em ipsum|\blor" r"em\b")),
    ("todo_fixme", re.compile(r"(?i)\b(TOD" r"O|FIXM" r"E)\b")),
    ("placeholder_text", re.compile(r"(?i)\bplace" r"holder\b|preench[ae]r? aqui|\[inse" r"rir|insira (aqui|seu)")),
    ("invented_number", re.compile(r"(?i)\bXX%|\bXXX\b|\[value\]|\[number\]|\[price\]|invented " r"number")),
    ("simulated_integration",
     re.compile(r"(?i)simulated integrat" r"ion|integraç(ão|ao) simulada|simula(ção|cao) de integraç")),
    ("truncation",
     re.compile(r"(?i)rest of (the )?code|resto d[oa] c[oó]digo|//\s*\.\.\.|\(\.\.\.\)|etc\.? etc\.?|and so " r"on")),
)


def reality_scan(text: str, definitive: bool) -> list[dict]:
    """One finding per pattern class whose regex matches `text`: BLOCKER when the text is definitive
    delivery, MAJOR when it is a preview."""
    found = []
    for name, rx in REALITY_PATTERNS:
        m = rx.search(text)
        if m:
            found.append({"pattern": name, "match": m.group(0),
                          "severity": "BLOCKER" if definitive else "MAJOR"})
    return found


def _added_lines(patch: str) -> str:
    return "\n".join(l[1:] for l in patch.splitlines() if l.startswith("+") and not l.startswith("+++"))


def _context_lines(patch: str) -> str:
    return "\n".join(l[1:] for l in patch.splitlines() if l.startswith(" "))


CHECKLIST = re.compile(r"(?m)^- \[[ x]\] ")

def _deliverable_body(body: str) -> str:
    """The PR body minus its echoed Done-when ledger: every wave PR must carry its issue's checklist
    verbatim inside the `## Done when` section (the kernel refuses a ledger that differs), and that
    checklist names the pattern classes — it is the contract, not the delivered content. The
    exclusion is exactly congruent with what `done_when` pins: the first `## Done when` section,
    ended by a heading of any level (`HEADING`, `^#{1,6} `); a later `## Done when` heading starts
    no second exclusion. A checkbox line anywhere else is unpinned prose — a claim the body makes
    about the work — and is scanned like the rest of the body."""
    out, in_ledger, seen = [], False, False
    for l in body.splitlines():
        if HEADING.match(l):
            in_ledger = not seen and DONE_WHEN.match(l) is not None
            seen = seen or in_ledger
        elif in_ledger and CHECKLIST.match(l):
            continue
        out.append(l)
    return "\n".join(out)


def _header_paths(patch: str) -> str:
    """The destination paths the diff headers name (`+++ b/…`, `rename to …`, `copy to …`): a
    fake-done marker can live in a path the PR creates, and `_added_lines` never sees header
    lines. Source paths (`---`, `rename from`, `copy from`, the a-side of `diff --git`) are the
    pre-existing name, not what the PR delivers; `+++ /dev/null` names no file."""
    out = []
    for l in patch.splitlines():
        if l.startswith("+++ ") and l[4:] != "/dev/null":
            p = l[4:].split("\t")[0]
        elif l.startswith("rename to "):
            p = l[len("rename to "):]
        elif l.startswith("copy to "):
            p = l[len("copy to "):]
        else:
            continue
        p = p.strip('"')
        if p.startswith("b/"):
            p = p[2:]
        out.append(p)
    return "\n".join(out)


def judge_reality(patch: str, body: str = "") -> dict:
    """The mechanical grade of a cut patch (+ the PR body): what the PR delivers is the added lines,
    the destination paths the diff headers name, and the body — a match in any of them is BLOCKER;
    pre-existing context lines are preview — MAJOR, never a refusal, context for the judge. A
    removed marker or a source-path rename is a fix, never a match."""
    delivery = "\n".join((_added_lines(patch), _header_paths(patch), body))
    blockers = reality_scan(delivery, True)
    seen = {b["pattern"] for b in blockers}
    majors = [m for m in reality_scan(_context_lines(patch), False) if m["pattern"] not in seen]
    grade = "BLOCKER" if blockers else ("MAJOR" if majors else "clean")
    return {"grade": grade, "blockers": blockers, "majors": majors}


def reality_note(reality: dict) -> str:
    """One line for the output and the prompt: the grade and every match behind it."""
    hits = "; ".join(f"{f['pattern']} ({f['match']!r})" for f in reality["blockers"] + reality["majors"])
    return reality["grade"] + (f" — {hits}" if hits else "")


def _normalize_ws(text: str) -> str:
    """#139: the whole normalization whitelist, in one line — every run of whitespace (spaces, tabs,
    newlines, at the ends too) collapses to a single space. Nothing else is normalized: case,
    punctuation and the words themselves are compared exactly, never folded."""
    return " ".join(text.split())


def quote_problems(repo: Repo, findings: list, head: str) -> list[str]:
    """#139, the quote half of the evidence gate: the `quote` a blocking finding cites must appear in the
    cited file at the verdict's head, as a substring after the `_normalize_ws` whitelist (read-only
    `git show head:file` from the repo the verdict certifies — never the working tree, re-read at every
    check, never cached). Divergent, or a file the head does not have, is one problem per finding, refused
    JUDGE-EVIDENCE ("quote not found in the cited file"), never demoted. Presence only — how close the
    match sits to the cited line is the judge's contract, not a mechanical one ("na linha ou perto dela"):
    the tamper-evident half is that the excerpt exists in the file, not where. Nits are never grounded
    (#139 out of scope); they ride to the owner as written."""
    bad = []
    for f in findings:
        if f["severity"] != "blocking" or not f.get("quote"):
            continue
        ok, content = repo.git_ok(["show", f"{head}:{f['file']}"])
        if ok and _normalize_ws(f["quote"]) in _normalize_ws(content):
            continue
        why = "the cited file is not in the verdict's head" if not ok else "quote not found in the cited file"
        bad.append(f"{f['file']}:{f['line']} ({why})")
    return bad


def judge_check(repo: Repo, n: int, head_sha: str, round_: bool = False, body: str = "") -> dict:
    """The judge's verdict for PR `n`, re-validated by the kernel: `flag` is None only when a schema-valid verdict
    says `pass` at exactly `head_sha` with a certified, fake-done-free patch; anything else is one of the six
    JUDGE refusals (merge never trusts the file, the plan, or this command's earlier answer — the sha is re-checked
    where the merge happens)."""
    path = repo.handoffs / f"judge-{n}.json"
    if not path.exists():
        return {"flag": "JUDGE-MISSING", "detail": f"no verdict at {path}: `wave judge` writes the patch, the plugin's judge agent writes the verdict"}
    try:
        v = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return {"flag": "JUDGE-MISSING", "detail": f"{path.name} is not a readable verdict ({e})"}
    bad = verdict_problems(v)
    if bad:
        return {"flag": "JUDGE-MISSING", "detail": f"{path.name}: " + "; ".join(bad)}
    # #135, the evidence gate: a blocking finding without cited evidence is the judge's opinion, not a fact the
    # merge can stand on. The refusal (JUDGE-EVIDENCE) sends the verdict back for a re-judge with the reason —
    # never a silent demotion: demoting would smuggle the unproven opinion into the verdict as a nit, hiding it
    # from the exact decision (merge or not) it was written to inform. Nits never need evidence, never block.
    unevidenced = [f for f in v["findings"] if f["severity"] == "blocking"
                   and (f.get("evidence") not in BLOCKING_EVIDENCE
                        or not isinstance(f.get("quote"), str) or not f["quote"])]
    if unevidenced:
        where = "; ".join(f"{f['file']}:{f['line']} (evidence {f.get('evidence') or 'none'}, quote "
                          f"{'present' if isinstance(f.get('quote'), str) and f['quote'] else 'none'})"
                          for f in unevidenced[:3])
        return {"flag": "JUDGE-EVIDENCE",
                "detail": (f"blocking finding without evidence: {where} — a blocking claim carries `evidence` "
                           "`verified` or `executed` and the `quote` (file:line + the excerpt) it stands on; "
                           "refused, never demoted: judge again with the evidence in hand"),
                "verdict": v["verdict"], "head_sha": v["head_sha"], "findings": v["findings"]}
    # #139: the quote is the tamper-evident half of the gate — a blocking finding whose quote is not found
    # in the cited file at the verdict's head (or whose file the head does not have) is refused exactly like
    # an unevidenced one, so an invented excerpt is mechanically indistinguishable from none at all
    ungrounded = quote_problems(repo, v["findings"], v["head_sha"])
    if ungrounded:
        return {"flag": "JUDGE-EVIDENCE",
                "detail": (f"blocking finding whose quote does not ground: {'; '.join(ungrounded)} — the `quote` "
                           "must appear in the cited file at the verdict's head (read read-only; runs of whitespace "
                           "are normalized, case and punctuation are not): quote not found in the cited file — "
                           "refused, never demoted: judge again with the evidence in hand"),
                "verdict": v["verdict"], "head_sha": v["head_sha"], "findings": v["findings"]}
    blocking = [f for f in v["findings"] if f["severity"] == "blocking"]
    if v["verdict"] == "fail" or blocking:
        where = "; ".join(f"{f['file']}:{f['line']} {f['note']}" for f in (blocking or v["findings"])[:3])
        return {"flag": "JUDGE-FAIL", "detail": f"verdict {v['verdict']}: {where}",
                "verdict": v["verdict"], "head_sha": v["head_sha"], "findings": v["findings"]}
    if v["head_sha"] != head_sha:
        return {"flag": "JUDGE-STALE", "detail": f"the verdict is for {v['head_sha'][:7]}, the head is {head_sha[:7]}: a push invalidates it, judge again",
                "verdict": "pass", "head_sha": v["head_sha"], "findings": []}
    round_ = round_ or verdict_is_round(repo, n, v)  # #145: the flag says what was asked; the provenance says what was judged
    patch_bad = judge_patch_problems(repo, n, round_, v)
    if patch_bad:
        return {"flag": "JUDGE-PATCH-STALE", "detail": patch_bad,
                "verdict": "pass", "head_sha": v["head_sha"], "findings": []}
    # #134: the kernel re-runs the mechanical scan itself, on exactly the patch the verdict certified
    # (which is why this sits after the patch-anchor check) at the same scope `wave judge` graded —
    # patch + PR body (`body`, checklist lines excluded) — so the grade cannot differ between the
    # two moments; the refusal never depends on what the verdict echoed in `reality`
    certified = repo.handoffs / (f"judge-{n}.delta.patch" if round_ else f"judge-{n}.patch")
    if certified.exists():
        reality = judge_reality(certified.read_text(), _deliverable_body(body))
        if reality["grade"] == "BLOCKER":
            return {"flag": "JUDGE-REALITY-BLOCKER",
                    "detail": (f"the mechanical fake-done scan of {certified.name} is BLOCKER: "
                               + "; ".join(f"{f['pattern']} ({f['match']!r})" for f in reality["blockers"])
                               + " — the diff carries fake-done markers: fix it and judge again"),
                    "verdict": "pass", "head_sha": v["head_sha"], "findings": []}
    if round_:
        gaps = round_problems(v)
        if gaps:
            return {"flag": "JUDGE-MISSING", "detail": f"{path.name}: " + "; ".join(gaps)}
    nits = sum(1 for f in v["findings"] if f["severity"] == "nit")
    # a concern the implementing agent cannot resolve (an item outside the Done when) is the owner's call,
    # never a fix round (#119): scope-only when the verdict carries findings and every one of them is scope
    scope_only = v["verdict"] == "concerns" and bool(v["findings"]) and all(f.get("scope") is True for f in v["findings"])
    if v["verdict"] == "pass":
        detail = f"pass at {head_sha[:7]}"
    elif not v["findings"]:  # #156: a previous nit stands, and a previous nit is never reopened
        detail = (f"concerns at {head_sha[:7]}: no new finding — a previous nit stands (recheck: not fixed), "
                  f"the owner reads it in {path.name}")
    else:
        detail = f"concerns at {head_sha[:7]}: {nits} nit(s) only, not blocking — the owner reads them in {path.name}"
    return {"flag": None, "detail": detail, "verdict": v["verdict"], "head_sha": head_sha, "findings": v["findings"],
            "nits": nits, "scope_only": scope_only}


JUDGE_TOOLS = "Read, Grep, Glob, Write"  # the one place the judge's tool surface is named in code (agents/judge.md carries it to the host)
MAX_JUDGE_ROUNDS = 3  # autonomous fix-until-clean round cap: stop at 3 and report unresolved blockers, never claim done


def judge_rounds_path(repo: Repo, n: int) -> Path:
    return repo.handoffs / f"judge-{n}.rounds.json"


def read_judge_rounds(repo: Repo, n: int) -> dict:
    path = judge_rounds_path(repo, n)
    if path.exists():
        try:
            d = json.loads(path.read_text())
            if isinstance(d, dict) and isinstance(d.get("heads"), list):
                return {"round": int(d.get("round") or len(d["heads"])),
                        "max_rounds": int(d.get("max_rounds") or MAX_JUDGE_ROUNDS),
                        "heads": [h for h in d["heads"] if isinstance(h, str)]}
        except (OSError, json.JSONDecodeError, ValueError, TypeError):
            pass
    return {"round": 0, "max_rounds": MAX_JUDGE_ROUNDS, "heads": []}


def plan_judge_round(repo: Repo, n: int, sha: str, since: bool, prev_sha: str | None = None,
                     max_rounds: int = MAX_JUDGE_ROUNDS, keep_round: bool = False) -> dict:
    """Compute the next round state without mutating disk. Idempotent on an already-recorded head; a --since round
    whose prev_sha is not in the recorded heads starts a fresh cycle at round 1 -> 2; past max_rounds refuses."""
    heads = list(read_judge_rounds(repo, n)["heads"])
    if since:
        if sha in heads:
            return {"capped": False, "round": heads.index(sha) + 1,
                    "state": {"round": len(heads), "max_rounds": max_rounds, "heads": heads}}
        if not prev_sha or prev_sha not in heads:
            heads = [prev_sha] if prev_sha else []
        prev_round = len(heads) or 1
        next_round = prev_round + 1
        if next_round > max_rounds:
            return {"capped": True, "round": prev_round,
                    "state": {"round": prev_round, "max_rounds": max_rounds, "heads": heads}}
        new_heads = heads + [sha]
        return {"capped": False, "round": next_round,
                "state": {"round": next_round, "max_rounds": max_rounds, "heads": new_heads}}
    if sha in heads and keep_round:
        return {"capped": False, "round": len(heads),
                "state": {"round": len(heads), "max_rounds": max_rounds, "heads": heads}}
    return {"capped": False, "round": 1,
            "state": {"round": 1, "max_rounds": max_rounds, "heads": [sha]}}


def verdict_blocks(v: dict) -> bool:
    """A verdict that still blocks the merge: `fail`, or any `blocking` finding (nits never block)."""
    return v.get("verdict") == "fail" or any(isinstance(f, dict) and f.get("severity") == "blocking"
                                             for f in v.get("findings") or [])


def format_unresolved_report(repo: Repo, n: int, verdict: dict, round_num: int, max_rounds: int, sha: str) -> str:
    """Structured termination report when autonomous fix-until-clean hits the round cap with blockers remaining."""
    findings = verdict.get("findings") or []
    blockers = [f for f in findings if f.get("severity") == "blocking"] or findings
    lines = [
        f"  JUDGE-ROUND-CAP[round cap reached ({round_num}/{max_rounds}) at {sha[:7]}: autonomous fix-until-clean loop halted — do not claim done]",
        f"  Unresolved report for {key(repo, n)} (rounds {round_num}/{max_rounds}, head {sha}):",
    ]
    if blockers:
        for f in blockers:
            ev = f.get("evidence") or "none"
            q = f.get("quote")
            tail = f" (evidence: {ev}" + (f"; quote: {q!r})" if q else ")")
            lines.append(f"    - {f.get('file', '?')}:{f.get('line', '?')} [{f.get('severity', 'blocking')}] {f.get('note', '')}{tail}")
    else:
        lines.append("    - (no individual finding listed; previous verdict was fail)")
    lines.append("  Action: stop autonomous fixes, never declare done, and hand these unresolved blocking findings to the owner.")
    return "\n".join(lines)


def issue_field(issue: int | None, issue_file: Path | None = None) -> str:
    """The `{{ISSUE}}` of a judge prompt: `#N`, plus where its body sits on disk when the judge cannot ask gh."""
    if not issue:
        return "(the PR body names no issue)"
    return f"#{issue}" + (f" (its body is on disk: `{issue_file}`)" if issue_file else "")


def render_judge_prompt(repo: Repo, n: int, issue: int | None, sha: str, patch: Path, reality: dict,
                        issue_file: Path | None = None) -> str:
    """templates/judge.md filled for a whole-diff round (#165): what `wave spawn --judge` hands any judge CLI."""
    fields = {"PR": str(n), "REPO": repo.slug, "ISSUE": issue_field(issue, issue_file), "PATCH": str(patch), "SHA": sha,
              "PATCH_SHA": hashlib.sha256(patch.read_bytes()).hexdigest(), "REALITY": reality["grade"],
              "OUT": str(repo.handoffs / f"judge-{n}.json")}
    return fill_template((TEMPLATES / "judge.md").read_text(), fields)


def render_round_prompt(repo: Repo, n: int, issue: int | None, prev: dict, sha: str, delta: Path,
                        issue_file: Path | None = None, round_num: int | None = None,
                        max_rounds: int = MAX_JUDGE_ROUNDS) -> str:
    """templates/judge-round.md with the previous findings in it: the round re-judges the delta against them."""
    tpl = (TEMPLATES / "judge-round.md").read_text()
    findings = "\n".join(f"- `{f['file']}:{f['line']}` [{f['severity']}] {f['note']}" for f in prev["findings"]) or "- (the previous verdict named no findings)"
    fields = {"PR": str(n), "REPO": repo.slug, "ISSUE": issue_field(issue, issue_file),
              "PREV_SHA": prev["head_sha"], "SHA": sha, "DELTA": str(delta),
              "PATCH_SHA": hashlib.sha256(delta.read_bytes()).hexdigest(),
              "REALITY": reality_note(judge_reality(delta.read_text())),
              "ROUND": str(round_num if round_num is not None else 2),
              "MAX_ROUNDS": str(max_rounds),
              "OUT": str(repo.handoffs / f"judge-{n}.json"), "PREV_FINDINGS": findings}
    return fill_template(tpl, fields)


def judge_cut(repo: Repo, n: int, since: bool, max_rounds: int = MAX_JUDGE_ROUNDS) -> dict:
    """What `wave judge` and `wave spawn --judge` both do before any judge runs: write the scoped patch (the whole
    diff `origin/<base>...head`, or with `since` the delta `<previous head>..<head>`) and its cut anchor into the
    handoffs dir, and grade it with the reality scan. {"error": <the line to print>} when there is nothing to cut."""
    if max_rounds < 1:
        return {"error": f"{key(repo, n)}: --max-rounds must be at least 1 (got {max_rounds})"}
    pr = next((x for x in repo.open_prs() if x["number"] == n), None)
    if not pr:
        return {"error": f"{key(repo, n)}: no open PR with that number"}
    repo.fetch()
    head = f"origin/{pr['headRefName']}"
    sha = repo.git(["rev-parse", head]).strip()
    repo.handoffs.mkdir(parents=True, exist_ok=True)
    verdict_path = repo.handoffs / f"judge-{n}.json"
    old_verdict = None
    if verdict_path.exists():
        try:
            old_verdict = json.loads(verdict_path.read_text())
        except (OSError, json.JSONDecodeError):
            old_verdict = None
    prev, ancestry = None, ""
    if since:
        try:
            prev = json.loads(verdict_path.read_text())
        except (OSError, json.JSONDecodeError) as e:
            return {"error": f"{key(repo, n)}: --since needs a previous verdict at {verdict_path} — it re-judges the delta since that verdict — and found none ({e}); run a whole-diff `wave judge` first"}
        problems = verdict_problems(prev)
        if problems:
            return {"error": f"{key(repo, n)}: {verdict_path.name} is not a valid previous verdict: " + "; ".join(problems)
                    + " — write a fresh whole-diff verdict first (`wave judge` without --since)"}
        patch = repo.handoffs / f"judge-{n}.delta.patch"
        side = Path(f"{patch}.sha")
        old_anchor = _read_anchor(side)
        if prev["head_sha"] == sha and patch.exists() and verdict_is_round(repo, n, prev):
            # #145: the verdict on disk IS the round verdict this delta produced — re-cutting would write
            # diff(head, head), an empty delta, over the one it certified. Refuse and keep the evidence.
            return {"error": f"{key(repo, n)}: o veredito no disco já certifica este head ({sha[:7]}); rode `wave judge` sem `--since` para validar"}
        round_info = plan_judge_round(repo, n, sha, since=True, prev_sha=prev["head_sha"], max_rounds=max_rounds)
        if round_info["capped"]:
            return {"error": format_unresolved_report(repo, n, prev, round_info["round"], max_rounds, sha),
                    "cap_reached": True, "round": round_info["round"], "max_rounds": max_rounds}
        patch.write_text(repo.git(["diff", prev["head_sha"], sha]))  # the round judges <previous head>..<head>, nothing else
        files = repo.git(["diff", "--name-only", prev["head_sha"], sha]).split()
        ancestry = "" if repo.git_ok(["merge-base", "--is-ancestor", prev["head_sha"], sha])[0] \
            else " — NOTE: the previous head is not an ancestor of the current head (a rebase?): this delta is the whole diff, so convergence is not measured; prefer a whole-diff round"
    else:
        patch = repo.handoffs / f"judge-{n}.patch"
        side = Path(f"{patch}.sha")
        old_anchor = _read_anchor(side)
        rounds = read_judge_rounds(repo, n)
        if (sha not in rounds["heads"] and len(rounds["heads"]) >= max_rounds
                and isinstance(old_verdict, dict) and verdict_blocks(old_verdict)):
            # a plain re-cut on a new head after the cap would restart the count at round 1 and let the
            # autonomous loop run past it: refuse like `--since` does, and keep the round state as it is
            return {"error": format_unresolved_report(repo, n, old_verdict, len(rounds["heads"]), max_rounds, sha),
                    "cap_reached": True, "round": len(rounds["heads"]), "max_rounds": max_rounds}
        base = f"origin/{pr_base(repo, pr)}"  # the PR's own base, not the default branch (#143)
        patch.write_text(repo.git(["diff", f"{base}...{head}"]))  # base...head is by construction the diff of the files the PR touches
        files = repo.git(["diff", "--name-only", f"{base}...{head}"]).split()
        keep = bool((isinstance(old_verdict, dict) and verdict_is_round(repo, n, old_verdict))
                    or (repo.handoffs / f"judge-{n}.delta.patch").exists())
        round_info = plan_judge_round(repo, n, sha, since=False, prev_sha=None, max_rounds=max_rounds, keep_round=keep)
    digest = hashlib.sha256(patch.read_bytes()).hexdigest()
    side.write_text(json.dumps({"head": sha, "patch_sha": digest}))  # the cut anchor (#108): what the patch was, at what head
    judge_rounds_path(repo, n).write_text(json.dumps(round_info["state"]))
    return {"pr": pr, "sha": sha, "patch": patch, "digest": digest, "files": files, "prev": prev, "ancestry": ancestry,
            "round": round_info["round"], "max_rounds": max_rounds,
            "issue": next((int(num) for _, num in CLOSES.findall(pr.get("body") or "")), None),
            "invalidated": isinstance(old_verdict, dict) and (old_verdict.get("head_sha") != sha
                                                              or bool(old_anchor and old_anchor.get("patch_sha") != digest)),
            "reality": judge_reality(patch.read_text(), _deliverable_body(pr.get("body") or ""))}  # #134: zero-token, before any spawn


def cmd_judge(default: Repo | None, a):
    """The producer never judges its own PR: write the scoped diff into the handoffs dir, have the plugin's judge
    agent (templates/judge.md is its prompt) judge it, and validate the verdict it writes. With --since the round
    re-judges only the delta since the previous verdict, against the findings that verdict named. Exit 0 only when
    every PR named has a fresh verdict that does not block (no `fail`, no `blocking` finding); `merge` re-checks the
    sha at merge time whatever this said."""
    bad = 0
    for ref in a.prs:
        repo, n = parse_ref(ref, default)
        max_rounds = getattr(a, "max_rounds", MAX_JUDGE_ROUNDS)
        cut = judge_cut(repo, n, a.since, max_rounds=max_rounds)
        if cut.get("error"):
            print(cut["error"])
            bad += 1
            continue
        pr, sha, patch, digest, files, n_issue, prev, reality = (cut[k] for k in (
            "pr", "sha", "patch", "digest", "files", "issue", "prev", "reality"))
        print(f"{key(repo, n)}: patch {patch} sha256 {digest} ({len(files)} file(s): {', '.join(files) or 'none'})"
              + (f"; its issue is #{n_issue}" if n_issue else "; its PR body names no issue") + cut["ancestry"])
        if cut["invalidated"]:
            print(f"  previous verdict invalidated: patch re-cut at {sha}")
        print(f"  reality scan: {reality_note(reality)}")
        if reality["grade"] == "BLOCKER":
            print(f"  JUDGE-REALITY-BLOCKER[the mechanical fake-done scan refused before any judge was spawned: "
                  f"{', '.join(f['pattern'] for f in reality['blockers'])} — fix the diff, then `wave judge` again]")
            bad += 1
            continue
        if a.since:
            print(render_round_prompt(repo, n, n_issue, prev, sha, patch,
                                      round_num=cut["round"], max_rounds=cut["max_rounds"]))
        jc = judge_check(repo, n, sha, round_=a.since, body=pr.get("body") or "")
        if jc["flag"] is None:
            fresh = "fresh" if jc["verdict"] == "pass" else \
                (f"fresh ({jc['nits']} nit(s) only, not blocking — the owner reads them in the verdict file)" if jc["findings"]
                 else "fresh (no new finding — a previous nit stands, the owner reads it in the verdict file)")
            print(f"  verdict {jc['verdict']} at {sha[:7]} — {fresh}; `merge` re-checks the sha before merging")
            if jc.get("scope_only"):
                print("  scope-only concerns — not a fix round: the implementing agent cannot un-ask a scope question. "
                      "Take it to the owner: accept as is, or split what was never asked into a follow-up issue.")
        elif jc["flag"] in ("JUDGE-FAIL", "JUDGE-STALE", "JUDGE-PATCH-STALE"):
            print(f"  {jc['flag']}[{jc['detail']}]" + (" — judge again at this head" if jc["flag"] == "JUDGE-STALE" else ""))
            if jc["flag"] == "JUDGE-FAIL" and cut["round"] >= cut["max_rounds"]:
                print(format_unresolved_report(repo, n, {"head_sha": sha, "findings": jc.get("findings") or []},
                                               cut["round"], cut["max_rounds"], sha))
        else:
            if (repo.handoffs / f"judge-{n}.json").exists():
                print(f"  {jc['flag']}[{jc['detail']}]")  # a file is there and the kernel refused it: say why, by name
            print(f"  no valid verdict yet — spawn the plugin's `judge` agent (tools {JUDGE_TOOLS} — the Write is the verdict file only;"
                  f" {TEMPLATES / 'judge.md'} is its prompt{'; ' + TEMPLATES.name + '/judge-round.md for a --since round' if a.since else ''})"
                  f" with the patch above, head sha {sha}, and the issue body")
            print(f'  it writes {repo.handoffs / f"judge-{n}.json"}:' +
                  ' {"verdict": "pass|fail|concerns", "head_sha": "<the 40-hex sha above>",'
                  ' "patch_sha": "<the sha256 printed above, verbatim>",'
                  ' "reality": "<clean|MAJOR|BLOCKER — the grade of the reality scan printed above, verbatim>",'
                  ' "findings": [{"file": "<path>", "line": <N>, "severity": "blocking|nit", "note": "<what is wrong>",'
                  ' "evidence": "executed|verified|inferred|proposed", "quote": "<the excerpt of the file the finding cites>"}]}'
                  ' — a `blocking` finding must carry `evidence` `verified` or `executed` plus its `quote`,'
                  ' or the kernel refuses the verdict (JUDGE-EVIDENCE), it is never demoted'
                  + (' — a round adds "previous": [<the findings it was asked to re-check, verbatim>] and "recheck": [{"file": "<path>", "line": <N>, "status": "fixed|not fixed"}], one answer per previous finding' if a.since else ''))
            print(f"  then re-run this command; `merge` refuses a PR without a pass verdict at the head it merges"
                  f" (JUDGE-MISSING / JUDGE-FAIL / JUDGE-STALE / JUDGE-PATCH-STALE / JUDGE-REALITY-BLOCKER / JUDGE-EVIDENCE); only `fail` or a `blocking` finding blocks — nits ride to the owner")
        if jc["flag"]:
            bad += 1
    sys.exit(1 if bad else 0)


def cmd_verify(default: Repo | None, a):
    nodes = None
    if a.epic:
        er, en = parse_ref(a.epic, default)
        nodes = tree(er, en)
    pairs = select_prs(default, a.prs, a.epic)
    # the PRs verify in parallel (#167): pool.map keeps the selection's order, so the rows, the `--json`
    # shape and the exit code are exactly the serial command's — nothing prints from a thread
    with ThreadPoolExecutor(max_workers=min(DATA_WORKERS, len(pairs)) or 1) as pool:
        results = list(pool.map(lambda t: verify_one(t[0], t[1], nodes), pairs))
    if not results:
        print("nothing to verify: no open PR matched"); sys.exit(1)
    if a.json:
        print(json.dumps(results, indent=2))
    else:
        for r in results:
            flags = []
            if r["attribution"]: flags.append("AI-ATTRIBUTION")
            if r["protected_touched"]: flags.append("PROTECTED:" + ",".join(r["protected_touched"]))
            if r["checks_not_green"]: flags.append("CI:" + ",".join(f"{k}={v}" for k, v in r["checks_not_green"].items()))
            if r["checks_error"]: flags.append("CI-UNKNOWN[gh could not read the PR's checks: a tool failure is never green or NO-CI — fix gh and re-run]")
            if r["no_ci"]: flags.append("NO-CI[" + no_ci_reason() + "]")
            if r["mergeable"] == "CONFLICTING": flags.append("CONFLICT")
            if r["worktree"] and (r["worktree"]["dirty"] or r["worktree"]["unpushed"]): flags.append("WORKTREE-NOT-CLEAN")
            for c in r["contradictions"]: flags.append("CONTRADICTION[" + c + "]")
            for c in r["closes_other"]: flags.append(f"CLOSES-OTHER[{c['where']}: {c['text']}]")
            if r["closes_only_in_commit"]: flags.append(f"NO-CLOSES-IN-BODY[#{r['closes_only_in_commit']} is closed only by a commit: GitHub links it at merge, not before]")
            if r["version_bumps"]: flags.append("VERSION-OUTSIDE-RELEASE[" + "; ".join(r["version_bumps"])
                                                + " — the version moves only in a Release PR (a title starting with `Release`)]")
            if r["ledger"]: flags.append(f"{r['ledger']['flag']}[{r['ledger']['detail']}]")
            if r.get("simplify"): flags.append(f"{r['simplify']['flag']}[{r['simplify']['detail']}]")
            flags += design_gate_flags(r)
            print(f"{r['repo']}#{r['pr']:<5} issue #{r['issue'] or '?':<5} {'OK    ' if r['ok'] else 'NOT OK'} {' '.join(flags)}")
            if r["closes_other"]:
                print("        merging would close those issues too. Reword the body; a pushed commit cannot be reworded without a"
                      " force push, which wave never does: open a new branch with a clean message, or reopen the issue after merge")
            for sib in r["notify_issues"]:
                print(f"        notify {sib['issue']}: cites {', '.join(sib['files'])} — comment there what this PR changed")
    sys.exit(0 if results and all(r["ok"] for r in results) else 1)


# ---------------------------------------------------------------- order / merge / resolve

def merge_tree_conflicts(repo: Repo, a_ref: str, b_ref: str) -> list[str]:
    rc, out, err = run(["git", "merge-tree", "--write-tree", a_ref, b_ref], cwd=repo.root, env=repo.env)
    if rc == 0:
        return []
    return sorted(set(re.findall(r"Merge conflict in (.+)", out + err))) or ["<conflict>"]


def cmd_order(default: Repo | None, a):
    selected = select_prs(default, a.prs, a.epic)
    if not selected:
        # an empty selection is never success: `--epic <leaf>` is almost always a wrong number, so it gets its own answer (#97)
        if a.epic and not a.prs:
            repo, n = parse_ref(a.epic, default)
            root = tree(repo, n).get(key(repo, n), {})
            if root and not root["children"]:
                raise SystemExit(f"{key(repo, n)} is a leaf: use `order <PR>`")
        where = f" — no plan written to {a.plan}" if a.plan else ""
        raise SystemExit(f"nothing to order: no open PR matched{where}")
    by_repo: dict[str, list[dict]] = {}
    for r, p in selected:
        by_repo.setdefault(r.slug, []).append(p)
    result = {}
    for slug, prs in by_repo.items():
        repo = Repo.get(slug)
        repo.fetch()
        heads = {p["number"]: f"origin/{p['headRefName']}" for p in prs}
        base = f"origin/{repo.base}"
        against_base = {n: merge_tree_conflicts(repo, base, h) for n, h in heads.items()}
        pairs = {}
        nums = sorted(heads)
        for i, x in enumerate(nums):
            for y in nums[i + 1:]:
                c = merge_tree_conflicts(repo, heads[x], heads[y])
                if c:
                    pairs[(x, y)] = c
        degree = {n: sum(1 for k in pairs if n in k) for n in nums}
        order = sorted(nums, key=lambda n: (degree[n], n))
        # serial paths (a migrations list, a generated index): a textual merge cannot see an index
        # collision, so PRs touching one land one after the other, in their issues' blocked_by order
        serial_paths = list(repo.cfg.get("serial", []))
        serial_prs = []
        if serial_paths:
            for n in nums:
                files = repo.git(["diff", "--name-only", f"{base}...{heads[n]}"]).split()
                if any(f.startswith(sp) for f in files for sp in serial_paths):
                    serial_prs.append(n)
        # chain simulation: merge in the suggested order and report where the accumulated tree conflicts
        chain, trees = [], []  # trees: the accumulated commit after each step, None where the step conflicted
        acc = base_sha = repo.git(["rev-parse", base]).strip()
        for n in order:
            rc, out, err = run(["git", "merge-tree", "--write-tree", acc, heads[n]], cwd=repo.root, env=repo.env)
            if rc == 0:
                acc = repo.git(["commit-tree", out.strip(), "-p", acc, "-p", repo.git(["rev-parse", heads[n]]).strip(), "-m", f"sim {n}"]).strip()
                chain.append((n, []))
                trees.append(acc)
            else:
                chain.append((n, sorted(set(re.findall(r"Merge conflict in (.+)", out + err))) or ["<conflict>"]))
                trees.append(None)
        head_shas = {n: repo.git(["rev-parse", heads[n]]).strip() for n in nums}
        bodies = {x["number"]: x.get("body") or "" for x in repo.open_prs()}
        result[slug] = {"order": order, "pairs": {f"{x}x{y}": v for (x, y), v in pairs.items()}, "against_base": against_base,
                        "serial": serial_prs, "chain": chain,
                        "base_sha": base_sha,
                        "heads": head_shas,
                        "judges": {n: judge_check(repo, n, sha, body=bodies.get(n, "")) for n, sha in head_shas.items()}}
        if a.run_gate:
            result[slug]["chain_gate"] = gate_chain(repo, base_sha, order, trees, sys.stderr if a.json else sys.stdout)
        if not a.json:
            print(f"== {slug} (base {base}) ==")
            for n in nums:
                if against_base[n]:
                    print(f"  #{n} conflicts with {base} NOW: {', '.join(against_base[n])}")
            for (x, y), files in pairs.items():
                print(f"  #{x} x #{y}: {', '.join(files)}")
            if not pairs:
                print("  no pairwise conflicts")
            if serial_prs:
                print(f"  SERIAL (touch {', '.join(serial_paths)}): {' '.join(f'#{n}' for n in serial_prs)} — one after the other, in their issues' blocked_by order, never in one batch")
            print("  order: " + " -> ".join(f"{slug}#{n}" for n in order))
            print("  chain: " + "  ".join(f"#{n}✓" if not c else f"#{n}✗[{','.join(c)}]" for n, c in chain) + "   (✗ = merge the base into that branch right before merging it)")
            unjudged = {n: j for n, j in result[slug]["judges"].items() if j["flag"]}
            if unjudged:
                print("  judge: " + " ".join(f"#{n} {j['flag']}" for n, j in unjudged.items())
                      + f"  — `wave judge {slug}#<PR>` and let the judge agent write the verdict; `merge` refuses without a pass at the head")
            cg = result[slug].get("chain_gate")
            if cg:
                skipped = sorted({st["skipped"] for st in cg["steps"] if st.get("skipped")})
                print("  gate:  " + " ".join(f"#{st['pr']}" + {True: "✓", False: "✗", None: "·"}[st["ok"]] for st in cg["steps"])
                      + (f"   (· = not run: {'; '.join(skipped)})" if skipped else ""))
                bad = next((st for st in cg["steps"] if st["ok"] is False), None)
                if cg["base_red"]:
                    print(f"  {base} itself fails the gate (`{cg['base']['command']}`): no step can be blamed, fix the base first")
                elif bad:
                    print(f"  first failing step: #{bad['pr']} — `{bad['command']}`\n" + "\n".join("      " + l for l in bad["tail"].splitlines()))
    if a.plan:
        Path(a.plan).write_text(json.dumps({"made_at": now_iso(), "repos": result}, indent=2) + "\n")
        print(f"\nplan written to {a.plan} — show it, get the OK, then `merge --plan {a.plan} --yes`")
    if a.json:
        print(json.dumps(result, indent=2))
    elif not a.plan and not a.run_gate:
        print("\n(textual only — `--run-gate` runs the gate on every step; without it the base branch's CI after each merge is the truth for semantic conflicts)")


def gate_seconds(slug: str) -> float | None:
    """The newest measured gate run of a repo, from the run log."""
    try:
        lines = (CONFIG_DIR / "log.jsonl").read_text().splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("cmd") == "gate" and rec.get("repo") == slug and rec.get("seconds"):
            return float(rec["seconds"])
    return None


def run_gate(repo: Repo, sha: str, gate: list[str]) -> dict:
    """Run the gate on `sha` in a detached throwaway worktree, never in a checkout anyone works in. The worktree is
    removed whatever happened; only a killed process leaves one behind, and `doctor` names it."""
    wt = Path(tempfile.mkdtemp(prefix=CHAIN_GATE_PREFIX))
    t0 = time.time()
    res = {"sha": sha, "ok": True, "command": None, "tail": ""}
    try:
        repo.git(["worktree", "add", "-q", "--detach", str(wt), sha])
        for cmd in gate:
            p = subprocess.run(cmd, shell=True, cwd=wt, text=True, capture_output=True)
            if p.returncode != 0:
                res.update(ok=False, command=cmd, tail="\n".join((p.stdout + p.stderr).splitlines()[-20:]))
                break
    finally:
        # --force: the tree is ours, detached, and holds only what the gate wrote (build output, caches)
        removed, why_not = repo.git_ok(["worktree", "remove", "--force", str(wt)])
        if not removed and wt.exists() and not any(wt.iterdir()):
            wt.rmdir()  # the add itself failed, so git never registered it
        elif not removed:
            print(f"could not remove {wt}: {why_not.strip()} — `wave doctor` lists it", file=sys.stderr)
    res["seconds"] = round(time.time() - t0, 1)
    append_log({"at": now_iso(), "cmd": "gate", "repo": repo.slug, "sha": sha, "seconds": res["seconds"], "exit": 0 if res["ok"] else 1})
    return res


def gate_chain(repo: Repo, base_sha: str, order: list[int], trees: list[str | None], say) -> dict:
    """The gate on the tree after each step of the chain. The first red step is the culprit, unless the base is red too."""
    gate = repo.gate()
    if not gate or gate[0].startswith("<"):
        raise SystemExit(f"{repo.slug}: --run-gate needs a declared gate, found: {gate}")
    runs = sum(1 for t in trees if t)
    last = gate_seconds(repo.slug)
    print(f"{repo.slug}: {runs} gate run(s) ahead, " + (f"~{runs * last / 60:.1f} min at the last measured gate time ({last / 60:.1f} min per run)"
          if last else "time unknown: no gate run measured yet for this repo, this one measures it"), file=say, flush=True)
    steps, culprit, base_red, base = [], None, False, None
    for n, sha in zip(order, trees):
        if sha is None:
            steps.append({"pr": n, "ok": None, "skipped": "textual conflict, not in the simulated tree"})
        elif culprit or base_red:
            steps.append({"pr": n, "sha": sha, "ok": None, "skipped": "after the first red step"})
        else:
            print(f"  gating #{n} ({sum(1 for x in steps if 'seconds' in x) + 1}/{runs}) ...", file=say, flush=True)
            st = {"pr": n, **run_gate(repo, sha, gate)}
            steps.append(st)
            if not st["ok"]:
                if not any(s["ok"] for s in steps[:-1]):  # nothing green before it: a red base would look the same
                    base = run_gate(repo, base_sha, gate)
                    base_red = not base["ok"]
                culprit = None if base_red else n
    return {"gate": gate, "steps": steps, "first_failure": culprit, "base_red": base_red, "base": base}


def match_head_commit_cmd(repo: Repo, n: int, head: str, squash: bool) -> str:
    """The one-command finish for a no-CI PR: merge the exact head the owner verified, nothing that moved
    after (#119). Printed on every NO-CI stop — the verify gate's, the no-evidence refusal's and the
    wait's — so finishing by hand takes seconds on any of them."""
    sha = repo.git(["rev-parse", f"origin/{head}"]).strip()
    return f"gh pr merge {n} -R {repo.slug} {'--squash' if squash else '--merge'} --match-head-commit {sha}"


def merge_ci_step(repo: Repo, n: int) -> str | None:
    """The one CI read the merge wait arms. The checks themselves are read first: checks that exist count,
    Actions or not (a CI app produces them with no workflow in the repo). Only when the checks read fails
    (gh down, a token without scope) does `ci_expected` decide: with no CI that could ever produce one,
    that is NO-CI at once — the wait is never armed for CI that cannot exist (#119); with CI expected it
    stays None, pending, exactly as before."""
    checks = repo.pr_checks(n)
    if checks is None:
        return None if repo.ci_expected() else "NO-CI"
    return classify_checks(repo, False, checks)[0]


def ci_verdict(repo: Repo, n: int) -> str | None:
    """PASS | FAILED | NO-CI | None (still pending), from the one classifier verify uses — the two gates can
    never disagree on what is green or what NO-CI means (#97). gh failing to read the checks is None too: a
    tool failure is retried as pending, never classified NO-CI."""
    checks = repo.pr_checks(n)
    if checks is None:
        return None
    return classify_checks(repo, False, checks)[0]


def plan_gate_green(pl: dict | None, n: int) -> bool:
    """The plan's chain gate ran (`order --run-gate`) and passed on PR n's own step."""
    cg = (pl or {}).get("chain_gate")
    return bool(cg) and not cg["first_failure"] and not cg["base_red"] and any(s["pr"] == n and s["ok"] for s in cg["steps"])


FENCE = re.compile(r"```[^\n]*\n(.*?)```", re.S)


def gate_output_in_body(repo: Repo, body: str) -> str | None:
    """The repo's first declared gate command pasted as a run inside a fenced block of the PR body: a line
    equal to the command, optionally behind a `$ ` prompt, with a non-empty line of output after it in the
    same block. A bare mention anywhere else is not evidence. A paste the owner can point at, never proof of
    a run — the acknowledgment names it UNVERIFIED, and the plan's `order --run-gate` chain gate stays the
    machine-verifiable evidence (#97)."""
    cmds = [c for c in repo.gate() if not c.startswith("<")]
    for block in FENCE.findall(body):
        lines = block.splitlines()
        for i, line in enumerate(lines):
            cmd = line.strip().removeprefix("$ ").strip()
            if cmd in cmds and i + 1 < len(lines) and lines[i + 1].strip():
                return cmd
    return None


def wait_for(fn, timeout: int, every: int = 10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = fn()
        if r is not None:
            return r
        time.sleep(every)
    return None


def edit_issue_body(repo: Repo, n: int, old: str, new: str, dry_run: bool = False) -> bool:
    """Write an issue body on GitHub unless dry_run, printing every line that changed either way. Whether it changed."""
    for o, w in zip(old.splitlines(), new.splitlines()):
        if o != w:
            print(f"  {key(repo, n)}: {o}\n  {' ' * len(key(repo, n))}  -> {w}")
    if new != old and not dry_run:
        repo.gh(["issue", "edit", str(n), "-R", repo.slug, "--body", new])
    return new != old


def tick_issue(repo: Repo, n: int, done: list[str], strike: list[tuple[str, str]], dry_run: bool = False) -> tuple[bool, dict[str, int]]:
    """Tick and strike items of an issue's Done when on GitHub: (whether the body changed, counts after). Writes only on
    a change, and never with dry_run; prints every line it changes either way."""
    body = repo.issue(n).get("body") or ""
    new = tick_body(body, done, strike)
    return edit_issue_body(repo, n, body, new, dry_run), tally(done_when(new))


def apply_ledger(repo: Repo, pr: dict, v: dict) -> bool:
    """After a merge: the PR's ledger onto its issue, one comment saying so. The PR's `Closes #N` closed the issue;
    while an item is still open it is reopened, so `next` offers the remainder. False when the ledger could not be applied."""
    own = v.get("ledger_issue")
    if not own:
        return True
    done, strike = ledger_ticks(pr.get("body") or "")
    try:
        _, t = tick_issue(repo, own, done, strike)
    except (ValueError, SystemExit) as e:
        print(f"{key(repo, own)}: LEDGER NOT APPLIED ({str(e).strip()}). The merge stands; apply it by hand with "
              f"`wave tick {key(repo, own)} --done <item> --strike <item> --why <reason>`")
        return False
    note = f"ledger applied from PR #{pr['number']}: {t['done']} done, {t['dropped']} dropped" + (f", {t['open']} remain" if t["open"] else "")
    if t["open"] and v.get("issue") == own:
        print(f"{key(repo, own)}: {t['open']} item(s) still open; waiting up to 60 s for GitHub to close it, to reopen it")
    closed = t["open"] and v.get("issue") == own and wait_for(lambda: True if repo.issue(own)["state"] == "closed" else None, 60, 3)
    if closed:
        repo.gh(["issue", "reopen", str(own), "-R", repo.slug, "--comment", note + " — reopened: those items are still to do"])
    else:
        repo.gh(["issue", "comment", str(own), "-R", repo.slug, "--body", note])
    print(f"{key(repo, own)}: {note}" + (" (reopened)" if closed else ""))
    return True


def cmd_tick(default: Repo | None, a):
    repo, n = parse_ref(a.issue, default)
    strikes, whys = a.strike or [], a.why or []
    if not (a.done or strikes):
        print("tick refused: name at least one item with --done or --strike", file=sys.stderr)
        sys.exit(2)
    if len(strikes) != len(whys):
        print(f"tick refused: {len(strikes)} --strike and {len(whys)} --why; each struck item needs its own reason", file=sys.stderr)
        sys.exit(2)
    try:
        changed, t = tick_issue(repo, n, a.done or [], list(zip(strikes, whys)), a.dry_run)
    except ValueError as e:
        print(f"tick refused: {key(repo, n)}: {e}", file=sys.stderr)
        sys.exit(2)
    print(f"{key(repo, n)}: " + ("" if changed else "nothing to change; ") + ("dry run, nothing written; " if a.dry_run and changed else "")
          + f"{t['done']} done, {t['dropped']} dropped, {t['open']} remain")


def cmd_merge(default: Repo | None, a):
    targets = [parse_ref(r, default) for r in a.prs]
    plans: dict[str, dict] = {}
    if a.plan:
        plan = json.loads(Path(a.plan).read_text())
        planned = []
        for slug, pl in plan["repos"].items():
            repo = Repo.get(slug)
            repo.fetch()
            now_base = repo.git(["rev-parse", f"origin/{repo.base}"]).strip()
            if now_base != pl["base_sha"]:
                raise SystemExit(f"{slug}: origin/{repo.base} moved since the plan ({pl['base_sha'][:7]} -> {now_base[:7]}). The OK was for that delta: re-run `order --plan` and ask again.")
            cg = pl.get("chain_gate")
            if cg and (cg["first_failure"] or cg["base_red"]) and not a.force:
                where = f"#{cg['first_failure']}" if cg["first_failure"] else f"the base, origin/{repo.base}"
                raise SystemExit(f"{slug}: the plan's chain failed the gate at {where}. Fix it there and re-run `order --run-gate --plan`, or pass --force and say why in the PR.")
            for n in pl["order"]:
                pr = next((x for x in repo.open_prs() if x["number"] == n), None)
                if not pr:
                    raise SystemExit(f"{slug}#{n}: no longer an open PR; re-run `order --plan`.")
                head_now = repo.git(["rev-parse", f"origin/{pr['headRefName']}"]).strip()
                if head_now != pl["heads"][str(n)]:
                    raise SystemExit(f"{slug}#{n}: its branch moved since the plan ({pl['heads'][str(n)][:7]} -> {head_now[:7]}). Re-run `order --plan` and ask again.")
                if not a.force:
                    jc = judge_check(repo, n, head_now, body=pr.get("body") or "")
                    if jc["flag"]:
                        raise SystemExit(f"{slug}#{n}: {jc['flag']}[{jc['detail']}] — the OK was for a judged delta: `wave judge` and ask again, or --force and say why in the PR.")
                planned.append((repo, n))
            plans[slug] = pl
        targets = planned or targets
    if not targets:
        where = "the plan has no PR in `repos`" if a.plan else "no PR was named"
        raise SystemExit(f"merge refused: nothing to merge — {where}; an empty plan is never success")
    if not a.force:
        for repo, n in targets:
            pr = next((x for x in repo.open_prs() if x["number"] == n), None)
            n_issue = next((int(num) for _, num in CLOSES.findall((pr or {}).get("body") or "")), None)
            if n_issue:
                open_bl = [b for b in repo.blocked_by(n_issue) if b["state"] == "open"]
                if open_bl:
                    raise SystemExit(f"{key(repo, n)} closes #{n_issue}, which is still blocked by " + ", ".join(f"#{b['number']}" for b in open_bl) + ". Merge the blockers first (or --force, and say why in the PR).")
    if not a.yes:
        print("dry run — pass --yes only with the owner's explicit OK in the conversation. Order: " + " ".join(key(r, n) for r, n in targets))
        return
    unapplied: list[str] = []
    for repo, n in targets:
        print(f"== {key(repo, n)} ==")
        # verify again, here, where it cannot be skipped: the OK was given on a verified table
        pr = next((x for x in repo.open_prs() if x["number"] == n), None)
        if pr is None:
            print(f"{key(repo, n)}: not an open PR any more. Stopping."); sys.exit(2)
        v = verify_one(repo, pr)
        if not v["ok"] and not (a.no_ci and v["no_ci"] and v["ok_beyond_ci"]) and not a.force:
            print(f"{key(repo, n)}: verify says NOT OK — attribution={v['attribution']} protected={v['protected_touched']} ci={v['checks_not_green']} contradictions={v['contradictions']} closes_other={v['closes_other']} closes_only_in_commit={v['closes_only_in_commit']} ledger={v['ledger']} simplify={v['simplify']} version_bumps={v['version_bumps']} worktree={v['worktree']}. Not merging."
                  + (f" It conflicts with {repo.base}: run `wave resolve` on PR {key(repo, n)}, then rerun merge from here." if v["mergeable"] == "CONFLICTING" else "")
                  + (" — NO-CI: " + no_ci_reason(repo.base) + "; pass --no-ci to proceed" if v["no_ci"] else ""))
            if v["no_ci"]:
                print(f"    or finish it by hand: {match_head_commit_cmd(repo, n, pr['headRefName'], a.squash)}")
            sys.exit(2)

        def mergeable():
            m = json.loads(repo.gh(["pr", "view", str(n), "-R", repo.slug, "--json", "mergeable,state"]))
            if m["state"] != "OPEN":
                return "GONE"
            return None if m["mergeable"] == "UNKNOWN" else m["mergeable"]

        m = wait_for(mergeable, 180, 5)
        if m != "MERGEABLE":
            print(f"{key(repo, n)}: {m}." + (f" `wave resolve` on PR {key(repo, n)} merges {repo.base} into its branch in its worktree, gates and pushes (never --force); then rerun merge from here." if m == "CONFLICTING" else ""))
            sys.exit(2)
        # judged here too, where it cannot be skipped: the plan's verdict may predate a push, a direct merge never had one,
        # and a PR that still has to be resolved first would only be re-judged after resolve moved its head
        if not a.force:
            jc = judge_check(repo, n, repo.git(["rev-parse", f"origin/{pr['headRefName']}"]).strip(),
                             body=pr.get("body") or "")
            if jc["flag"]:
                print(f"{key(repo, n)}: {jc['flag']}[{jc['detail']}]. Not merging — `wave judge {key(repo, n)}` and let the judge agent write the verdict.")
                sys.exit(2)

        def ci():
            return merge_ci_step(repo, n)

        c = wait_for(ci, a.ci_timeout, 15)
        if c == "NO-CI":
            if not a.no_ci:
                print(f"{key(repo, n)}: NO-CI — nothing to wait for. Finish it in seconds:")
                print(f"    {match_head_commit_cmd(repo, n, pr['headRefName'], a.squash)}")
                print(f"    ({no_ci_reason(repo.base)} — pass --no-ci with the evidence to have merge do it)")
                sys.exit(3)
            if plan_gate_green(plans.get(repo.slug), n):
                print(f"{key(repo, n)}: merging without CI (--no-ci): the plan's chain gate is green for this PR.")
            else:
                named = gate_output_in_body(repo, pr.get("body") or "")
                if not named:
                    print(f"{key(repo, n)}: NO-CI and no evidence: --no-ci needs a green chain gate (`order --run-gate`) in the plan "
                          f"or a fenced gate run pasted in the PR body. Not merging.")
                    print(f"    or finish it by hand: {match_head_commit_cmd(repo, n, pr['headRefName'], a.squash)}")
                    sys.exit(3)
                print(f"{key(repo, n)}: merging without CI (--no-ci): the PR body carries a fenced run of the gate `{named}` — "
                      f"unverified paste: nothing here proved it ran; the machine-verifiable evidence is a green `order --run-gate` chain_gate.")
        elif c != "PASS":
            print(f"{key(repo, n)}: CI {c}. Stopping.")
            sys.exit(3)
        print(repo.gh(["pr", "merge", str(n), "-R", repo.slug, "--squash" if a.squash else "--merge"]).strip() or "merged")
        if not apply_ledger(repo, pr, v):
            unapplied.append(key(repo, n))
        repo.fetch()
        repo._prs = None
        print(f"{repo.slug} {repo.base} now {repo.origin_sha()}")
        if a.wait_base_ci:
            def base_ci():
                runs = json.loads(repo.gh(["run", "list", "-R", repo.slug, "--branch", repo.base, "--limit", "1", "--json", "status,conclusion,headSha"]))
                if runs and runs[0]["status"] == "completed":
                    return runs[0]["conclusion"]
                return None
            r = wait_for(base_ci, a.ci_timeout, 15)
            print(f"{repo.slug} {repo.base} CI: {r}")
            if r not in ("success", None):
                print("base branch CI is red after this merge: a semantic conflict. Fix forward before merging more.")
                sys.exit(4)
    if unapplied:
        print(f"merged, but the ledger of {', '.join(unapplied)} is not on its issue: `wave tick` it (see above)")
        sys.exit(5)


CONFLICT_START = re.compile(r"^<{7}(?: |$)")
CONFLICT_END = re.compile(r"^>{7}(?: |$)")


def conflict_hunks(path: Path) -> list[tuple[int, int]]:
    """The 1-based line ranges, markers included, of every conflict git left in a file."""
    hunks, start = [], None
    for i, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
        if CONFLICT_START.match(line):
            start = i
        elif CONFLICT_END.match(line) and start:
            hunks.append((start, i))
            start = None
    return hunks


def pr_worktree(repo: Repo, head: str) -> Path | None:
    """The worktree that has the PR's branch checked out, whatever its path."""
    wt = None
    for line in repo.git(["worktree", "list", "--porcelain"]).splitlines():
        if line.startswith("worktree "):
            wt = Path(line[len("worktree "):])
        elif line == f"branch refs/heads/{head}":
            return wt
    return None


def cmd_resolve(default: Repo | None, a):
    """Merge the base into a PR's branch in its worktree, gate the result, push without force, comment on the PR.
    A conflict is left in the worktree for a human; `--continue` picks up after the hand resolution."""
    repo, n = parse_ref(a.pr, default)
    pr = next((x for x in repo.open_prs() if x["number"] == n), None)
    if pr is None:
        raise SystemExit(f"{key(repo, n)}: no open PR with that number")
    head, base = pr["headRefName"], pr.get("baseRefName") or repo.base
    wt = pr_worktree(repo, head)
    if wt is None:
        raise SystemExit(f"{key(repo, n)}: no worktree has {head} checked out; create one (`git worktree add <path> {head}`) and rerun")
    repo.fetch()
    base_sha = repo.git(["rev-parse", f"origin/{base}"]).strip()
    merging = repo.git_ok(["rev-parse", "-q", "--verify", "MERGE_HEAD"], cwd=wt)[0]
    if not a.cont:
        # a merge only ever starts from a clean tree: whatever is uncommitted belongs to someone, and is never stashed
        if merging:
            raise SystemExit(f"{wt}: a merge is already in progress; finish it by hand, then `wave resolve {key(repo, n)} --continue`")
        dirty = repo.git(["status", "--porcelain"], cwd=wt).strip()
        if dirty:
            raise SystemExit(f"{wt} has uncommitted changes; commit or move them yourself, then rerun (resolve never stashes):\n{dirty}")
        if not repo.git_ok(["merge-base", "--is-ancestor", f"origin/{head}", "HEAD"], cwd=wt)[0]:
            raise SystemExit(f"{wt}: {head} lacks commits that are on origin/{head}; `git pull --ff-only` there first, so the push stays a fast-forward")
        before = repo.git(["rev-parse", "HEAD"], cwd=wt).strip()
        rc, out, err = run(["git", "merge", "--no-edit", f"origin/{base}"], cwd=wt, env=repo.env)
        if rc != 0:
            files = repo.git(["diff", "--name-only", "--diff-filter=U"], cwd=wt).splitlines()
            if not files:
                raise SystemExit(f"git merge failed in {wt}:\n{(out + err).strip()}")
            print(f"{key(repo, n)}: merging origin/{base} ({base_sha[:7]}) into {head} conflicts in {wt}:")
            for f in files:
                ranges = ", ".join(f"{s}-{e}" for s, e in conflict_hunks(wt / f))
                print(f"  {f}: lines {ranges}" if ranges else f"  {f}: no text markers (a delete, rename or binary conflict)")
            print(f"resolve by hand, then `wave resolve {key(repo, n)} --continue`")
            sys.exit(2)
        if repo.git(["rev-parse", "HEAD"], cwd=wt).strip() == before:
            print(f"{key(repo, n)}: {head} already contains origin/{base} ({base_sha[:7]}); nothing to merge or push")
            return
    else:
        unmerged = repo.git(["diff", "--name-only", "--diff-filter=U"], cwd=wt).splitlines()
        if unmerged:
            raise SystemExit(f"{wt}: still unmerged: {', '.join(unmerged)}. Resolve and `git add` them, then rerun --continue")
        # `git add` clears the unmerged state whether or not the markers are gone: check the text itself, against HEAD
        changed = repo.git(["diff", "--name-only", "HEAD"], cwd=wt).splitlines()
        marked = [f for f in changed if (wt / f).is_file() and conflict_hunks(wt / f)]
        ok, check = repo.git_ok(["diff", "--check", "HEAD"], cwd=wt)
        if marked or (not ok and "conflict marker" in check):
            where = ", ".join(marked) or check.strip()
            raise SystemExit(f"{wt}: conflict markers remain ({where}). Resolve them, `git add`, rerun --continue")
        loose = [l for l in repo.git(["status", "--porcelain"], cwd=wt).splitlines() if l[1] != " "]
        if loose:
            raise SystemExit(f"{wt}: changes not staged; `git add` what belongs to the resolution, then rerun --continue:\n" + "\n".join(loose))
        if merging:
            repo.git(["commit", "-q", "--no-edit"], cwd=wt)
        elif not repo.git_ok(["merge-base", "--is-ancestor", f"origin/{base}", "HEAD"], cwd=wt)[0]:
            raise SystemExit(f"{wt}: no merge in progress and HEAD does not contain origin/{base}; run `wave resolve {key(repo, n)}` first")
    # the gate runs on the commit about to be pushed, in a throwaway worktree: what is gated is exactly what is pushed
    gate = repo.gate()
    if not gate or gate[0].startswith("<"):
        raise SystemExit(f"{repo.slug}: resolve needs a declared gate, found: {gate}")
    sha = repo.git(["rev-parse", "HEAD"], cwd=wt).strip()
    g = run_gate(repo, sha, gate)
    if not g["ok"]:
        print(f"{key(repo, n)}: the merge of origin/{base} is committed in {wt} but fails the gate at `{g['command']}`; nothing pushed.\n"
              + "\n".join("    " + l for l in g["tail"].splitlines())
              + f"\nfix it there, commit, then `wave resolve {key(repo, n)} --continue`")
        sys.exit(3)
    ok, msg = repo.git_ok(["push", "origin", f"HEAD:refs/heads/{head}"], cwd=wt)  # plain push: a rejection stops here
    if not ok:
        raise SystemExit(f"{key(repo, n)}: push of {head} rejected (someone pushed meanwhile?); nothing forced:\n{msg.strip()}")
    body = (f"merged `{base}` at `{base_sha[:7]}` into this branch; gate: " + ", ".join(f"`{c}`" for c in gate)
            + f" green on `{sha[:7]}` in {g['seconds']}s")
    ok, msg = repo.gh_ok(["pr", "comment", str(n), "-R", repo.slug, "--body", body])
    if not ok:
        raise SystemExit(f"{key(repo, n)}: pushed {sha[:7]} to {head}, but the PR comment failed ({msg.strip()}).\n"
                         f"`wave resolve {key(repo, n)} --continue` posts it again, or post by hand: {body}")
    print(f"{key(repo, n)}: pushed {sha[:7]} to {head}; commented: {body}")


def cmd_close_parents(default: Repo | None, a):
    repo, epic = parse_ref(a.epic, default)
    nodes = tree(repo, epic)
    for k, nd in nodes.items():
        if not nd["children"] or nd["issue"]["state"] != "open" or (nd["parent"] is None and not a.include_epic):
            continue
        kids = [nodes[c] for c in nd["children"]]
        if all(kd["issue"]["state"] == "closed" for kd in kids):
            lines = []
            for kd in kids:
                r = Repo.get(kd["repo"])
                pr = merged_pr_for_issue(r, kd["number"])
                lines.append(f"- {kd['key'] if kd['repo'] != nd['repo'] else '#' + str(kd['number'])}" + (f" (PR #{pr['number']})" if pr else ""))
            body = "Every sub-issue is closed:\n" + "\n".join(lines)
            r = Repo.get(nd["repo"])
            if a.dry_run:
                print(f"would close {k}:\n{body}")
            else:
                r.gh(["issue", "close", str(nd["number"]), "-R", r.slug, "--comment", body])
                print(f"closed {k}")


def du_kb(path: Path) -> int:
    """The size of a directory in KB (`du -sk`), 0 when it cannot be read."""
    ok, out = sh_ok(["du", "-sk", str(path)])
    parts = out.split() if ok else []
    return int(parts[0]) if parts else 0


def fmt_kb(kb: int) -> str:
    return f"{kb / 1024:.1f} MB" if kb >= 1024 else f"{kb} KB"


def cmd_cleanup(default: Repo | None, a):
    """Worktrees whose work lives somewhere else go, with the disk they held: a merged PR's (the truth for
    a squash merge and a deleted remote, which `--merged` never sees), a closed one with --include-closed,
    an empty seat. An open PR (another epic's issue at work), a dispatch stamp, dirt or an unpushed head
    always keep it. Branches stay: a branch is cheap, a worktree is not."""
    repos = [Repo.get(s) for s in a.slugs] if a.slugs else [default] if default else []
    if a.stale_days is not None and a.stale_days < 0:
        raise SystemExit(f"--stale-days wants N >= 0 days, got {a.stale_days}")
    if a.yes and a.stale_days is None:
        raise SystemExit("--yes only matters with --stale-days: it removes the stale worktrees")
    total_kb, removed_n = 0, 0
    for repo in repos:
        repo.fetch()
        for wt, branch, n in issue_worktrees(repo):
            def remove(why: str) -> None:
                nonlocal total_kb, removed_n
                kb = du_kb(wt)
                if a.dry_run:
                    print(f"would remove {wt.name}: {why}, {fmt_kb(kb)}")
                    return
                repo.git(["worktree", "remove", str(wt)])
                total_kb, removed_n = total_kb + kb, removed_n + 1
                print(f"removed {wt.name}: {why}, reclaimed {fmt_kb(kb)} (branch {branch} kept)")
            rec = worktree_state(repo, wt, branch, n)
            state, num = rec["state"], rec["pr"]
            if state == "dirty":
                print(f"KEEP {wt.name}: dirty")
            elif state == "unpushed":
                print(f"KEEP {wt.name}: unpushed (origin/{branch} is behind)")
            elif state == "unknown":
                print(f"KEEP {wt.name}: PR state unknown (gh failed): nothing is removed on a guess")
            elif state == "merged":
                remove(f"PR #{num} merged")
            elif state == "closed":
                if a.include_closed:
                    remove(f"PR #{num} closed without merge (--include-closed)")
                else:
                    print(f"KEEP {wt.name}: closed without merge: `--include-closed` to remove")
            elif state == "open":
                print(f"KEEP {wt.name}: PR #{num} open (in progress)")
            elif state == "empty":
                remove("empty: no PR, no commits")
            elif rec["commits"]:
                days = round(rec["idle_min"] / 1440)
                if a.stale_days is not None and days >= a.stale_days:
                    if a.yes:
                        remove(f"stale: nothing changed for {days} days and no PR")
                    else:
                        print(f"STALE {wt.name}: no PR, newest change {days} days ago, {fmt_kb(du_kb(wt))} — `--yes` to remove")
                else:
                    print(f"KEEP {wt.name}: no PR, newest change {days} days ago")
            else:
                print(f"KEEP {wt.name}: dispatched, no commit yet")
        repo.git(["worktree", "prune"])
    if removed_n:
        print(f"reclaimed {fmt_kb(total_kb)} from {removed_n} worktree(s)")


# ---------------------------------------------------------------- sweep

def ledger_applied(repo: Repo, n: int, pr: dict) -> bool:
    """Whether the issue carries apply_ledger's note for this PR."""
    comments = repo.api(f"repos/{repo.slug}/issues/{n}/comments?per_page=100", paginate=True) or []
    return any(f"ledger applied from PR #{pr['number']}" in (c.get("body") or "") for c in comments)


def sweep_epic(nodes: dict[str, dict]) -> list[dict]:
    """The state sweep: every leaf that claims to be done (all Done-when items ticked or struck) or is closed,
    re-checked against GitHub — a PR closes it, that PR is merged, and its ledger was applied. Read-only."""
    findings = []
    for nd in sorted(leaves(nodes), key=lambda d: (d["repo"], d["number"])):
        r, n, iss = Repo.get(nd["repo"]), nd["number"], nd["issue"]
        items = done_when(iss.get("body") or "")
        done = bool(items) and all(i["state"] != "open" for i in items)
        closed = iss["state"] == "closed"
        if not closed and not done:
            continue  # nothing claimed here: nothing to re-verify
        merged = merged_pr_for_issue(r, n)
        if merged:
            if not ledger_applied(r, n, merged):
                findings.append({"key": key(r, n), "repo": r.slug, "number": n, "kind": "ledger-not-applied",
                                 "evidence": f"merged PR #{merged['number']} closes it, but no "
                                             f"`ledger applied from PR #{merged['number']}` comment is on the issue"})
            continue
        open_pr = pr_for_issue(r, n)
        behind = f"PR #{open_pr['number']} is open, not merged" if open_pr else "no PR closes it at all"
        claimed = "closed" if closed else "every Done-when item is ticked or struck"
        findings.append({"key": key(r, n), "repo": r.slug, "number": n,
                         "kind": "false-closed" if closed else "false-done",
                         "evidence": f"{claimed}, but {behind}"})
    return findings


def sweep_retries(repo: Repo, nums: set[int] | None = None) -> list[dict]:
    """The retry sweep: worktrees whose stamp counts RETRY_CEILING no-progress dispatches (resumes and respawns
    alike) without a new commit on the branch. Read-only; nums narrows it to the leaves of one epic."""
    out = []
    for wt, branch, n in issue_worktrees(repo):
        if nums is not None and n not in nums:
            continue
        stamp = stamp_of(wt)
        if no_progress(stamp) < RETRY_CEILING:
            continue
        lv = liveness(repo, n, wt)
        rc, log, _ = run(["git", "log", "-1", "--format=%h %ct", f"origin/{repo.base}..HEAD"], cwd=wt, env=repo.env)
        last = log.strip().split() if rc == 0 and log.strip() else None
        commit = f"last commit {last[0]} {round((time.time() - float(last[1])) / 60)} min ago" if last else "no commit on the branch"
        mix = f", {stamp['respawns']} with a new strategy" if stamp.get("respawns") else ""
        out.append({"key": key(repo, n), "repo": repo.slug, "number": n, "wt": wt, "kind": "agent-exhausted",
                    "evidence": f"{stamp['resumes']} resumes without a new commit{mix} "
                                f"({commit}; nothing changed for {lv['idle_min']} min)"})
    return sorted(out, key=lambda f: f["number"])


def apply_sweep(repo: Repo, epic: int, findings: list[dict]) -> None:
    """--fix: revert every lie a sweep proved, comment why, and escalate the exhausted ones to the owner. It never
    closes or deletes: a reverted leaf goes back to `next`, an exhausted one stays open — dispatch refuses it.
    Every finding is applied on its own: one that fails is reported, the rest still run."""
    epic_notes = []
    for f in findings:
        try:
            r, n = Repo.get(f["repo"]), f["number"]
            if f["kind"] == "false-done":
                body = r.issue(n).get("body") or ""
                done_refs = [str(i + 1) for i, it in enumerate(done_when(body) or []) if it["state"] == "done"]
                edit_issue_body(r, n, body, untick_body(body, done_refs))
                note = (f"wave sweep: {f['evidence']}. "
                        + (f"Unticked {len(done_refs)} item(s) back to open, so `wave next` sees the work again; "
                           "strikes stay, they are the owner's calls." if done_refs else
                           "Nothing unticked: every item is a strike, the owner's call."))
                r.gh(["issue", "comment", str(n), "-R", r.slug, "--body", note])
                print(f"  {f['key']}: " + (f"unticked {len(done_refs)} item(s) back to open and commented"
                                           if done_refs else "commented (nothing to untick: every item is a strike)"))
            elif f["kind"] == "false-closed":
                r.gh(["issue", "reopen", str(n), "-R", r.slug,
                      "--comment", f"wave sweep: {f['evidence']} — reopened: a closure has to stand on a merged PR"])
                print(f"  {f['key']}: reopened o/x#N and commented")
            elif f["kind"] == "ledger-not-applied":
                merged = merged_pr_for_issue(r, n)
                if merged:
                    apply_ledger(r, merged, {"ledger_issue": n, "issue": n})
            else:  # agent-exhausted
                r.gh(["issue", "comment", str(n), "-R", r.slug, "--body",
                      f"wave sweep: agent-exhausted — {f['evidence']}. Dispatch now refuses it: the wave moves on and "
                      "nothing was closed or discarded. The owner decides: resume by hand with a fresh instruction, "
                      "commit what is there, or close."])
                print(f"  {f['key']}: commented the escalation on the issue")
                epic_notes.append(f"- {f['key']}: {f['evidence']}")
        except (SystemExit, ValueError) as e:  # like apply_ledger: the finding is reported, the others still run
            print(f"  {f['key']}: could not be fixed ({str(e).strip().splitlines()[-1] if str(e).strip() else e})")
    if epic_notes:
        repo.gh(["issue", "comment", str(epic), "-R", repo.slug, "--body",
                 "wave sweep: agents past the retry ceiling:\n" + "\n".join(epic_notes)
                 + "\nDispatch refuses these; the owner decides. Nothing was closed or discarded."])
        print(f"  {key(repo, epic)}: commented the escalation on the epic")


def cmd_sweep(default: Repo | None, a):
    """Both sweeps: state (claimed done and closed leaves, against merged PRs) and the retry ceiling. Read-only unless --fix."""
    repo, epic = parse_ref(a.epic, default)
    repo.fetch()
    nodes = tree(repo, epic)
    findings = sweep_epic(nodes) + sweep_retries(repo, {nd["number"] for nd in leaves(nodes)})
    print(f"epic {key(repo, epic)} — {len(leaves(nodes))} leaf issues, {len(findings)} finding(s)" + ("" if findings else ", clean"))
    for f in findings:
        print(f"  {f['key']} {f['kind']}: {f['evidence']}")
    if findings and a.fix:
        apply_sweep(repo, epic, findings)
    if a.fix:
        print("fixes applied" + (" — run the sweep again: what was reverted is honest now" if findings else ": nothing to fix"))
    else:
        print("(read-only: pass --fix to untick, reopen, apply the ledgers and comment the escalations)")
    sys.exit(1 if findings else 0)


def cmd_status(default: Repo | None, a):
    repo, epic = parse_ref(a.epic, default, read=True)
    nodes = tree(repo, epic, read=True)
    cands = {c["key"]: c for c in candidates(nodes)}
    repos = sorted({nd["repo"] for nd in nodes.values()})
    lines = [f"## wave status — epic {key(repo, epic)} — {now_iso()}", ""]
    for s in repos:
        r = Repo.get(s, True)
        r.fetch()
        lines.append(f"- `{s}` base `{r.base}` = `{r.origin_sha()}`" + (f", account `{r.account}`" if r.account else ""))
    lines.append("")

    def boxes(k: str) -> tuple[int, int]:
        """(ticked or struck, items): a leaf's own Done when; a parent's, the sum of its leaves'."""
        nd = nodes[k]
        if nd["children"]:
            sums = [boxes(ch) for ch in nd["children"]]
            return sum(d for d, _ in sums), sum(t for _, t in sums)
        items = done_when(nd["issue"].get("body") or "") or []
        return sum(1 for i in items if i["state"] != "open"), len(items)

    def line(k: str, depth: int):
        nd = nodes[k]
        iss = nd["issue"]
        label = f"#{nd['number']}" if nd["repo"] == repo.slug else k
        extra = ""
        if k in cands:
            c = cands[k]
            extra = " — " + why(c)
        d, t = boxes(k)
        extra += f" · {d}/{t}" if t else ""
        lines.append(f"{'  ' * depth}- [{'x' if iss['state'] == 'closed' else ' '}] {label} {iss['title']}{extra}")
        for ch in nd["children"]:
            line(ch, depth + 1)

    line(key(repo, epic), 0)
    ready = [c["key"] for c in cands.values() if c["ready"]]
    prs = [f"{s}#{p['number']} ({p['headRefName']})" for s in repos for p in Repo.get(s).open_prs()]
    lines += ["", "next wave: " + (" ".join(ready) if ready else "nothing ready"), "", "open PRs: " + (", ".join(prs) or "none")]
    text = "\n".join(lines)
    print(text)
    if a.post:
        repo.gh(["issue", "comment", str(epic), "-R", repo.slug, "--body", text])
        print("\n(posted on the epic)")


EVIDENCE_LINE = re.compile(r"\b[\w./-]+\.(rs|ts|tsx|js|py|go|swift|kt|rb|php|cs|java|yml|yaml|toml|json):\d+")
EVIDENCE_SYMBOL = re.compile(r"`[\w./-]+\.(rs|ts|tsx|js|py|go|swift|kt|rb|php|cs|java)`[^\n]{0,80}`[A-Za-z_][\w.]*`")


def has_evidence(body: str) -> bool:
    """`file:line`, or a file named beside the symbol it defines: what lets an agent start without guessing."""
    return bool(EVIDENCE_LINE.search(body) or EVIDENCE_SYMBOL.search(body))


# words that promise a result visible on the device (the gray caption of #339 shipped after ~600k tokens
# with a Done when that checked only the plumbing): a promise without a verifying item is a warning
VISIBLE = re.compile(r"\b(tela|screens?|layout|hero|copys?|bot[ãa]o|buttons?|[íi]cones?|icons?|cor(?:es)?|colou?rs?|"
                     r"fontes?|fonts?|anima[çc][ãa]o|animation|modais|modals?|dialogs?|toasts?|banners?|temas?|themes?|"
                     r"dark mode|screenshot|preview|\bUI\b)\b", re.I)


def parent_charge(ok: bool, out: str) -> tuple[bool, str | None]:
    """has_parent from the sub-issue read end, with the one failure lint must name (#146 review): a 404
    is GitHub itself saying "no parent" — `gh: HTTP 404: Not Found …`, the fake gh's `(HTTP 404)` — but
    any other failure (auth, network, a server without the endpoint) is a read that did not happen, so
    the `Parent:` charge of a nested leaf is dropped unheard. A read that succeeds with no parent on it
    (an empty body, a JSON `null`) says "no parent" too. Returns (has_parent, warning or None)."""
    if ok:
        try:
            return (False, None) if not out.strip() or json.loads(out) is None else (True, None)
        except ValueError:
            return True, None
    if "HTTP 404" in out:
        return False, None
    return False, ("the parent read failed (not a 404) — a nested leaf may be missing its "
                   "`Parent: #N` charge unheard")


def lint_body(body: str, n: int, typ: str | None, *, title: str = "", depends_wired: bool = True,
              sub_issues: int = 0, has_parent: bool = False) -> list[str]:
    """Everything `wave lint` charges one body with: the common contract, plus the type's template when labeled.
    `depends_wired` mirrors the issue's blocked_by, `sub_issues` its count and `has_parent` the sub-issue API's
    read end — all three come from GitHub. The contract branches on what the body is (#146): a parent with
    sub-issues (an epic) is never dispatched, so it owes no `## Handoff`, no branch line and no `Parent:` line,
    and a body with no parent owes no `Parent:` line either. The branch a leaf is charged lives in the
    `## Handoff` section alone: lint output quoted elsewhere in the body is never taken for the branch (#146).
    The visible-result warning (#119) reads the title too: a promise it alone makes must be verified by a
    Done-when item."""
    parent = sub_issues > 0
    missing = [s for s in (("## Done when",) if parent else ("## Done when", "## Handoff")) if s not in body]
    branch = BRANCH_IN_BODY.search(section(body, "## Handoff") or "")
    if not parent and not branch:
        missing.append("branch line `git worktree add -b <branch>` (will be derived from the title)")
    if has_parent and not re.search(r"^Parent:\s*\S*#\d+", body, re.M):
        missing.append("`Parent: #N` first line")
    if "Depends on" in body and not depends_wired:
        missing.append("CONTRADICTION: body says 'Depends on' but no blocked_by is wired in GitHub")
    if branch and f"/{n}-" not in branch.group(1):
        missing.append(f"CONTRADICTION: handoff branch `{branch.group(1)}` does not carry #{n}")
    closes = [int(num) for _, num in CLOSES.findall(body)]
    if closes and n not in closes:
        missing.append(f"CONTRADICTION: body closes {closes} but this is #{n}")
    if parent and "## Handoff" in body:
        missing.append("a parent with a Handoff block: parents are never dispatched; move the handoff to the leaves")
    if not has_evidence(body):
        missing.append("no evidence: neither `file:line` nor `file` + `symbol`")
    items = done_when(body) or []
    promised = VISIBLE.search(title or "") or VISIBLE.search(body.split("## Done when", 1)[0])
    if promised and not any(VISIBLE.search(i["text"]) for i in items):
        missing.append("WARNING: the title/body promises a visible result (tela, copy, layout) and no Done-when item "
                       "verifies one — add an item that checks what the screen shows (the exact copy, a screenshot, the element rendered)")
    size = issue_size(body)
    if size["miller"] == "vermelho":
        missing.append(f"Miller vermelho ({size['items']} Done-when items, {size['files']} files cited, "
                       f"{miller_concepts(body)} named ADR forks) is above the hard ceiling — items {LIMITES['items'][1]}, "
                       f"files {LIMITES['files'][1]}, forks {LIMITES['concepts'][1]} (above it, reproves): "
                       "split the issue into leaves that fit")
    return missing + (lint_type(body, typ) if typ else [])


def cmd_lint(default: Repo | None, a):
    problems = 0
    for ref in a.issues:
        repo, n = parse_ref(ref, default)
        iss = repo.issue(n)
        body = iss.get("body") or ""
        typ = issue_type(iss)
        has_parent, why = parent_charge(*repo.gh_ok(["api", f"repos/{repo.slug}/issues/{n}/parent"]))
        if why:
            print(f"  WARNING: {why}", file=sys.stderr)
        missing = lint_body(body, n, typ, title=iss.get("title") or "",
                            depends_wired=bool(repo.blocked_by(n)) if "Depends on" in body else True,
                            sub_issues=len(repo.sub_issues(n)),
                            has_parent=has_parent)
        problems += bool(missing)
        where = f"[{typ}] templates/issue/{typ}.md" if typ else "[no type] the common contract"
        note = "" if typ else " (no type label — bug, story, chore, feature — its template was not charged)"
        print(f"{key(repo, n)}: {where} — " + ("ok" if not missing else "; ".join(missing)) + note)
        size = issue_size(body)
        if size["miller"] == "âmbar":
            print(f"  WARNING: Miller âmbar ({size['items']} Done-when items, {size['files']} files cited, "
                  f"{miller_concepts(body)} named ADR forks) — past the meta "
                  f"({LIMITES['items'][0]}/{LIMITES['files'][0]}/{LIMITES['concepts'][0]}), inside the ceiling: "
                  "consider splitting")
    sys.exit(1 if problems else 0)


# ---------------------------------------------------------------- prepare / amend

PREPARE_COMMENT = "handoff added by `wave prepare`"

# the one statement of when prepare may comment on GitHub (#151): the --comment-gaps help and the
# GUARANTEES row derive from here, so they cannot drift apart (no_ci_reason's pattern).
PREPARE_COMMENT_RULE = ('prepare writes the `## Handoff` into the body and prints the gap questions; it never '
                        'comments or posts to GitHub without opt-in — `--comment-gaps`, or `.wave.json` '
                        '"prepare_comments": true')

SIZE_FILE = re.compile(r"[\w./-]+\.(?:rs|ts|tsx|js|jsx|py|go|swift|kt|rb|php|cs|java|yml|yaml|toml|json|md)\b")

# the smart zone (#121): models perform best near ~100k tokens of context — the owner's heuristic,
# not a scientific constant, so the number is `smart_zone` in .wave.json and the estimate prints as an
# estimate. The crude math: one Done-when item of reading + work, one cited file read into context.
DEFAULT_ZONE = 100000
TOKENS_PER_ITEM = 8000
TOKENS_PER_FILE = 4000


def zone_estimate(size: dict) -> int:
    """Crude, documented estimate of the implementer's context (#121): Done-when items x TOKENS_PER_ITEM
    plus cited files x TOKENS_PER_FILE. An estimate from the issue's text alone — never a live context
    reading, and the wording that says so rides every print of it."""
    return size["items"] * TOKENS_PER_ITEM + size["files"] * TOKENS_PER_FILE


def zone_state(used: int | None, zone: int) -> str:
    """The zone words every seat and stats row prints: in-zone | near-edge (>= 80% of the zone) | over.
    No usage recorded is its own word — the zone reads spend, and spend needs the usage file."""
    if used is None:
        return "no usage"
    return "over" if used > zone else "near-edge" if used * 5 >= zone * 4 else "in-zone"  # exact integer math (#127): int(zone * 0.8) truncated and erred a token on non-round zones (80% of 7 is 5.6 — 5 in-zone, 6 near-edge)


# the Miller attention gate (#126), from the owner's vault kit `_AI/Skills/engenharia-de-atencao/miller-
# carga-cognitiva.md` (Fonte citada: Ciência = Miller 1956, "The Magical Number Seven, Plus or Minus Two";
# Cowan 2001 — memória de trabalho ~4±1 de foco real, 7±2 de teto). Kit rule, verbatim: META = 5,
# TETO DURO = 7, acima de 7 reprova. Each dimension is (meta, teto); the kit exports constants, so these
# are constants too — no per-repo override (out of scope per #126).
LIMITES = {"items": (5, 7), "files": (5, 7), "concepts": (1, 2)}

ADR_FORK = re.compile(r"\(([a-e])\)")


def miller_class(items: int, files: int, concepts: int) -> str:
    """Pure verdict of the Miller attention gate (#126): "verde" | "âmbar" | "vermelho" from the three
    attention counters against LIMITES — at or under every meta is verde, past a meta but at or under
    every ceiling is âmbar, past any ceiling is vermelho, and vermelho reproves."""
    counts = (("items", items), ("files", files), ("concepts", concepts))
    if any(n > LIMITES[d][1] for d, n in counts):
        return "vermelho"
    return "âmbar" if any(n > LIMITES[d][0] for d, n in counts) else "verde"


def miller_concepts(body: str) -> int:
    """The third counter of the Miller gate: the named ADR forks the body settles — the distinct
    `(a)`/`(b)`-style option markers in the `## ADR stub` section. No stub, no named fork: 0."""
    stub = section(body, "## ADR stub")
    return len({m.group(1) for m in ADR_FORK.finditer(stub)}) if stub else 0


def issue_size(body: str) -> dict:
    """#119: small | medium | large from the Done-when item count and the cited files — a small issue runs
    as one agent with no judge/fix phase (the SKILL's step 3 acts on the handoff's `Size:` line). #126 adds
    the Miller class to the same reading: same counters, one more verdict (`miller_class`)."""
    items = len(done_when(body) or [])
    files = {m.group(0) for m in SIZE_FILE.finditer(body)}
    size = "small" if items <= 2 and len(files) <= 3 else "large" if items >= 6 or len(files) >= 10 else "medium"
    return {"size": size, "items": items, "files": len(files),
            "miller": miller_class(items, len(files), miller_concepts(body))}


def size_note(size: dict, zone: int | None = None) -> str:
    """The handoff's `Size:` line: the classification, what it means for the pipeline, the Miller class
    (#126) and — when a zone is given — the fit of the crude context estimate (#121). The fit wording is
    always estimate wording; the line never claims to read a live context window."""
    pipe = {"small": "one agent, no judge/fix phase — the owner reviews the diff directly",
            "medium": "the full pipeline: implement, judge, fix only on a blocking finding",
            "large": "the full pipeline, and consider splitting the issue before dispatch"}[size["size"]]
    line = f"Size: {size['size']} ({size['items']} Done-when items, {size['files']} files cited) — {pipe}; " \
           f"Miller: {size['miller']}"
    if zone is None:
        return line
    est = zone_estimate(size)
    return line + f"; crude context estimate ~{est} tokens vs zone {zone} — " + \
        ("fits the zone" if est <= zone else "over the zone — split")


def refresh_size(body: str, zone: int | None = None) -> str:
    """The body with the Handoff's `Size:` line recomputed from the current Done when: the line prepare
    stamped can predate the owner's answers (`prepare` runs before `amend`), and a stale `small (0 items)`
    would route a four-item issue to one agent with no judge/fix (#120). Upserted in place, every other
    byte kept; a body without a Handoff is returned unchanged. The zone clause follows the same body."""
    lines = body.splitlines(keepends=True)
    start = next((i for i, l in enumerate(lines) if HANDOFF.match(l.rstrip("\r\n"))), None)
    if start is None:
        return body
    end = next((i for i in range(start + 1, len(lines)) if HEADING.match(lines[i])), len(lines))
    line = size_note(issue_size(body), zone)
    at = next((i for i in range(start + 1, end) if lines[i].startswith("Size: ")), None)
    if at is not None:
        lines[at] = line + "\n"
        return "".join(lines)
    sk = next((i for i in range(start + 1, end) if lines[i].startswith("Skills: ")), start)
    lines[sk + 1:sk + 1] = [line + "\n", "\n"]
    return "".join(lines)


def handoff_block(repo: Repo, iss: dict) -> str:
    """The facts half of a handoff, everything from `facts` on the repo: branch, worktree, base and sha,
    gate, skills (`.wave.json`'s `phases.agent_skills`, else the default stack), the non-negotiables and
    `Closes #N`. The judgement — the Done when, the file:line, the ADR — is never written here."""
    n = iss["number"]
    gate, skills = repo.gate(), agent_skills(repo)
    return "\n".join([
        "## Handoff",
        PREPARE_MARK, "",
        "```bash",
        f"git worktree add -b {branch_for(iss)} {repo.worktree(n)} origin/{repo.base}",
        f"cd {repo.worktree(n)}",
        "```", "",
        f"Base `origin/{repo.base}` at `{repo.origin_sha()}`. Gate:",
        "", "```bash", *gate, "```", "",
        "Skills: " + skill_list(skills), "",
        size_note(issue_size(iss.get("body") or ""), zone_of(repo)), "",
        "Non-negotiables: no AI attribution in commits or PRs; never `git gc --prune`, `git reflog expire`, "
        "`git stash`, `git reset --hard`, `git clean -f`, `git push --force*`, `git branch -D`, `rm -rf`; "
        "never merge — the owner merges; never touch the main checkout or a sibling worktree; "
        "evidence before assertions.", "",
        f"Closes #{n}", "",
    ])


def prepare_questions(body: str) -> list[tuple[str, str]]:
    """The judgement `prepare` cannot write, each with the exact question the orchestrator asks: the SKILL
    turns them into one AskUserQuestion per issue, the answer comes back through
    `wave amend <issue> --done-when <file>`. The tool proposes nothing here — proposing is inventing."""
    questions = []
    if done_when(body) is None:
        questions.append(("Done when",
                          "What must be observably true when this issue is done? Name 3-6 checks a stranger "
                          "can run, in the issue's own words (the answer is written with `wave amend`)."))
    if not has_evidence(body):
        questions.append(("evidence",
                          "Where does this change land? Name the `file:line` (or the file and the symbol) in "
                          "the current code you believe it touches."))
    if section(body, "## ADR stub") is None:
        questions.append(("ADR stub",
                          "Which design fork does this issue settle? Name both options and the recommendation, "
                          "so the PR can record the decision in three sentences."))
    return questions


def prepared_note(body: str) -> str:
    """The agent prompt's note on the issue's completeness: which sections the tool wrote (the marker says
    so) and which are missing, so the agent verifies its premises harder where the issue is thin."""
    wrote, lack = [], [g for g, _ in prepare_questions(body)]
    if PREPARE_MARK in body:
        wrote.append("Handoff (branch, worktree, base, gate, skills — written by `wave prepare`)")
    if not (wrote or lack):
        return ""
    out = []
    if wrote:
        out.append("Escrito pela ferramenta: " + "; ".join(wrote) + ".")
    if lack:
        out.append("Falta na issue, e o orquestrador já perguntou: " + ", ".join(lack)
                   + " — onde a issue é fina, verifique cada premissa duas vezes antes de agir.")
    return "\n".join(out)


def prepare_issue(repo: Repo, n: int, comment_gaps: bool = False) -> tuple[dict, str, list[tuple[str, str]]]:
    """The facts of a handoff written into the issue's body (`## Handoff` appended, or an existing one
    replaced in place with every other byte kept), the judgement it cannot write returned as questions,
    and — only when `comment_gaps` opts in — once, when judgement is missing, a comment naming the gap
    (#151: a public comment is a publication; the trail already lives in the body and in the questions).
    A parent is refused at the door: parents are never dispatched, so none ever receives a Handoff
    (`lint` stays as the second net). Returns the refreshed issue, what happened to the body
    (appended | updated | current) and the questions."""
    repo.fetch()
    iss = repo.issue(n)
    subs = repo.sub_issues(n)
    if subs:
        raise SystemExit(f"PREPARE-PARENT: {key(repo, n)} is a parent ({len(subs)} sub-issues); "
                         "parents are never dispatched")
    body = iss.get("body") or ""
    new = insert_section(body, HANDOFF, handoff_block(repo, iss))
    what = ("appended" if not any(HANDOFF.match(l) for l in body.splitlines())
            else "current" if new == body else "updated")
    if new != body:
        edit_issue_body(repo, n, body, new)
    gaps = prepare_questions(new)
    if gaps and comment_gaps:
        comments = repo.api(f"repos/{repo.slug}/issues/{n}/comments?per_page=100", paginate=True) or []
        if not any(PREPARE_COMMENT in (c.get("body") or "") for c in comments):
            repo.gh(["issue", "comment", str(n), "-R", repo.slug,
                     "--body", f"{PREPARE_COMMENT}: the facts are in the body; still needing a human: "
                               + ", ".join(g for g, _ in gaps) + "."])
    iss["body"] = new
    return iss, what, gaps


def cmd_prepare(default: Repo | None, a):
    for ref in a.issues:
        repo, n = parse_ref(ref, default)
        opt_in = a.comment_gaps or bool(repo.cfg.get("prepare_comments"))
        iss, what, gaps = prepare_issue(repo, n, comment_gaps=opt_in)
        print(f"{key(repo, n)}: " + {"appended": "Handoff appended to the body",
                                     "updated": "Handoff updated in place in the body",
                                     "current": "Handoff already current — nothing written"}[what]
              + f" (branch {branch_for(iss)}, worktree {repo.worktree(n)}, base {repo.base} @ {repo.origin_sha()})")
        print(f"  {size_note(issue_size(iss.get('body') or ''), zone_of(repo))}")
        if not gaps:
            print("  nothing to ask: the issue carries its own judgement")
        else:
            print(f"  {len(gaps)} thing(s) the tool cannot write — one question each, for the orchestrator to ask:")
            for g, q in gaps:
                print(f"    {g}: {q}")
            print("  commented on the issue: the gap trail (once; the next run writes nothing)"
                  if opt_in else "  no comment posted: the gap trail is opt-in (--comment-gaps)")


def cmd_amend(default: Repo | None, a):
    """Write the owner's answered criteria into the issue once: `wave amend <issue> --done-when <file>`."""
    repo, n = parse_ref(a.issue, default)
    try:
        text = Path(a.done_when).read_text()
    except OSError as e:
        print(f"amend refused: cannot read {a.done_when}: {e.strerror or e}", file=sys.stderr)
        sys.exit(2)
    items = [l for l in text.splitlines() if l.strip()]
    bad = [l for l in items if not ITEM.match(l)]
    if not items or bad:
        for l in bad[:3]:
            print(f"  not an item: {l}", file=sys.stderr)
        print(f"amend refused: every line of {a.done_when} must be a `- [ ] item`", file=sys.stderr)
        sys.exit(2)
    body = repo.issue(n).get("body") or ""
    try:
        new = with_done_when(body, "\n".join(items))
    except ValueError as e:
        print(f"amend refused: {key(repo, n)}: {e}", file=sys.stderr)
        sys.exit(2)
    new = refresh_size(new, zone_of(repo))  # the Size the handoff stamped may predate these answers: routing reads it (#120)
    edit_issue_body(repo, n, body, new)
    print(f"{key(repo, n)}: Done-when written ({len(items)} item(s)); verify can now compare the PR's ledger")


# ---------------------------------------------------------------- release

SEMVER = re.compile(r"\d+\.\d+\.\d+")
MANIFEST_VERSION = re.compile(r'("version"\s*:\s*")[^"]*(")')


def semver(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.lstrip("v").split("."))


def release_refuse(code: str, why: str):
    print(f"{code}: {why}", file=sys.stderr)
    sys.exit(1)


def release_notes(repo: Repo, tag: str | None) -> list[str]:
    """One line per PR merged into origin/<base> since `tag`: a merge commit's first body line, or a squash subject ending `(#N)`."""
    span = f"{tag}..origin/{repo.base}" if tag else f"origin/{repo.base}"
    log = repo.git(["log", "--first-parent", "--format=%s%x1f%b%x1e", span])
    notes = []
    for rec in log.split("\x1e"):
        subject, _, body = rec.strip().partition("\x1f")
        m = re.match(r"Merge pull request #(\d+)", subject)
        title = next((l.strip() for l in body.splitlines() if l.strip()), subject) if m else subject
        sq = re.search(r"\(#(\d+)\)$", subject)
        if m or sq:
            notes.append(f"- {title} (#{(m or sq).group(1)})" if m else f"- {title}")
    return notes


def cmd_release(default: Repo | None, a):
    """Prepare a release and stop: bump both manifests on release/<version>, open the PR with the notes. Merge, tag and the GitHub release stay the owner's."""
    if default is None:
        release_refuse("RELEASE-NO-REPO", "not inside a git checkout; run it in the plugin's checkout or pass --repo <path>")
    repo, v = default, a.version.lstrip("v")
    if not SEMVER.fullmatch(v):
        release_refuse("RELEASE-BAD-VERSION", f"`{a.version}` is not X.Y.Z")
    # the manifests this repo declares `serial` (its own release-owned files): a repo that does not declare them is another repo's workspace
    manifests = [repo.root / f for f in repo.cfg.get("serial", []) if fnmatch(f, ".claude-plugin/*.json") and (repo.root / f).is_file()]
    if not manifests:
        release_refuse("RELEASE-WRONG-WORKSPACE", f"{repo.slug} at {repo.root} declares no .claude-plugin/*.json in .wave.json `serial`: not this plugin's workspace")
    dirty = repo.git(["status", "--porcelain"]).strip()
    if dirty:
        release_refuse("RELEASE-DIRTY-TREE", f"{repo.root} has uncommitted changes; commit or move them first:\n{dirty}")
    repo.git(["fetch", "origin", "--tags"])
    tags = [t for t in repo.git(["tag", "--list", "v[0-9]*.[0-9]*.[0-9]*"]).split() if SEMVER.fullmatch(t[1:])]
    last = max(tags, key=semver, default=None)
    if last and semver(v) <= semver(last):
        release_refuse("RELEASE-VERSION-NOT-NEWER", f"{v} is not greater than the last tag {last}")
    branch = f"release/{v}"
    if repo.git_ok(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"])[0] or repo.git(["ls-remote", "--heads", "origin", branch]).strip():
        release_refuse("RELEASE-BRANCH-EXISTS", f"{branch} already exists, locally or on origin (a half-finished run keeps it: see RELEASE-INCOMPLETE); the owner decides what happens to it")
    changes = []
    for p in manifests:
        rel = p.relative_to(repo.root).as_posix()
        ok, old = repo.git_ok(["show", f"origin/{repo.base}:{rel}"])
        if not ok:
            release_refuse("RELEASE-WRONG-WORKSPACE", f"{rel} is not on origin/{repo.base}: {old.strip()}")
        new, n = MANIFEST_VERSION.subn(rf"\g<1>{v}\g<2>", old)
        if n != 1:
            release_refuse("RELEASE-WRONG-WORKSPACE", f"{rel} has {n} version fields; expected exactly one")
        changes.append((rel, old, new))
    notes = release_notes(repo, last)
    title = f"Release {v}: {len(notes)} change(s) since {last or 'the start'}"
    body = f"Release {v}.\n\n## Notes\n\n" + ("\n".join(notes) or "- (no PRs merged since the last tag)") + "\n"
    if a.dry_run:
        print(f"[dry-run] branch: {branch} (from origin/{repo.base}); PR: {title}\n")
        for rel, old, new in changes:
            sys.stdout.writelines(difflib.unified_diff(old.splitlines(True), new.splitlines(True), f"a/{rel}", f"b/{rel}"))
        print(f"\nNotes draft:\n{body}\nNothing written.")
        return
    start = repo.git(["rev-parse", "--abbrev-ref", "HEAD"]).strip()
    back = ["switch", start]
    if start == "HEAD":  # detached: come back to the commit, which `switch` takes only with --detach
        back = ["switch", "--detach", repo.git(["rev-parse", "HEAD"]).strip()]
    repo.git(["switch", "-c", branch, f"origin/{repo.base}"])
    committed, err = False, None
    try:
        for rel, _, new in changes:
            (repo.root / rel).write_text(new)
        repo.git(["add", *[c[0] for c in changes]])
        repo.git(["commit", "-m", f"Release {v}"])
        committed = True
        repo.git(["push", "-u", "origin", branch])
        url = repo.gh(["pr", "create", "-R", repo.slug, "--base", repo.base, "--head", branch, "--title", title, "--body", body]).strip()
    except (SystemExit, OSError, KeyboardInterrupt) as e:
        err = e
    if not committed:  # take back our own writes (the tree was clean at the start) so nothing dirty rides back to the owner's branch
        repo.git_ok(["restore", "--staged", "--", *[c[0] for c in changes]])
        for rel, old, _ in changes:
            try:
                (repo.root / rel).write_text(old)
            except OSError:  # a file we could not write is a file we did not change
                pass
    back_ok, back_out = repo.git_ok(back)
    note = "" if back_ok else (f"\nRELEASE-RESTORE-FAILED: could not return to where you started ({back_out.strip()}); "
                               f"you are on {branch}: `git {' '.join(back)}`")
    if err:
        # the branch is kept (the tool never deletes one): the next run says RELEASE-BRANCH-EXISTS, this says how to finish by hand
        how = (f"{branch} holds the bump and is kept; finish with `git push -u origin {branch}` then "
               f"`gh pr create -R {repo.slug} --base {repo.base} --head {branch} --title '{title}'`, or drop the branch yourself and re-run" if committed else
               f"nothing was committed and the manifests are back as they were; {branch} is an empty branch: drop it (`git branch -d {branch}`) and re-run once the commit works")
        release_refuse("RELEASE-INCOMPLETE", f"{str(err) or type(err).__name__}\n{how}{note}")
    if note:
        print(note.strip(), file=sys.stderr)
    print(f"{url}\n\nStopped here. Yours: review the notes, merge, then\n  git tag v{v} <merge commit> && git push origin v{v}\n  gh release create v{v} --notes-file <notes>")


# ---------------------------------------------------------------- why / doctor

def cmd_why(default: Repo | None, a):
    for ref in a.refs:
        repo, n = parse_ref(ref, default, read=True)
        iss = repo.issue(n)
        prem = premises_for(repo, n)
        print(f"{key(repo, n)} — {iss['title']}")
        for text, ok, ev in prem:
            print(f"  {'✓' if ok else '✗'} {text}: {ev}")
        ready = all(ok for _, ok, _ in prem)
        print("  ∴ " + ("READY — every premise holds" if ready else "NOT READY — the first ✗ is the reason") + "\n")


def cmd_agents(default: Repo | None, a):
    """Every issue worktree of the repo with what its files and its processes say about its agent."""
    if default is None:
        raise SystemExit("run inside a repo checkout, or pass --repo")
    transcripts = getattr(a, "transcripts", None)
    if getattr(a, "watch", False):
        interval = every_seconds(getattr(a, "every", None) or "5m")
        once = getattr(a, "once", False)
        told: set[tuple[int, str]] = set()
        while True:  # the watchdog the orchestrator arms in the background: `--once` ends it at the first
            try:  # hit (its ending is the notification); plain --watch reports each NEW hit once and keeps
                # polling — one false hit never consumes it (#140), and GitHub is re-asked every cycle
                default.refresh_prs()  # so a PR opened mid-watch is seen at the next poll (#115)
                bad = stalled_agents(default, transcripts=transcripts)
            except (Exception, SystemExit) as e:  # sh raises SystemExit on a bounced git call; log it and keep polling — never a crash that reads like a stall
                print(f"  ! probe failed, still watching: {type(e).__name__}: {e}")
                time.sleep(interval)
                continue
            if bad:
                fresh = [r for r in bad if (r["issue"], agent_verdict(r)) not in told]
                for r in fresh:
                    told.add((r["issue"], agent_verdict(r)))
                    print("\n".join(wake_lines(default, r)))
                if once and bad:
                    raise SystemExit(1)
            time.sleep(interval)
    rows = agent_rows(default, transcripts)
    if getattr(a, "check", False):
        bad = stalled_agents(default, rows=rows)
        if not bad:
            print(f"no stalled or likely dead agent among {len(rows)} worktree(s) — `wave agents --watch` arms this as a watchdog")
            return
        for r in bad:
            print("\n".join(wake_lines(default, r)))
        raise SystemExit(1)
    zone = zone_or_none(default)  # diagnostics never refuse on config; an invalid value carries no zone clause
    print(f"{len(rows)} worktree(s) of {default.slug} — working < {WORKING_MIN} min since the newest change, quiet turns stalled (no process) up to {DEAD_MIN}, then likely dead unless a PR is open")
    for r in sorted(rows, key=lambda x: x["issue"]):
        z = f"zone: {zone_state(tokens_used(Path(r['worktree'])), zone)} (estimate)   " if zone else ""
        print(f"  {key(default, r['issue']):<24} {Path(r['worktree']).name:<20} "
              f"dispatched {'?' if r['age_min'] is None else r['age_min']} min ago   changed {r['idle_min']} min ago   "
              f"{'PR #' + str(r['pr']) if r['pr'] else 'no PR':<8} {r['state']:<9} {z}{agent_verdict(r)}"
              + (f"   last: {m}" if (m := last_milestone(default, r['issue'])) else ""))


def pinned_destination(g: str) -> bool:
    """A literal simulator pin: `id=` or `-destination` naming a concrete device, not a `{SEAT}` placeholder."""
    if re.search(r"\bid=(?!\s*\{)", g):
        return True
    arg = re.search(r"-destination\s+(\"[^\"]*\"|'[^']*'|\S+)", g)
    return bool(arg and "{" not in arg.group(1))


def cmd_doctor(default: Repo | None, a) -> None:
    """Preflight. Every ✗ is a mistake that dispatch would otherwise let happen."""
    checks: list[tuple[str, bool, str, bool]] = []  # (text, ok, evidence, hard)
    ok, out = sh_ok(["gh", "auth", "status"])
    checks.append(("gh is logged in", ok, (out.strip().splitlines() or [""])[0].strip(), True))
    ok, out = sh_ok(["git", "--version"])
    v = re.search(r"(\d+)\.(\d+)", out)
    checks.append(("git >= 2.38 (merge-tree --write-tree)", bool(v) and (int(v.group(1)), int(v.group(2))) >= (2, 38), out.strip(), True))
    checks.append(("codegraph on PATH (optional)", sh_ok(["which", "codegraph"])[0],
                   "agents index their worktree with it — install with `npm install -g @colbymchenry/codegraph`", False))
    if a.batch > MAX_BATCH:
        checks.append((f"batch of {a.batch} is at most {MAX_BATCH}", False,
                       "eleven parallel agents once hit the rate limit (3 of 11 killed) and one killed mid-build left a crate "
                       "half-extracted in the shared cargo cache — batch 4, and `wave dispatch --warm` to download once", False))
    if default is None:
        reg = load_registry()
        checks.append(("inside a registered repo", False,
                       f"the registry ({REGISTRY}) lists {len(reg['repos'])} repo(s): {', '.join(sorted(reg['repos'])) or 'none'}; "
                       f"search paths: {', '.join(reg['search_paths'])} — run from a checkout or pass --repo; "
                       "an owner/name#N ref to a repo you do not have is cloned into the first search path", True))
    else:
        r = default
        dirty = r.git(["status", "--porcelain", "--untracked-files=no"]).strip()
        untracked = r.git(["status", "--porcelain", "--untracked-files=all"]).count("?? ")
        checks.append((f"main checkout `{r.root.name}` has no tracked changes (you never work there)", not dirty,
                       (f"{len(dirty.splitlines())} modified path(s)" if dirty else "clean") + (f", {untracked} untracked (fine)" if untracked else ""), True))
        r.fetch()  # first: the gate, protected paths and CI checks below read origin/<base>'s .wave.json
        if r.remote_cfg is None:
            checks.append((f"main checkout's `.wave.json` matches origin/{r.base}'s", True,
                           f"no copy on origin/{r.base}, the working tree's is used" if r.local_cfg is not None else f"no `.wave.json` on origin/{r.base} or in the working tree", False))
        else:
            differs = sorted(k for k in {*(r.local_cfg or {}), *r.remote_cfg} if (r.local_cfg or {}).get(k) != r.remote_cfg.get(k))
            checks.append((f"main checkout's `.wave.json` matches origin/{r.base}'s", not differs,
                           (f"differs in {', '.join(differs)} — the main checkout is behind; prompts use origin/{r.base}'s" if r.local_cfg is not None
                            else f"the main checkout has none; prompts use origin/{r.base}'s") if differs else "same", False))
        first_run = unconfirmed(r)
        if first_run:  # the wizard, run automatically on a repo seen for the first time: the proposal is
            prop = init_proposal(r)  # printed, the answer stays the owner's — the script never asks
            print(render_proposal(r, prop))
            pf = r.handoffs / "init-proposal.json"
            if not pf.exists():  # a proposal the SKILL may have edited is never clobbered by an auto-run
                pf = write_proposal_file(r, prop)
            print(f"  (first run in this repo: the proposal above is the one question — `wave init --yes` accepts it, "
                  f"or edit {pf} and `wave init --from {pf}`; answered once, never asked again)")
        gate = r.gate()
        if gate and not gate[0].startswith("<"):
            checks.append(("gate is declared and real", True, " && ".join(gate), True))
        else:
            checks.append(("gate is declared and real", False,
                           "the proposal above is what `wave init --yes` would write for it — answer it first" if first_run else
                           "no gate found; the repo answered init without one — `wave init --again` re-proposes, "
                           "`wave repos add . --gate ...` declares one", True))
        reg_gate, declared = r.entry.get("gate"), (r.remote_cfg if r.remote_cfg is not None else r.local_cfg or {}).get("gate")
        if isinstance(reg_gate, list) and reg_gate and isinstance(declared, list) and declared \
                and reg_gate != declared and not r.entry.get("gate_explicit"):
            checks.append(("the registry gate is the repo's own declaration", False,
                           f"the registry runs `{' && '.join(reg_gate)}`, `.wave.json` declares `{' && '.join(declared)}` — "
                           f"agents get the repo's declaration; remove `gate` from the registry entry in {REGISTRY}, "
                           "or re-run `wave repos add . --gate ...` to override it on purpose", True))
        if first_run:
            checks.append(("first run confirmed (init)", False, "nothing accepted yet — the proposal above", False))
        for action in r.ci_gate()[1]:
            checks.append((f"CI runs `{action}` and the gate does not", False, "if it is a gate step, declare its command in `.wave.json`; then add it to `ignore_actions`", False))
        for cmd, where in doc_commands(r.root):
            if cmd not in gate:
                checks.append((f"`{where}` names `{cmd}` and the gate does not", False,
                               "if it is a gate step, declare it in `.wave.json`'s gate", False))
        if getattr(a, "batch", 1) > 1:
            pins = [g for g in r.gate() if pinned_destination(g)]
            if pins:
                checks.append((f"batch of {getattr(a, 'batch', 1)} over a gate that pins a simulator destination",
                               False,
                               "; ".join(g.strip() for g in pins)
                               + " — two agents would share one simulator; declare `resources` in `.wave.json` "
                               "and write the gate as `… id={SIMULATOR} …` — dispatch substitutes each agent's own seat",
                               False))
        hooks = r.profile()["hooks"]
        if hooks:
            broken = [h for h in hooks if not h["ok"]]
            checks.append((f"the repo's own hooks can run ({len(hooks)})", not broken,
                           "; ".join(f"{h['path']}: {h['why']}" for h in broken)
                           or ", ".join(h["path"] for h in hooks), False))
        for role in ROLES if r.cfg.get("providers") is not None else ():  # no `providers` key: auto, never a failure
            try:
                got = resolve_role(r.cfg, role, strict_auto=False)
                checks.append((f"provider for `{role}` is installed", True,
                               f"{got['name']} at {got['path']}" if got else "auto: none installed — the host's own agents", True))
            except SystemExit as e:  # a named provider that cannot run: the ✗ names it (PROVIDER-*), `wave providers` shows all
                checks.append((f"provider for `{role}` is installed", False, str(e), True))
        checks.append(("protected paths declared", bool(r.protected), ", ".join(r.protected) or "none: verify cannot guard anything — `repos add . --protected <paths>`", False))
        hstate, hwhys = guard_scan(r.root)

        def hbucket(st_wanted: str) -> list[str]:  # winner entries and notes alike: a lookalike or a dead
            out = []                                # entry in one file is named even when the guard runs elsewhere (#114)
            for n, (st, d, _files, notes) in hstate.items():
                hits = [f"{nd} [{nst}]" for nst, nd, _ in notes if nst == st_wanted]
                if st == st_wanted:
                    hits.append(f"{d} [{st_wanted}]" if d else st_wanted)
                if hits:
                    out.append(f"{n} -> {'; '.join(hits)}")
            return sorted(out)

        hbroken = sorted(n for n, (st, _, _, notes) in hstate.items()
                         if st == "broken" or any(nst == "broken" for nst, _, _ in notes))
        hgone = hbucket("missing target")
        hunsafe = hbucket("untrusted")
        hmissing = sorted(n for n, (st, _, _, _) in hstate.items() if st == "missing")
        hactive_files = sorted({f for st, _, fs, _n in hstate.values() if st == "active" for f in fs})
        hsum = f"{sum(st == 'active' for st, _, _, _n in hstate.values())}/{len(GUARD_HOOKS)} active"
        if hactive_files:
            hsum += f" ({', '.join(hactive_files)})"
        if hwhys:
            hsum += f", {', '.join(hwhys)}"
        if hmissing:
            hsum += f", missing: {', '.join(hmissing)} — `wave hooks install`"
        if hgone:
            hsum += f", missing target: {'; '.join(hgone)} — the plugin moved, `wave hooks install`"
        if hunsafe:
            hsum += f", untrusted (not the plugin's guards.py, not run): {'; '.join(hunsafe)} — `wave hooks install`"
        if hbroken:
            hsum += f", broken: {', '.join(hbroken)}"
        checks.append(("guard hooks installed", not (hwhys or hmissing or hgone or hunsafe or hbroken), hsum, False))
        alive, dead, stale, exhausted, unknown, unsaved = [], [], [], [], [], []
        for wt, branch, n in issue_worktrees(r):
            rec = worktree_state(r, wt, branch, n)
            lv = {**rec, "verdict": agent_verdict(rec)}
            if rec["state"] in ("merged", "empty"):
                stale.append((wt.name, du_kb(wt)))  # merged, or never dispatched, pushed, committed or edited: leftovers, `wave cleanup`
            elif lv["verdict"] == "unknown":   # gh failed: neither alive nor dead is known
                unknown.append(wt.name)
            elif rec["pr_state"] == "MERGED":  # dirt or an unpushed head behind a merged PR: not an agent, not for dispatch
                unsaved.append(f"{wt.name} (PR #{rec['pr']} merged, {rec['state']})")
            elif no_progress(rec["stamp"]) >= RETRY_CEILING:
                exhausted.append((wt, n))      # past the retry ceiling: dispatch refuses it, the sweep escalates
            elif lv["verdict"] != "done":      # unmerged work with no open PR: an agent at work, or one that died
                (dead if lv["verdict"] == "likely dead" else alive).append((wt.name, n, lv))
        checks.append(("agents at work (unmerged worktree, no PR yet)", True,
                       ", ".join(f"{name} {lv['verdict']} ({lv['idle_min']} min)" for name, _, lv in alive) or "none", False))
        checks.append((f"no agent likely dead (no PR, nothing changed for more than {DEAD_MIN} min)", not dead,
                       (", ".join(f"{name} ({lv['idle_min']} min)" for name, _, lv in dead)
                        + " — resume the agent with `SendMessage` to its id, or "
                        + ", ".join(f"`wave dispatch {n} --force --respawn`" for _, n, _ in dead)
                        + " to start over on top of what is there (`wake_lines` says the same)") if dead else "none", False))
        checks.append(("no unsaved work behind a merged PR (dirty or unpushed)", not unsaved,
                       ", ".join(unsaved) + " — commit and push it, or discard it by hand; `wave cleanup` keeps these" if unsaved else "none", False))
        checks.append(("every worktree's PR state could be read (gh answered)", not unknown,
                       (", ".join(unknown) + " — unknown, so none is called dead and `wave cleanup` removes none; check `gh auth status`") if unknown else "yes", False))
        checks.append((f"no agent past the retry ceiling ({RETRY_CEILING} no-progress dispatches)", not exhausted,
                       ", ".join(f"{wt.name} ({stamp_of(wt).get('resumes')} resumes, {stamp_of(wt).get('respawns', 0)} respawns, "
                                 f"changed {liveness(r, n, wt)['idle_min']} min ago) — "
                                 "dispatch refuses it; `wave sweep <epic> --fix` escalates" for wt, n in exhausted)
                       if exhausted else "none", False))
        if getattr(a, "epic", None):
            er, en = parse_ref(a.epic, r)
            found = sweep_epic(tree(er, en))
            checks.append((f"state sweep of {key(er, en)} (claimed done and closed leaves, against merged PRs)", not found,
                           "; ".join(f"{f['key']} {f['kind']}" for f in found) or "clean", False))
        checks.append(("no leftover worktrees (merged or empty)", not stale,
                       (", ".join(nm for nm, _ in stale) + f" — {fmt_kb(sum(kb for _, kb in stale))} total — `wave cleanup`") if stale else "none", False))
        gate_left = [w for w in re.findall(r"^worktree (.+)$", r.git(["worktree", "list", "--porcelain"]), re.M) if Path(w).name.startswith(CHAIN_GATE_PREFIX)]
        checks.append(("no leftover chain-gate worktree (an interrupted `order --run-gate`)", not gate_left,
                       "; ".join(f"leftover {w} — `git worktree remove --force {w}` (`git worktree prune` if the directory is gone)" for w in gate_left) or "none", False))
        if (r.root / "Cargo.lock").exists():
            home = cargo_home()
            checked, broken = broken_crates(r.root, home)
            moved = []
            quarantine = CONFIG_DIR / "quarantine"
            for d, _, _ in (broken if getattr(a, "fix_cache", False) else []):  # moved aside, never deleted: cargo re-extracts it
                dest = quarantine / f"{d.name}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
                try:
                    quarantine.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(d), str(dest))
                    moved.append(f"moved {d.name} to {dest}")
                except OSError as e:  # the crate stays listed as broken, with why it could not be moved
                    moved.append(f"could not move {d.name} to {dest}: {e}")
            broken = [b for b in broken if b[0].exists()]
            if broken:
                ev = ("; ".join([m for m in moved if m.startswith("could not")]
                                + [f"{d.name} is missing {len(m)} of {n} files ({', '.join(m[:3])}{', …' if len(m) > 3 else ''})" for d, m, n in broken])
                      + f" — every fresh build fails inside it; `wave doctor --fix-cache` moves it to {quarantine} and cargo re-extracts it from the checksummed .crate")
            else:
                ev = "; ".join(moved + [f"{checked} extracted crate(s) match their archives in {home / 'registry'}"])
            checks.append(("cargo cache holds every crate Cargo.lock names whole", not broken, ev, True))
        okdu, du = sh_ok(["du", "-sk", str(r.root / "target")]) if (r.root / "target").exists() else (False, "")
        build_kb = int(du.split()[0]) if okdu and du.split() else 0
        st = os.statvfs(r.root)
        free_kb = st.f_bavail * st.f_frsize // 1024
        need_kb = build_kb * a.batch
        checks.append((f"disk for {a.batch} parallel builds", free_kb > need_kb * 1.2 or build_kb == 0,
                       f"free {free_kb // 1024 // 1024} GB, one build ≈ {build_kb // 1024} MB, need ≈ {need_kb // 1024} MB", True))
    for text, ok, ev, hard in checks:
        print(f"  {'✓' if ok else ('✗' if hard else '!')} {text}: {ev}")
    hard_fail = [c for c in checks if not c[1] and c[3]]
    print("  ∴ " + ("fit to dispatch" if not hard_fail else f"NOT fit — {len(hard_fail)} hard failure(s) above; fix them, do not dispatch"))
    if hard_fail:
        sys.exit(1)


# ---------------------------------------------------------------- guard hooks

HOOKS_SCRIPT = HERE.parent / "hooks" / "guards.py"
GUARD_HOOKS = [
    # (name, PreToolUse matcher, what it denies) — the prose of templates/agent.md, made environmental
    ("attribution", "Bash", "an AI attribution line in a commit or PR-body command"),
    ("forbidden-git", "Bash", "a destructive git command (gc --prune, reflog expire, stash, reset --hard, clean -f, push --force, branch -D, rm -rf)"),
    ("secret-read", "Bash", "printing the contents of a secret file (the registry's repos.json, .env, credentials, auth.json)"),
    ("dispatch-contract", "Task", "an Agent dispatch whose prompt lacks the contract sections (where, task, gate, delivery, Done when)"),
    ("background-gate", "Bash", "a backgrounded Bash call inside a dispatch worktree (the gate runs in foreground; an ended turn never wakes up)"),
]


def guard_command(name: str) -> str:
    return f"python3 {HOOKS_SCRIPT} {name}"


def load_settings(path: Path) -> tuple[dict | None, str | None]:
    """(settings, why not): {} when the file does not exist yet, None when it cannot be used as a base."""
    try:
        raw = path.read_text()
    except FileNotFoundError:
        return {}, None
    except OSError as e:
        return None, f"cannot be read ({e})"
    try:
        data = json.loads(raw)
    except ValueError as e:
        return None, f"does not parse ({e})"
    return (data, None) if isinstance(data, dict) else (None, "is not a JSON object")


def guard_sources(root: Path) -> list[tuple[Path, str]]:
    """The settings files guard hooks may live in — the repo's shared and local file, then the user's home
    config (#114). status/doctor read all three and say which file each guard is in; install writes the
    local one by default: per-user, outside git, never an absolute path in a versioned file."""
    return [(root / ".claude" / "settings.json", ".claude/settings.json"),
            (root / ".claude" / "settings.local.json", ".claude/settings.local.json"),
            (Path.home() / ".claude" / "settings.json", "~/.claude/settings.json")]


GUARD_STATE_RANK = ["active", "broken", "untrusted", "missing target", "missing"]


def guard_scan(root: Path) -> tuple[dict[str, tuple[str, str, list[str], list[tuple[str, str, str]]]], list[str]]:
    """Per guard across every file in guard_sources: (state, detail, files, notes) — the best state wins, so a
    guard running from any file reads active and `files` names where its running entries live; `notes` carry
    every non-missing entry that lost the ranking (`detail (file)` + state), so a lookalike or a dead entry in
    one file is named even when the guard also runs from another (#114). Second item: the files that exist but
    cannot be read, as `<label> <why>`."""
    found: dict[str, list[tuple[str, str, str]]] = {name: [] for name, _, _ in GUARD_HOOKS}
    whys: list[str] = []
    for path, label in guard_sources(root):
        data, why = load_settings(path)
        if why:
            whys.append(f"{label} {why}")
        for name, (st, detail) in guard_health(guard_entries(data, root) if data is not None else {}, root).items():
            if st != "missing":
                found[name].append((st, f"{detail} ({label})" if detail else "", label))
    out: dict[str, tuple[str, str, list[str], list[tuple[str, str, str]]]] = {}
    for name, items in found.items():
        if not items:
            out[name] = ("missing", "", [], [])
            continue
        win = min(GUARD_STATE_RANK.index(st) for st, _, _ in items)
        st = GUARD_STATE_RANK[win]
        out[name] = (st,
                     "; ".join(d for s, d, _ in items if s == st and d),
                     [lb for s, _, lb in items if s == st],
                     [(s, d, lb) for s, d, lb in items if s != st])
    return out, whys


def trusted_files(root: Path, skip: Path) -> dict[str, list[str]]:
    """Per guard, the settings files other than `skip` whose entry for it is trusted (#114): what install
    must not duplicate, and what `install --check` reports instead of a target it would write."""
    out: dict[str, list[str]] = {}
    for path, label in guard_sources(root):
        if path == skip:
            continue
        data, _ = load_settings(path)
        if data is None:
            continue
        for name, es in guard_entries(data, root).items():
            if any(entry_verdict(root, e[2], e[3]) == "trusted" for e in es):
                out.setdefault(name, []).append(label)
    return out


def ensure_local_ignored(root: Path, rel: str, apply: bool = True) -> str:
    """Keep the local settings out of git without ever dirtying the checkout (#114). The ignore line goes
    into .gitignore when that cannot mark the checkout dirty (already there, or an untracked file being
    drafted); a tracked .gitignore — and a repo with none — never get a write: the line lands in
    .git/info/exclude and the note says plainly the file is not in .gitignore."""
    gi = root / ".gitignore"
    if gi.is_file() and rel in gi.read_text().splitlines():
        return f"ignored: {rel} is already in .gitignore"
    tracked = gi.is_file() and sh_ok(["git", "ls-files", "--error-unmatch", ".gitignore"], cwd=root)[0]
    if tracked:
        why = ".gitignore is tracked — editing it would dirty the checkout"
    elif gi.is_file():
        if apply:
            text = gi.read_text()
            gi.write_text(text + ("" if text.endswith("\n") else "\n") + f"{rel}\n")
        return f"ignored: added {rel} to .gitignore (the file is untracked — commit it or the checkout keeps showing it)"
    else:
        why = "there is no .gitignore"
    gd = root / ".git"
    if sh_ok(["git", "rev-parse", "--git-dir"], cwd=root)[0]:
        out = run(["git", "rev-parse", "--git-dir"], cwd=root)[1].strip()
        gd = Path(out) if Path(out).is_absolute() else root / out
    if apply:
        (gd / "info").mkdir(parents=True, exist_ok=True)
        exc = gd / "info" / "exclude"
        lines = exc.read_text().splitlines() if exc.is_file() else []
        if rel not in lines:
            exc.write_text("".join(l + "\n" for l in lines) + f"{rel}\n")
    return (f"! {rel} is NOT in .gitignore ({why}); ignored via {gd / 'info' / 'exclude'} — the checkout stays "
            f"clean; add `{rel}` to a committed .gitignore if you want it shared")


def guard_entries(data: dict, root: Path) -> dict[str, list[tuple[str, str, Path, bool]]]:
    """Per guard, the settings entries that run it: (command, path as written, path resolved, project-relative).
    Reading is all this does: the file is the repo's, so nothing it names is run, and no env var is expanded —
    `$CLAUDE_PROJECT_DIR` is read as the project root, whatever the environment says."""
    found: dict[str, list[tuple[str, str, Path, bool]]] = {}
    blocks = data.get("hooks") or {}
    if not isinstance(blocks, dict):
        return found
    for b in blocks.get("PreToolUse") or []:
        for h in (b.get("hooks") or []) if isinstance(b, dict) else []:
            try:
                parts = shlex.split(h.get("command") or "") if isinstance(h, dict) else []
            except ValueError:
                continue
            if len(parts) != 3 or parts[0] != "python3" or parts[2] not in {n for n, _, _ in GUARD_HOOKS} or Path(parts[1]).name != "guards.py":
                continue
            written = parts[1]
            rel = "CLAUDE_PROJECT_DIR" in written
            path = Path(written.replace("${CLAUDE_PROJECT_DIR}", str(root)).replace("$CLAUDE_PROJECT_DIR", str(root))) if rel else Path(written)
            found.setdefault(parts[2], []).append((h["command"], written, path, rel))
    return found


def entry_verdict(root: Path, path: Path, rel: bool) -> str:
    """gone | trusted | untrusted. Trusted is the plugin's own HOOKS_SCRIPT, or the project's hooks/guards.py with
    the very same bytes; any other file that exists is only ever reported."""
    if not path.is_file():
        return "gone"
    if path.resolve() == HOOKS_SCRIPT.resolve():
        return "trusted"
    try:
        if rel and path == root / "hooks" / "guards.py" and HOOKS_SCRIPT.is_file() \
                and hashlib.sha256(path.read_bytes()).digest() == hashlib.sha256(HOOKS_SCRIPT.read_bytes()).digest():
            return "trusted"
    except OSError:
        pass  # exists but cannot be read: cannot be vouched for
    return "untrusted"


def guard_health(entries: dict[str, list[tuple[str, str, Path, bool]]], root: Path) -> dict[str, tuple[str, str]]:
    """name -> (state, detail): active | broken (the plugin's guards.py fails its ping) | untrusted (a guards.py we do not vouch
    for, never run) | missing target (every recorded path is gone) | missing. Only HOOKS_SCRIPT is ever executed."""
    out = {}
    for name, _, _ in GUARD_HOOKS:
        es = entries.get(name, [])
        verdicts = [entry_verdict(root, e[2], e[3]) for e in es]
        if "trusted" in verdicts:
            broken = ping_guard(f"python3 {shlex.quote(str(HOOKS_SCRIPT))} {name}")
            out[name] = ("broken", broken) if broken else ("active", "")
        elif "untrusted" in verdicts:
            out[name] = ("untrusted", ", ".join(e[1] for e, v in zip(es, verdicts) if v == "untrusted"))
        elif es:
            out[name] = ("missing target", ", ".join(e[1] for e in es))
        else:
            out[name] = ("missing", "")
    return out


def ping_guard(command: str) -> str | None:
    """None when the hook answers for itself, else why it is broken (a guard that cannot run fails open, so ask it)."""
    ok, out = sh_ok([*shlex.split(command), "--ping"])
    return None if ok else out.strip()[:200] or "exited nonzero with no output"


def cmd_hooks(default: Repo | None, a) -> None:
    """Register the guard hooks: install writes the repo's .claude/settings.local.json by default — per-user,
    outside git, so no tracked file is touched and no absolute path can leak into one (#114); --shared writes
    .claude/settings.json instead. Idempotent across every file the guards may already run from, backed up,
    --dry-run to look first; status reads settings.json, settings.local.json and ~/.claude/settings.json and
    says which file each guard is in."""
    if default is None:
        raise SystemExit("run inside a repo checkout, or pass --repo")
    path = default.root / ".claude" / ("settings.json" if a.shared else "settings.local.json")
    data, why = load_settings(path)
    if a.action == "status":
        scanned = []
        for p, label in guard_sources(default.root):
            _, w = load_settings(p)
            scanned.append(label + (f" ({w})" if w else ""))
        print(f"guard hooks of {default.slug} — {', '.join(scanned)}")
        state, _ = guard_scan(default.root)
        for name, matcher, what in GUARD_HOOKS:
            st, detail, files, notes = state[name]
            if st == "missing":
                print(f"  {name:<18} missing  ({what}) — `wave hooks install`")
            elif st == "untrusted":
                print(f"  {name:<18} untrusted  {detail} — not the plugin's guards.py (or not byte-identical), never run here; `wave hooks install` adds the plugin's")
            elif st == "missing target":
                print(f"  {name:<18} missing target  {detail} — the plugin moved or updated; `wave hooks install` points it at the current one")
            elif st == "broken":
                print(f"  {name:<18} broken   ping failed: {detail} — check the plugin checkout")
            else:
                extra = " — also: " + "; ".join(f"{d or lb} [{nst}]" for nst, d, lb in notes) if notes else ""
                print(f"  {name:<18} active  {', '.join(files)}{extra}")
        return
    if a.check:
        if data is None:
            raise SystemExit(f"hooks --check refused: {path} {why} — fix it by hand")
        entries = guard_entries(data or {}, default.root)
        elsewhere = trusted_files(default.root, path)
        gone = 0
        for name, _, _ in GUARD_HOOKS:
            if not entries.get(name) and elsewhere.get(name):
                print(f"  {name:<18} installed in {', '.join(elsewhere[name])}  exists")
                continue
            for _, written, p, rel in entries.get(name) or [(None, f"{HOOKS_SCRIPT}", HOOKS_SCRIPT, False)]:
                v = entry_verdict(default.root, p, rel)
                gone += v != "trusted"
                tag = "" if name in entries else "not installed, `wave hooks install` would write "
                print(f"  {name:<18} {tag}{written}  {'MISSING' if v == 'gone' else 'exists' if v == 'trusted' else 'exists, untrusted'}")
        sys.exit(1 if gone else 0)
    if data is None:
        raise SystemExit(f"hooks refused: {path} {why} — fix it by hand; install never overwrites a file it cannot read")
    if not isinstance(data.get("hooks", {}), dict) or not isinstance(data.get("hooks", {}).get("PreToolUse", []), list):
        raise SystemExit(f"hooks refused: {path} has a `hooks` value install cannot extend safely — fix it by hand")
    entries = guard_entries(data, default.root)
    elsewhere = trusted_files(default.root, path)
    todo = [(name, matcher) for name, matcher, _ in GUARD_HOOKS
            if not any(entry_verdict(default.root, e[2], e[3]) == "trusted" for e in entries.get(name, []))
            and name not in elsewhere]
    dead = {e[0] for name, _ in todo for e in entries.get(name, []) if not e[2].is_file()}  # a re-install replaces the paths a plugin update orphaned
    for b in data.get("hooks", {}).get("PreToolUse", []):
        if isinstance(b, dict) and isinstance(b.get("hooks"), list) and any(isinstance(h, dict) and h.get("command") in dead for h in b["hooks"]):
            b["hooks"] = [h for h in b["hooks"] if not (isinstance(h, dict) and h.get("command") in dead)]
    if dead:
        data["hooks"]["PreToolUse"] = [b for b in data["hooks"]["PreToolUse"] if not (isinstance(b, dict) and b.get("hooks") == [])]
    if not todo:
        where = sorted({lb for ls in elsewhere.values() for lb in ls}
                       | ({str(path)} if any(entry_verdict(default.root, e[2], e[3]) == "trusted"
                                             for es in entries.values() for e in es) else set()))
        print(f"already installed: {len(GUARD_HOOKS)}/{len(GUARD_HOOKS)} guard hooks present in "
              + (", ".join(where) if where else str(path)))
        return
    for name, matcher in todo:
        data.setdefault("hooks", {}).setdefault("PreToolUse", []).append(
            {"matcher": matcher, "hooks": [{"type": "command", "command": guard_command(name)}]})
    new_text = json.dumps(data, indent=2) + "\n"
    if a.dry_run:
        print("".join(difflib.unified_diff(path.read_text().splitlines(True) if path.exists() else [],
                                           new_text.splitlines(True), fromfile=str(path), tofile=f"{path} (hooks install)")))
        if not a.shared:
            print(ensure_local_ignored(default.root, ".claude/settings.local.json", apply=False))
        print(f"{len(todo)} hook(s) would be added: {', '.join(name for name, _ in todo)} — nothing written (--dry-run)")
        return
    backup = None
    if not a.shared and sh_ok(["git", "ls-files", "--error-unmatch", ".claude/settings.local.json"],
                              cwd=default.root)[0]:
        raise SystemExit("hooks refused: .claude/settings.local.json is tracked by git — untrack it, or pass "
                         "--shared to write .claude/settings.json; install never dirties the checkout (#114)")
    if a.shared and path.exists():  # the local file is untracked (a tracked one is refused above): nothing versioned to back up (#114)
        backup = path.with_name(f"{path.name}.bak-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}")
        while backup.exists():
            backup = path.with_name(f"{backup.name}-1")
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_text)
    for name, matcher in todo:
        print(f"installed {name} (PreToolUse[{matcher}])")
    print(f"wrote {path}" + (f", backup: {backup}" if backup else ""))
    if not a.shared:
        print(ensure_local_ignored(default.root, ".claude/settings.local.json"))
    print("Seat progress without running a command: add the setwave segment to your statusLine — one paste, chained after your current statusline, never replacing it; the exact snippet and the removal note: statusline/README.md in the plugin.")


# ---------------------------------------------------------------- providers & spawn (#165)

# The agent CLIs a role runs on. Every flag below was read off the CLI's own `--help` on 2026-12-15 (claude 2.1.347,
# codex-cli 0.128.0, opencode 2.5.1, cursor-agent 2025.09.12) — verified locally as flags; no argv here was run with a
# real prompt by the tests or by its author. Tokens: `{prompt}` the prompt text (one argv item, never a shell word),
# `{model_args}` the model flag pair (dropped when no model is named), `{worktree}` the directory the agent works in
# (the issue worktree; the repo root for the judge), `{gitdir}` the repo's common git dir, `{handoffs}` the handoffs
# dir, `{out}` the verdict file. `stdin`: the prompt goes on stdin. `host_env`: what the CLI exports to the commands it
# runs — `auto` reads it to know its host (CLAUDECODE seen live; OPENCODE, CURSOR_AGENT and CODEX_THREAD_ID read off
# the installed binaries' strings, not seen in a live session). `judge_barrier`: what keeps the judge read-only —
# `tools` (an allow-list of tools), `sandbox` (an OS sandbox), `prompt` (nothing but the prompt's rule).
# `verdict`: `file` (the judge writes {out}), `last-message` (the CLI itself writes the judge's final message to {out})
# or `stdout` (setwave writes the CLI's stdout to {out}) — the last two leave the judge no write tool at all. A judge
# whose barrier is only the prompt reads an untrusted diff with write and shell tools: `auto` never picks one, and a
# configured one runs only with --unsafe-judge (PROVIDER-JUDGE-UNSAFE otherwise).
# An implementer reads the issue text (maybe a stranger's) with shell tools pre-approved: only codex runs it in an OS
# sandbox (`implementer_sandbox`); every other CLI runs only with --unsafe-implementer (PROVIDER-IMPLEMENTER-UNSAFE).
# No preset carries a `--dangerously-*` flag: claude gets acceptEdits plus an allow-list, codex the workspace-write
# sandbox (network on, so it can push), opencode `--auto` and cursor-agent `--force` (their least permissive headless
# mode that still runs the gate), and the judge never gets the implementer's auto-approval.
PROVIDERS = {
    "claude": {
        "bin": "claude", "host_env": ["CLAUDECODE"], "model_args": ["--model", "{model}"],
        "implementer": ["claude", "-p", "{prompt}", "{model_args}", "--permission-mode", "acceptEdits",
                        "--allowedTools", "Bash,Edit,Write,Read,Grep,Glob"],
        "judge": ["claude", "-p", "{prompt}", "{model_args}", "--tools", "Read,Grep,Glob", "--allowedTools", "Read,Grep,Glob"],
        "judge_barrier": "tools", "verdict": "stdout", "resume": ["claude", "-p", "--resume", "<session-id>"],
        "transcripts": "~/.claude/projects",
    },
    "codex": {
        "bin": "codex", "host_env": ["CODEX_THREAD_ID", "CODEX_SANDBOX"], "model_args": ["-m", "{model}"], "stdin": True,
        "implementer": ["codex", "exec", "{model_args}", "-C", "{worktree}", "-s", "workspace-write",
                        "--add-dir", "{gitdir}", "--add-dir", "{handoffs}",
                        "-c", "sandbox_workspace_write.network_access=true", "-"],
        "judge": ["codex", "exec", "{model_args}", "-C", "{worktree}", "-s", "read-only", "-o", "{out}", "-"],
        "judge_barrier": "sandbox", "verdict": "last-message", "resume": ["codex", "exec", "resume", "--last"],
        "implementer_sandbox": True,  # workspace-write: writes confined to the worktree, its git dir and the handoffs
        "transcripts": None,  # ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl is not keyed by the worktree: a gap
    },
    "opencode": {
        "bin": "opencode", "host_env": ["OPENCODE"], "model_args": ["--model", "{model}"],
        "implementer": ["opencode", "run", "{model_args}", "--auto", "{prompt}"],
        "judge": ["opencode", "run", "{model_args}", "{prompt}"],
        "judge_barrier": "prompt", "verdict": "file", "resume": ["opencode", "run", "--continue"],
        "transcripts": None,  # sessions live in sqlite: a gap
    },
    "cursor-agent": {
        "bin": "cursor-agent", "host_env": ["CURSOR_AGENT"], "model_args": ["--model", "{model}"],
        "implementer": ["cursor-agent", "-p", "--output-format", "text", "{model_args}", "--force", "{prompt}"],
        "judge": ["cursor-agent", "-p", "--output-format", "text", "{model_args}", "{prompt}"],
        "judge_barrier": "prompt", "verdict": "file", "resume": ["cursor-agent", "--resume", "<chat-id>"],
        "transcripts": None,
    },
}
ROLES = ("implementer", "judge")
CUSTOM_TOKENS = {"prompt", "model", "worktree"}  # the only placeholders a custom provider's command may carry
ARG_TOKEN = re.compile(r"\{([^{}]*)\}")
BARRIERS = {"tools": "tool allow-list (Read, Grep, Glob — no write tool; the verdict is its stdout)", "sandbox": "read-only OS sandbox",
            "prompt": "the prompt's rule only — the CLI offers no read-only switch here"}
LAST_MESSAGE_NOTE = ("\n\n## How this CLI returns the verdict\n\nYou have no write access here: do not try to write `{out}` "
                     "yourself. Your final message IS the verdict — the JSON object alone, no prose around it; it is "
                     "written to `{out}` for you.\n")


def provider_refuse(code: str, why: str):
    raise SystemExit(f"{code}: {why}")


def provider_table(cfg: dict) -> dict[str, dict]:
    """Presets plus the custom providers of `.wave.json`/registry `providers` ({"<name>": {"command": [...]}}): a
    custom command is an argv list with only {prompt}, {model}, {worktree} in it — no {prompt} means stdin."""
    conf = cfg.get("providers") or {}
    if not isinstance(conf, dict):
        provider_refuse("PROVIDER-INVALID", f"`providers` must be an object, got {type(conf).__name__}")
    table = dict(PROVIDERS)
    for name, spec in conf.items():
        if name in ROLES:
            continue
        if name in PROVIDERS or name == "auto":
            provider_refuse("PROVIDER-INVALID", f"custom provider `{name}` reuses a preset name — pick another")
        cmd = spec.get("command") if isinstance(spec, dict) else None
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) and x for x in cmd)):
            provider_refuse("PROVIDER-INVALID", f'custom provider `{name}` needs {{"command": ["bin", "arg", ...]}}, '
                                                "an argv list of non-empty strings")
        bad = sorted({m for x in cmd for m in ARG_TOKEN.findall(x)} - CUSTOM_TOKENS)
        if bad:
            provider_refuse("PROVIDER-PLACEHOLDER", f"custom provider `{name}` uses {', '.join('{' + b + '}' for b in bad)}"
                                                    f" — only {{prompt}}, {{model}}, {{worktree}} exist")
        table[name] = {"bin": cmd[0], "custom": True, "host_env": [], "implementer": cmd, "judge": cmd,
                       "stdin": not any("{prompt}" in x for x in cmd), "judge_barrier": "prompt", "verdict": "file",
                       "resume": None, "transcripts": None}
    return table


def parse_role(value, role: str) -> tuple[str, str | None]:
    """`"codex"`, `"claude:sonnet"`, `"opencode:anthropic/claude-sonnet-4"` or {"name", "model"} -> (name, model)."""
    if value is None:
        return "auto", None
    if isinstance(value, str) and value.strip():
        name, _, model = value.strip().partition(":")
        return name, model or None
    if isinstance(value, dict) and isinstance(value.get("name"), str) and value["name"] \
            and isinstance(value.get("model"), (str, type(None))):
        return value["name"], value.get("model") or None
    provider_refuse("PROVIDER-INVALID", f'`providers.{role}` must be "name", "name:model" or {{"name", "model"}}, got {value!r}')


def installed(spec: dict, env: dict | None = None) -> str | None:
    return shutil.which(spec["bin"], path=(env or os.environ).get("PATH"))


def resolve_role(cfg: dict, role: str, env: dict | None = None, name: str | None = None, model: str | None = None,
                 strict_auto: bool = True) -> dict | None:
    """The provider and model a role runs on. `name` (a --provider flag or the stamp) wins over the config; `auto`
    is the host this runs inside (by its env), else the first installed preset in PROVIDERS order. Refuses early:
    PROVIDER-UNKNOWN, PROVIDER-NOT-FOUND, PROVIDER-NONE (auto found nothing — None instead when not strict_auto)."""
    env = os.environ if env is None else env
    table = provider_table(cfg)
    conf = cfg.get("providers") or {}
    origin = "flag" if name else "config"
    if not name:
        name, cmodel = parse_role(conf.get(role), role)
        model = model or cmodel
        origin = "config" if role in conf and name != "auto" else "auto"
    if name == "auto":
        fit = {p: s for p, s in PROVIDERS.items() if role != "judge" or s["judge_barrier"] != "prompt"}
        host = next((p for p, s in fit.items() if any(env.get(v) for v in s["host_env"]) and installed(s, env)), None)
        first = host or next((p for p, s in fit.items() if installed(s, env)), None)
        if not first:
            if not strict_auto:
                return None
            provider_refuse("PROVIDER-NONE", f"`{role}` is auto and none of {', '.join(fit)} is on PATH — install "
                                             "one or name a provider in `.wave.json` `providers`")
        name, origin = first, f"auto ({'host' if host else 'first installed'})"
    if name not in table:
        provider_refuse("PROVIDER-UNKNOWN", f"`{name}` for `{role}` is neither a preset ({', '.join(PROVIDERS)}) nor a "
                                            "custom provider declared in `providers`")
    path = installed(table[name], env)
    if not path:
        provider_refuse("PROVIDER-NOT-FOUND", f"`{name}` for `{role}`: `{table[name]['bin']}` is not on PATH")
    return {"role": role, "name": name, "model": model, "origin": origin, "path": path, "spec": table[name]}


def provider_note(repo: "Repo") -> str:
    """The prompt's `{{PROVIDER}}`: the implementer's provider and model, or the host's own when none resolves."""
    r = resolve_role(repo.cfg, "implementer", strict_auto=False)
    if not r:
        return "the host's own (no provider CLI resolved — `wave providers`)"
    return f"`{r['name']}`" + (f", model `{r['model']}`" if r["model"] else ", the CLI's default model") + f" ({r['origin']})"


def progress_file(repo: "Repo", n: int) -> Path:
    """Where an agent appends its milestone lines (#165): the handoffs dir, never the worktree."""
    return repo.handoffs / f"{n}.progress.log"


def last_milestone(repo: "Repo", n: int) -> str | None:
    try:
        lines = [x for x in progress_file(repo, n).read_text(errors="replace").splitlines() if x.strip()]
    except OSError:
        return None
    return lines[-1].strip()[:80] if lines else None


def build_argv(r: dict, role: str, values: dict[str, str]) -> list[str]:
    """The role's argv with every token filled in one pass (a substituted prompt is never re-scanned for tokens)."""
    spec, model = r["spec"], r["model"]
    if model is None and any("{model}" in x for x in spec[role]):
        provider_refuse("PROVIDER-NO-MODEL", f"custom provider `{r['name']}` uses {{model}} and no model was named — "
                                             f"`\"{r['name']}:<model>\"` or --model")
    vals = {**values, "model": model or ""}
    out: list[str] = []
    for x in spec[role]:
        if x == "{model_args}":
            out += [ARG_TOKEN.sub(lambda m: vals[m.group(1)], y) for y in spec["model_args"]] if model else []
        else:
            out.append(ARG_TOKEN.sub(lambda m: vals[m.group(1)], x))
    return out


def shown_argv(argv: list[str], prompt: str, where: Path) -> list[str]:
    """argv for the eye: the prompt item (kilobytes) named by its file instead."""
    return [x.replace(prompt, f"<contents of {where}>") if prompt else x for x in argv]


def git_common_dir(repo: "Repo") -> Path:
    """Where a worktree's commits land (`.git` of the main checkout): the codex sandbox must be able to write it."""
    return (repo.root / repo.git(["rev-parse", "--git-common-dir"]).strip()).resolve()


def provider_version(spec: dict) -> str:
    if spec.get("custom"):
        return "-"  # ponytail: a custom bin may not know --version; it is the owner's to vouch for
    try:
        p = subprocess.run([spec["bin"], "--version"], capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"? ({type(e).__name__})"
    return ((p.stdout or p.stderr).strip().splitlines() or ["?"])[-1].strip()


def cmd_providers(default: Repo | None, a):
    """Every provider (presets and custom), whether it is installed and its version, and what each role resolves to."""
    cfg = default.cfg if default else {}
    table = provider_table(cfg)
    roles = {}
    for role in ROLES:
        try:
            r = resolve_role(cfg, role)
            roles[role] = {"provider": r["name"], "model": r["model"], "origin": r["origin"],
                           "judge_barrier": r["spec"]["judge_barrier"] if role == "judge" else None}
        except SystemExit as e:
            roles[role] = {"error": str(e)}
    rows = []
    for name, spec in table.items():
        path = installed(spec)
        rows.append({"name": name, "bin": spec["bin"], "installed": bool(path), "path": path,
                     "version": provider_version(spec) if path else None,
                     "kind": "custom" if spec.get("custom") else "preset (flags verified locally)",
                     "roles": [role for role, v in roles.items() if v.get("provider") == name],
                     "judge_barrier": spec["judge_barrier"], "resume": spec["resume"], "transcripts": spec["transcripts"]})
    if a.json:
        print(json.dumps({"providers": rows, "roles": roles}, indent=2))
        return
    print(f"{'provider':<14} {'installed':<10} {'version':<26} {'roles':<20} kind")
    for r in rows:
        print(f"{r['name']:<14} {'yes' if r['installed'] else 'no':<10} {(r['version'] or '-')[:25]:<26} "
              f"{','.join(r['roles']) or '-':<20} {r['kind']}")
    for role, v in roles.items():
        print(f"  {role}: " + (v["error"] if "error" in v else
                               f"{v['provider']} (model {v['model'] or 'default'}; origin {v['origin']})"
                               + (f"; read-only barrier: {BARRIERS[v['judge_barrier']]}" if v["judge_barrier"] else "")))


def unfence(text: str) -> str:
    """A verdict sent as the last message may come wrapped in a ``` fence: the fence goes, nothing else changes."""
    s = text.strip()
    if s.startswith("```") and s.endswith("```"):
        s = s.split("\n", 1)[1] if "\n" in s else ""
        s = s[: s.rfind("```")].strip()
    return s + "\n"


def run_provider(argv: list[str], cwd: Path, stdin_text: str | None, timeout: int | None,
                 capture: bool = False) -> tuple[int, str]:
    """Run the CLI, its output streamed straight through (stdout captured instead when `capture`); argv is a list,
    never a shell string."""
    try:
        p = subprocess.run(argv, cwd=cwd, text=True, timeout=timeout or None, stdout=subprocess.PIPE if capture else None,
                           input=stdin_text, stdin=None if stdin_text is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        print(f"spawn: {argv[0]} ran past --timeout {timeout}s and was stopped", file=sys.stderr)
        return 124, ""
    except OSError as e:
        print(f"spawn: could not start {argv[0]}: {e}", file=sys.stderr)
        return 127, ""
    return p.returncode, p.stdout or ""


def spawn_manifest(a, r: dict, argv: list[str], cwd: Path, prompt: str, prompt_path: Path) -> bool:
    """--json / --dry-run: print what would run and say so; True when nothing is to run."""
    manifest = {"provider": r["name"], "model": r["model"], "origin": r["origin"], "role": r["role"],
                "argv": shown_argv(argv, prompt, prompt_path), "cwd": str(cwd), "prompt": str(prompt_path),
                "stdin": bool(r["spec"].get("stdin"))}
    if a.json:
        print(json.dumps(manifest, indent=2))
        return True
    if a.dry_run:
        print(f"dry run: {r['role']} on {r['name']} (model {r['model'] or 'default'}; {r['origin']}), cwd {cwd}"
              + (f", prompt on stdin from {prompt_path}" if manifest["stdin"] else ""))
        print("  " + shlex.join(manifest["argv"]))
        return True
    return False


def cmd_spawn(default: Repo | None, a):
    """Run a role's provider headless: the implementer in the issue's worktree on its dispatch prompt, or with
    --judge the judge on a PR's rendered judge prompt, validated by judge_check (exit 0 only on a valid, non-blocking verdict)."""
    if a.judge:
        return spawn_judge(default, a)
    repo, n = parse_ref(a.target, default)
    wt = repo.worktree(n)
    stamp = stamp_of(wt) if wt.exists() else {}
    if not stamp:
        raise SystemExit(f"SPAWN-NO-DISPATCH: {key(repo, n)} has no dispatched worktree at {wt} — `wave dispatch {n}` first")
    prompt_path = Path(stamp.get("prompt") or repo.handoffs / f"{n}.md")
    if not prompt_path.is_file():
        raise SystemExit(f"SPAWN-NO-PROMPT: {prompt_path} is not a file — `wave dispatch {n} --force` rewrites it")
    name = a.provider or stamp.get("provider")
    r = resolve_role(repo.cfg, "implementer", name=name,
                     model=a.model or (stamp.get("model") if not a.provider else None))
    if not a.provider and stamp.get("provider"):
        r["origin"] = "stamp"
    prompt = prompt_path.read_text()
    argv = build_argv(r, "implementer", {"prompt": prompt, "worktree": str(wt), "handoffs": str(repo.handoffs),
                                         "gitdir": str(git_common_dir(repo)), "out": ""})
    if spawn_manifest(a, r, argv, wt, prompt, prompt_path):
        return
    if not r["spec"].get("implementer_sandbox") and not a.unsafe_implementer:
        provider_refuse("PROVIDER-IMPLEMENTER-UNSAFE", f"`{r['name']}` runs the agent with shell and edits pre-approved and "
                                                       "no OS sandbox: text in the issue could steer it outside the worktree — "
                                                       "pass --unsafe-implementer to accept that, or run codex (sandboxed)")
    stamp.update({"provider": r["name"], "model": r["model"], "spawned_at": now_iso()})
    (wt / STAMP).write_text(json.dumps(stamp, indent=2) + "\n")
    print(f"{key(repo, n)}: spawning {r['name']} (model {r['model'] or 'default'}) in {wt}", file=sys.stderr, flush=True)
    sys.exit(run_provider(argv, wt, prompt if r["spec"].get("stdin") else None, a.timeout)[0])


def spawn_judge(default: Repo | None, a):
    repo, n = parse_ref(a.target, default)
    max_rounds = getattr(a, "max_rounds", MAX_JUDGE_ROUNDS)
    cut = judge_cut(repo, n, a.since, max_rounds=max_rounds)
    if cut.get("error"):
        raise SystemExit(cut["error"])
    if cut["reality"]["grade"] == "BLOCKER":
        raise SystemExit(f"JUDGE-REALITY-BLOCKER: {reality_note(cut['reality'])} — no judge spawned; fix the diff")
    r = resolve_role(repo.cfg, "judge", name=a.provider, model=a.model)
    issue_file = None
    if cut["issue"]:
        issue_file = repo.handoffs / f"judge-{n}.issue.md"
        issue_file.write_text(repo.issue(cut["issue"]).get("body") or "")  # the judge may have no gh: the body on disk
    prompt = (render_round_prompt(repo, n, cut["issue"], cut["prev"], cut["sha"], cut["patch"], issue_file,
                                  round_num=cut["round"], max_rounds=cut["max_rounds"]) if a.since
              else render_judge_prompt(repo, n, cut["issue"], cut["sha"], cut["patch"], cut["reality"], issue_file))
    out = repo.handoffs / f"judge-{n}.json"
    if r["spec"]["verdict"] != "file":
        prompt += LAST_MESSAGE_NOTE.format(out=out)
    prompt_path = repo.handoffs / f"judge-{n}.prompt.md"
    prompt_path.write_text(prompt)
    argv = build_argv(r, "judge", {"prompt": prompt, "worktree": str(repo.root), "handoffs": str(repo.handoffs),
                                   "gitdir": str(git_common_dir(repo)), "out": str(out)})
    if spawn_manifest(a, r, argv, repo.root, prompt, prompt_path):
        return
    if r["spec"]["judge_barrier"] == "prompt" and not a.unsafe_judge:
        provider_refuse("PROVIDER-JUDGE-UNSAFE", f"`{r['name']}` has no read-only switch: as the judge it would read an "
                                                 "untrusted diff with write and shell tools, held back by the prompt alone — "
                                                 "pass --unsafe-judge to accept that, or name claude or codex for `judge`")
    if out.exists():  # moved aside, never deleted: a verdict this run did not write can never stand in for one it did
        out.replace(repo.handoffs / f"judge-{n}.prev.json")
    print(f"{key(repo, n)}: judging on {r['name']} (model {r['model'] or 'default'}); read-only barrier: "
          f"{BARRIERS[r['spec']['judge_barrier']]}", file=sys.stderr, flush=True)
    rc, said = run_provider(argv, repo.root, prompt if r["spec"].get("stdin") else None, a.timeout,
                            capture=r["spec"]["verdict"] == "stdout")
    if rc != 0:
        print(f"  the judge CLI exited {rc}", file=sys.stderr)
    if r["spec"]["verdict"] == "stdout" and said.strip():
        out.write_text(unfence(said))
    if r["spec"]["verdict"] == "last-message" and out.exists():
        out.write_text(unfence(out.read_text()))
    jc = judge_check(repo, n, cut["sha"], round_=a.since, body=cut["pr"].get("body") or "")
    if jc["flag"] is None:
        print(f"  verdict {jc['verdict']} at {cut['sha'][:7]} — valid, not blocking; `merge` re-checks the sha before merging")
        sys.exit(0)
    print(f"  {jc['flag']}[{jc['detail']}]")
    if jc["flag"] == "JUDGE-FAIL" and cut["round"] >= cut["max_rounds"]:
        print(format_unresolved_report(repo, n, {"head_sha": cut["sha"], "findings": jc.get("findings") or []},
                                       cut["round"], cut["max_rounds"], cut["sha"]))
    sys.exit(1)


# ---------------------------------------------------------------- guarantees

GUARANTEES = [
    # (guard, enforced where, how you see it, tested)
    ("no merge without --yes", "cmd_merge", "`merge` without --yes prints the order and exits", True),
    ("no merge if the base or a PR head moved since the plan", "cmd_merge (--plan)", "`merge --plan` compares SHAs and refuses", False),
    ("no merge of a PR whose issue still has an open blocker", "cmd_merge", "refusal names the blockers", True),
    ("no merge of a PR that verify rejects", "cmd_merge -> verify_one", "attribution, protected, CI, contradictions re-checked at merge time", False),
    ("no merge before CI is green, one PR at a time", "cmd_merge", "waits for checks, stops on FAILED", False),
    ("merge never waits for CI that does not exist: " + no_ci_reason() + " stops it at once with NO-CI; a read or gh failure is pending or CI-UNKNOWN, never NO-CI or green", "cmd_merge -> ci_verdict (+ verify_one)", "exit 3 at once, naming --no-ci; verify reports NO-CI and CI-UNKNOWN instead of a silent green", True),
    ("an empty selection is never success: `order` refuses it (a leaf gets `#N is a leaf: use `order <PR>``), a plan is never written from it, and `merge` refuses when nothing is targeted", "cmd_order, cmd_merge", "exit != 0: nothing to order / merge refused: nothing to merge", True),
    ("base CI red after a merge stops the queue", "cmd_merge --wait-base-ci", "exit 4 with the semantic-conflict note", False),
    (".wave.json is read from origin/<base> after the fetch, not from a main checkout left behind; doctor names a stale copy", "Repo._load_cfg <- Repo.fetch, cmd_doctor", "facts config_source: origin/main:.wave.json; ! main checkout's `.wave.json` matches origin/main's: differs in gate", True),
    ("doctor names every CI action the gate does not cover", "cmd_doctor -> Repo.ci_gate", "! CI runs `x/y@v1` and the gate does not", True),
    ("the repo's own orchestration is detected per phase, by name and location, and `.wave.json` phases overrides it", "Repo.profile -> detect_profile", "facts profile.phases: provider + detected | declared | default", True),
    ("the agent prompt carries the profile: repo skills in order, replacing the default stack in section 0, hooks enforced, rule files first; nothing found says so", "render_prompt -> profile_prompt", "the {{PROFILE}} block of templates/agent.md", True),
    ("section 0 of the agent prompt renders its skill list from the same source as the handoff's \"Skills:\" line: the profile's skills, else DEFAULT_SKILLS", "render_prompt SKILLS <- agent_skills; handoff_block", "section 0 of `wave prompt` names every skill `agent_skills` returns; tests/test_commands.py test_section_zero_lists_the_skills_the_handoff_declares fails if the field or the shared source goes", True),
    ("dispatch runs the repo's sync provider before creating worktrees", "cmd_dispatch -> sync_provider", "make sync in <root>; a failure refuses, a `.claude/commands/*` provider is only named", True),
    ("Makefile targets test/check/lint/ci are gate candidates when the manifest falls through", "Repo._manifest_gate -> makefile_targets", "gate_sources: (make test, manifest)", True),
    ("doctor warns when the Makefile or the rule files name a command the gate lacks", "cmd_doctor -> doc_commands", "! `CLAUDE.md` names `make ci` and the gate does not", True),
    ("doctor lists the repo's hooks and warns when one cannot run", "cmd_doctor -> hook_health", "! the repo's own hooks can run (3): <path>: not executable (chmod +x)", True),
    ("plan refuses a body missing the repo's issue-template sections", "cmd_plan -> template_problems", "plan refused: one lacks the repo template's ## Handoff", True),
    ("doctor tells an agent at work from a likely dead one, and names the recovery", "cmd_doctor -> worktree_state", "! no agent likely dead: <worktrees> — SendMessage or `wave dispatch N --force --respawn`", True),
    ("a likely dead worktree stays `worktree` in next, never `in progress`", "candidates -> liveness", "worktree exists (likely dead, nothing changed for N min)", True),
    ("a stalled agent signals before DEAD_MIN: worktree_state reads a process probe (injected in tests; a probe failure falls back to the files' verdict), busy keeps the verdict working, quiet with no process past WORKING_MIN is stalled, a fresh --transcripts session transcript counts as activity, and agents --check exits 1 naming SendMessage / dispatch --force --respawn", "worktree_state -> worktree_processes, cmd_agents --check", "tests/test_liveness.py: stalled at idle 25 min; busy works without file changes; a thinking agent's transcript keeps it working; --check wakes on the injected clock; dispatch prints `wave agents --watch --once`", True),
    ("a PR opened mid-watch is seen at the next poll: the watch refreshes the repo's PR caches every cycle, plain --watch reports each new hit once and never ends (a false hit consumes nothing), --once keeps the exit-1 notification, and a gh failure in a cycle is `unknown` — blind, never a false stall", "cmd_agents --watch -> Repo.refresh_prs, stalled_agents", "tests/test_liveness.py: a PR opened mid-watch ends the stall not the watch; each new stall printed once; --once exits 1", True),
    ("work pushed with no PR and no process is a stall whose wake names `gh pr create`, not a respawn", "worktree_state needs_pr -> wake_lines", "tests/test_liveness.py: pushed work without a PR wakes with gh pr create; quiet with no commits keeps the generic wake", True),
    ("a backgrounded Bash call inside a dispatch worktree is refused by the background-gate guard: the gate runs in foreground, one step per call — the main checkout (no stamp) stays open for the orchestrator's own `wave agents --watch`", "GUARD_HOOKS background-gate -> hooks/guards.py judge_background_gate", "tests/test_hooks.py: backgrounded gate in a stamped cwd refused (exit 2, names foreground); unstamped cwd and foreground stay open; a crashed judge fails open", True),
    ("doctor fails on a crate cargo marked extracted but left half-written", "cmd_doctor -> broken_crates", "✗ cargo cache ...: <crate> is missing N of M files", True),
    ("doctor --fix-cache moves a broken crate to quarantine, never deletes", "cmd_doctor --fix-cache", "moved <crate> to ~/.config/setwave/quarantine/<crate>-<time>", True),
    ("doctor warns on a batch larger than MAX_BATCH", "cmd_doctor", "! batch of N is at most 6: the rate-limit and cache history", True),
    ("dispatch --warm fetches once in the main checkout before any worktree; a failed fetch refuses", "cmd_dispatch --warm", "cargo fetch in <root>: done", True),
    ("no dispatch when doctor finds a hard failure", "cmd_dispatch -> cmd_doctor", "dispatch refused", False),
    ("no dispatch of an issue that is not READY", "cmd_dispatch -> premises_for", "refusal lists the failed premises", False),
    ("an existing worktree is kept, never recreated", "cmd_dispatch", "prints 'worktree exists'", False),
    ("cleanup removes only worktrees that are clean, pushed and merged", "cmd_cleanup", "KEEP lines with the reason", True),
    ("doctor, cleanup and agents read one worktree state (dirty, unpushed, unknown, merged, closed, open, empty, working, stalled, dead) from one `gh pr list --state all` (cached per command; `--watch` refreshes it every cycle); dirt and an unpushed head beat a merged PR, and gh failing is `unknown`, which cleanup never removes and doctor never calls dead", "worktree_state -> derive_state, Repo.pr_states, Repo.refresh_prs", "KEEP ws-2: dirty; KEEP gf-2: PR state unknown (gh failed); ! every worktree's PR state could be read: gf-1, gf-2 — unknown; a PR opened mid-watch is seen next cycle", True),
    ("cleanup decides by the PR, not by `--merged`: a merged PR's worktree goes (a squash merge and a deleted remote included), a closed-without-merge one stays until --include-closed, an open PR, a dispatch stamp, dirt or an unpushed head always stay; every removal prints the disk it reclaims and the total", "cmd_cleanup -> worktree_state, du_kb", "removed k-6: PR #40 merged, reclaimed 12 KB (branch feat/6-merged kept); KEEP k-8: PR #42 open (in progress)", True),
    ("cleanup --stale-days N lists kept worktrees with no open PR and nothing newer than N days, with their size, and removes them only with --yes", "cmd_cleanup --stale-days", "STALE k-9: no PR, newest change 40 days ago, 12 KB — `--yes` to remove", True),
    ("doctor reports leftover worktrees with their total size", "cmd_doctor -> du_kb", "! no leftover worktrees (merged or empty): k-20 — 24 KB total — `wave cleanup`", True),
    ("plan survives a partial run: the key->number map hits disk as each issue lands, a transient gh 5xx is retried, a failure past the retries exits non-zero naming the step and the issues it created, and a plain re-run finishes the interrupted run (a stale map or an unrecorded duplicate title still refuses)", "cmd_plan (numbers.json per create, sh_retry, resume by title)", "a 503 is retried; a dead run leaves the map written; re-running an interrupted dir creates nothing", True),
    ("plan never reports success with an issue's labels missing: each created issue is read back and a label gh dropped is added (or the run exits non-zero naming the issue and the label)", "cmd_plan (label read-back after every create)", "a label gh dropped is applied through `gh issue edit --add-label`, flushed progress per issue", True),
    ("adopt turns a milestone, a label or explicit refs into an epic: sub-issues attached, textual dependencies (depends on / blocked by / after / needs, cross-repo) wired as blocked_by; an issue that already has a parent is reported, not moved", "cmd_adopt -> textual_deps, Repo.parent", "adopt report: attached / blocked by / already has a parent — reported, not moved", True),
    ("adopt reads before it writes: a second run attaches nothing twice, wires nothing twice, comments nothing twice", "cmd_adopt (sub_issues, blocked_by and comments read before every write)", "already a sub-issue / already blocked by; the second run makes no write call", True),
    ("adopt never edits a body: a missing `## Done when` gets a comment asking for observable criteria, and the lint output rides the adopt report", "cmd_adopt -> lint_body", "commented: no `## Done when`; lint: ...", True),
    ("adopt refuses to create an epic whose title an issue already carries: an open one is reused, a closed one refuses with ADOPT-TITLE-EXISTS and the ref (--epic N is the explicit door into it, reopening is the owner's call)", "cmd_adopt", 'ADOPT-TITLE-EXISTS: "M1" is o/r#30 (closed) — pass --epic 30 to adopt into it explicitly', True),
    ("every open leaf is in exactly one state", "candidates (assert)", "blocked | in-progress | done-unclosed | agent-exhausted | worktree | ready", True),
    ("an open issue whose every Done-when item is ticked or struck is never dispatched", "candidates + premises_for", "done-unclosed: ... close it or add an item", True),
    ("verify flags AI attribution of any provider in body or commits (#165): a Co-authored-by naming Claude, Codex/OpenAI, Gemini, Copilot, Cursor, OpenCode, Aider, Amp, Crush, Goose, Continue or Devin, a `Generated with/by [X]` naming one, noreply@anthropic.com / noreply@openai.com; prose (`written with care`) and human co-authors never match", "verify_one -> ATTRIBUTION", "AI-ATTRIBUTION; tests/test_providers.py: one positive per provider, the negatives", True),
    ("a role runs on a named provider or on `auto`, never on a guess (#165): `providers` in `.wave.json`/registry maps implementer/judge to `name`, `name:model` or {name, model}; auto is the host (by its env), else the first installed preset; a bad config refuses early by code — PROVIDER-UNKNOWN, PROVIDER-NOT-FOUND, PROVIDER-NONE, PROVIDER-INVALID, PROVIDER-PLACEHOLDER (a custom command carries only {prompt}, {model}, {worktree}), PROVIDER-NO-MODEL; doctor ✗ names a configured provider that is not installed; dispatch stamps provider and model; `wave providers` shows all", "resolve_role, provider_table, cmd_dispatch, cmd_doctor, cmd_providers", "tests/test_providers.py: every code; auto by host then first installed; the stamp; the doctor ✗", True),
    ("`wave spawn <issue>` runs the implementer CLI as an argv list (never a shell), the prompt one argv item filled in one pass, in the issue worktree, and exits with the CLI's exit code; no preset carries a `--dangerously-*` flag; an implementer with no OS sandbox (all but codex) runs only with --unsafe-implementer (PROVIDER-IMPLEMENTER-UNSAFE); --dry-run and --json run nothing", "cmd_spawn -> build_argv, run_provider", "tests/test_providers.py: the prompt's $(...) never runs; exit 7 propagates; codex reads stdin; dry run and manifest run nothing; claude refuses without --unsafe-implementer", True),
    ("`wave spawn --judge <PR>` renders judge.md (judge-round.md with --since) with every placeholder filled, runs the judge CLI with its read-only barrier (claude: Read, Grep, Glob only, the verdict taken from its stdout; codex: read-only sandbox, the verdict as its last message; a CLI with no read-only switch refuses with PROVIDER-JUDGE-UNSAFE unless --unsafe-judge, and `auto` never picks one for the judge), moves an existing verdict aside first so it can never stand in for this run, and exits 0 only when judge_check finds a valid non-blocking verdict", "spawn_judge -> judge_cut, render_judge_prompt, judge_check", "tests/test_providers.py: pass exits 0; a blocking verdict exits 1; no verdict written exits 1 (JUDGE-MISSING) with the old one in judge-<PR>.prev.json; a prompt-only judge refuses without --unsafe-judge", True),
    ("an agent's milestones go to `<handoffs>/<N>.progress.log`, outside the worktree, on any host; SendMessage is the optional second channel; `wave agents` shows the last line", "render_prompt {{PROGRESS}}, templates/agent.md 4.1, cmd_agents -> last_milestone", "tests/test_providers.py: the path is the handoffs dir and the prompt names it", True),
    ("verify flags protected paths touched", "verify_one", "PROTECTED:<paths>", True),
    ("verify flags a PR closing a parent or a still-blocked issue", "verify_one", "CONTRADICTION[...]", True),
    ("verify refuses a PR whose body or any commit message closes an issue other than its own", "verify_one (+ cmd_merge)", "CLOSES-OTHER[<body or commit>: <the keyword and its ref>]", True),
    ("verify refuses a PR whose own issue is closed only by a commit message", "verify_one (+ cmd_merge)", "NO-CLOSES-IN-BODY[#N ...]", True),
    ("verify refuses a PR that changes the version line of .claude-plugin/*.json whose title does not start with `Release` — the bump is the owner's release ritual, one PR of its own", "verify_one (+ cmd_merge)", "VERSION-OUTSIDE-RELEASE[.claude-plugin/plugin.json: \"version\": \"9.9.9\" — ...]", True),
    ("verify refuses a PR without a `## Done when` ledger, or whose items differ from its issue's", "verify_one -> ledger_check (+ cmd_merge)", "LEDGER-MISSING[...] / LEDGER-MISMATCH[...] / ISSUE-NO-DONE-WHEN[...]", True),
    ("verify refuses a PR without a `## Simplify` section (what /simplify changed, `no findings`, or an explicit `skipped:`), the same pattern as the ledger", "verify_one -> simplify_check (+ cmd_merge)", "SIMPLIFY-MISSING[...] / SIMPLIFY-EMPTY[...]", True),
    ("merge applies the PR's ledger to its issue after the merge, in one comment, and reopens it while an item is open", "cmd_merge -> apply_ledger -> tick_issue", "ledger applied from PR #N: X done, Y dropped, Z remain", True),
    ("release refuses a dirty tree, a version not above the last tag, a checkout whose .wave.json `serial` lists no .claude-plugin manifest, a malformed version and an existing release branch — each with a named code", "cmd_release", "RELEASE-DIRTY-TREE / RELEASE-VERSION-NOT-NEWER / RELEASE-WRONG-WORKSPACE / RELEASE-BAD-VERSION / RELEASE-BRANCH-EXISTS", True),
    ("release prepares and stops: branch, bump commit, PR — it never merges, tags or publishes, and the owner's checkout returns to its branch (RELEASE-INCOMPLETE keeps the bump and names the recovery)", "cmd_release", "the PR url and the owner's remaining steps (merge, tag, gh release create)", True),
    ("prepare writes only facts into the issue's `## Handoff` — appended, or an existing one replaced in place with every other byte kept — and asks, never answers, the judgement (Done when, evidence, ADR stub), one question per gap", "cmd_prepare -> prepare_issue, handoff_block, prepare_questions", "wave prepare <issue>: the block and the questions; the same facts twice write nothing", True),
    ("prepare refuses a parent: an issue with sub-issues never receives a Handoff (lint stays as the second net)", "prepare_issue <- cmd_prepare, cmd_dispatch", "exit 1: PREPARE-PARENT: owner/name#N is a parent (N sub-issues); parents are never dispatched", True),
    ("no GitHub comment or post from `prepare` without opt-in (#151): " + PREPARE_COMMENT_RULE + "; `dispatch`'s implicit prepare follows the same config key", "prepare_issue <- cmd_prepare (--comment-gaps), cmd_dispatch (.wave.json prepare_comments)", "tests/test_prepare.py: a default prepare's fake-gh log carries no `issue comment`; --comment-gaps posts exactly one, and a run over one already posted posts none; the config key opts the flag run and dispatch's implicit prepare in; SKILL.md states the same rule", True),
    ("amend writes the owner's answered Done-when once, before the Handoff, and never over one that exists; every line of the file must be an item", "cmd_amend -> with_done_when", "exit 2: amend refused: the body already has a `## Done when`", True),
    ("dispatch prepares an issue whose body has no `## Handoff` itself, so a bare issue works end to end; --no-prepare opts out and a failed write dispatches anyway", "cmd_dispatch -> prepare_issue", "no `## Handoff` in the body — prepare wrote it", True),
    ("the agent prompt names the sections the tool wrote and the ones the issue still lacks, so the agent verifies its premises harder where the issue is thin", "render_prompt -> prepared_note", "the {{PREPARED}} block of templates/agent.md", True),
    ("no merge of a PR the judge never judged: the producer is never the judge of its own PR", "cmd_merge -> judge_check (cmd_judge writes the patch)", "JUDGE-MISSING[no verdict at <handoffs>/judge-<PR>.json]", True),
    ("no merge of a PR the judge failed, or where a blocking finding stands — nits and a nits-only concerns never refuse", "cmd_merge -> judge_check", "JUDGE-FAIL[verdict fail: <file:line, ...>]", True),
    ("no merge on a verdict whose head_sha is not the head being merged: any push invalidates the judgement", "cmd_merge -> judge_check", "JUDGE-STALE[the verdict is for abc1234, the head is def5678]", True),
    ("a judge round re-judges the delta against the previous findings — `judge <PR> --since` writes `judge-<PR>.delta.patch` (`<previous head>..<head>`) and the round prompt cites each earlier finding; only `fail` or a `blocking` finding refuses a merge, a `concerns` carrying nits alone never does", "judge_check + cmd_judge --since <- cmd_merge", "JUDGE-FAIL names the blocking finding; nits-only concerns is fresh with its nit count; the round prompt lists every previous finding", True),
    ("autonomous judge/fix rounds are capped at 3 by default (`--max-rounds N`): past the cap, or when blocking findings still stand on the final round, `wave judge` and `wave spawn --judge` refuse with JUDGE-ROUND-CAP and print a structured unresolved report so the orchestrator halts instead of claiming done", "judge_cut, cmd_judge, spawn_judge -> plan_judge_round, format_unresolved_report", "JUDGE-ROUND-CAP[round cap reached (3/3)...] + unresolved blocking findings list", True),
    ("#108: a verdict never certifies a patch that is not the diff of the head it names — `wave judge` anchors the cut at cut time (the patch content's sha256 + the head, in `judge-<PR>.patch.sha`) and the verdict may carry the same `patch_sha`; `judge_check` refuses (`JUDGE-PATCH-STALE`) when the patch on disk is not the diff the verdict certified, not the patch the last cut wrote, or was cut at another head — the #107 hole (a push between cut and judgement let a round certify a head whose diff it never saw) is refused by the anchor, not by the head sha alone", "judge_check -> judge_patch_problems", "JUDGE-PATCH-STALE[...]; tests/test_judge.py::PatchStaleness; the mutation evidence lives in PR #136", True),
    ("tick changes only the open lines it names, every other byte kept; a body without `## Done when` is refused", "tick_body (cmd_tick, apply_ledger)", "exit 2: tick refused: ...", True),
    ("verify names sibling issues that cite files the PR touched", "verify_one --epic", "notify lines", False),
    ("order predicts pairwise and chained textual conflicts", "cmd_order", "pairs + chain ✗", True),
    ("order flags serial paths", "cmd_order", "SERIAL line", True),
    ("order --run-gate names the first chain step whose tree fails the gate, and not a step when the base is red", "cmd_order -> gate_chain", "gate: #N✗ + first failing step", True),
    ("the chain gate runs in a detached throwaway worktree, removed whatever happened; doctor names a leftover", "run_gate (finally) + cmd_doctor", "! no leftover chain-gate worktree: leftover <path>", True),
    ("no merge of a plan whose chain failed the gate, unless --force", "cmd_merge (--plan)", "the plan's chain failed the gate at #N", True),
    ("resolve refuses a dirty worktree before merging the base in; it never stashes", "cmd_resolve", "<worktree> has uncommitted changes", True),
    ("resolve leaves a conflict for a human, naming files and line ranges", "cmd_resolve -> conflict_hunks", "exit 2: f.txt: lines 1-5", True),
    ("resolve --continue refuses leftover conflict markers, even once staged", "cmd_resolve --continue", "conflict markers remain", True),
    ("resolve pushes only a gated commit, with a plain push", "cmd_resolve -> run_gate", "exit 3 and nothing pushed on a red gate", True),
    ("lint flags text/data contradictions", "cmd_lint -> lint_body", "CONTRADICTION: ...", True),
    ("lint's contract reads what the body is (#146): a parent with sub-issues owes no `## Handoff`, branch line or `Parent:`, a body with no parent owes no `Parent:` line while a nested leaf still does, and the branch — lint's charge and `branch_for`'s derivation alike — lives in the `## Handoff` section, so lint output quoted elsewhere is never taken for the branch", "cmd_lint -> lint_body; branch_for <- prepare, dispatch, order", "`wave lint <epic>` prints ok and exits 0 without a Handoff; `wave lint 146` passes with its quoted lint output; prepare derives the handoff branch, never the quote (tests/test_commands.py EpicLint, tests/test_pure.py BranchFor)", True),
    ("lint charges the issue's type template by label, names it and each missing section; no type label warns and charges the common contract", "cmd_lint -> lint_body + lint_type", "[bug] templates/issue/bug.md — missing `## Reprodução`: ...; [no type] the common contract — ok (no type label — ...)", True),
    ("the define skill creates nothing on GitHub: its only door is `wave plan` behind `--dry-run` and an explicit OK", "skills/define/SKILL.md + tests/test_define_skill.py", "the test greps the skill for GitHub write commands (issue create/edit, PR create/merge, `gh api -X POST`) and finds none, and pins the dry-run + OK wording", True),
    ("a define session's plan directory passes lint before anything exists: fill_refs with provisional numbers, then the same lint_body `wave lint` runs on GitHub", "tests/test_define_skill.py (tests/define-plan/)", "the worked example lints clean after fill; deleting its branch line, a sensor, or adding a write command fails the suite", True),
    ("sweep re-verifies claimed done and closed leaves against merged PRs; --fix reverts the lie with a comment and the leaf returns to next", "cmd_sweep -> sweep_epic, apply_sweep", "false-done | false-closed | ledger-not-applied", True),
    ("three no-progress dispatches — plain resumes and respawns with a new strategy alike — exhaust an agent: dispatch refuses the next one, sweep --fix comments the escalation on the issue and the epic, nothing closes", "cmd_dispatch + sweep_retries", "agent-exhausted: 3 dispatches without a new commit (R resumes, P respawns)", True),
    ("the second identical failure is a respawn with the failure context attached, never a third identical resume: --respawn marks it in the stamp", "cmd_dispatch --respawn + skills/wave/SKILL.md step 4", ".setwave.json respawns field; 'respawn with a new strategy' on dispatch", True),
    ("wave stats measures the waves' escalation mix: plain resumes against respawns, from the dispatch log", "cmd_stats <- log_run <- cmd_dispatch", "dispatch escalations: R plain resumes, P respawns with a new strategy", True),
    ("an exhausted worktree is its own exclusive state, never ready", "candidates -> liveness", "agent-exhausted: N resumes without a new commit — dispatch refuses", True),
    ("doctor reports the retry ceiling, and with --epic the state sweep, both soft", "cmd_doctor -> sweep_retries, sweep_epic", "! no agent past the retry ceiling (3 no-progress dispatches ...) / ! state sweep of <epic>", True),
    ("a command run inside a worktree never re-points the registry: it names the main checkout", "Repo.from_cwd (--git-common-dir)", "repos.json path stays the main checkout; a worktree or missing path is repaired to it", True),
    ("a ref to a repo with no checkout is size-checked, cloned into the first search path, registered, and the command continues", "Repo.get -> clone_repo", "the size on GitHub, then 'cloned owner/name into …'; repos.json gains the path", True),
    ("a command that only reads (epics, status, why, stats, guarantees) never clones, registers or repairs the registry: a repo with no checkout is 'not cloned', with the commands that fix it", "Repo.get(read=True) <- cmd_epics, cmd_status, cmd_why; stats and guarantees resolve no repo (tests/test_read_never_clones.py)", "'owner/name: not cloned — gh repo clone …'; no clone, no new checkout, repos.json byte-identical; next, dispatch, prepare and prompt still clone", True),
    ("a clone is never shallow: worktrees, merge-tree and --merged need history", "clone_repo (no --depth, is-shallow-repository refused)", "a shallow result exits with 'need history' and registers nothing", True),
    ("cloning asks above clone_ask_over_mb (registry, default 500 MB): the command is printed instead", "clone_repo's diskUsage gate", "'over the 500 MB … gh repo clone owner/name …', nothing cloned or registered", True),
    ("scan and Repo.get agree on the checkout: the registry wins, a second checkout is reported, a dead path is repaired", "find_checkouts + cmd_repos scan", "'another checkout at … — the registry keeps …'", True),
    ("first run in a repo is a wizard: everything detectable is gathered into one proposal, every line marked detected (a file says so) or guessed (convention), and nothing is executed to test a candidate", "cmd_doctor/cmd_dispatch -> unconfirmed -> init_proposal", "doctor prints `wave init <slug> — proposal …` for a repo with no `.wave.json` and no confirmed entry", True),
    ("an answer is written once and never asked again: a `.wave.json`, a `confirmed_at` entry or keys typed by hand silence the proposal; `wave init --yes` / `--from <file>` write it, `--again` is the only reopen", "cmd_init -> accept_proposal + unconfirmed", "`wave init` on an answered repo: `answered already — nothing is asked twice`", True),
    ("with no gate found and no answer, dispatch still refuses and the refusal is the proposal itself, not a pointer to documentation", "cmd_doctor's gate check <- init_proposal", "✗ gate is declared and real: the proposal above is what `wave init --yes` would write for it", True),
    ("doctor from outside any repo reports the registry and the search paths, not just a refusal", "cmd_doctor's default=None branch", "'the registry (…) lists …; search paths: …'", True),
    ("per-repo gh account token, global login untouched", "Repo._env", "GH_TOKEN per call", True),
    ("the per-account token is read from gh's stdout only: a stderr notice never reaches GH_TOKEN, and a stdout that is not one non-empty line is refused with the account named", "token_of <- Repo._env, clone_repo", "GH_TOKEN stays exactly tok-w under a stderr warning; `printed something that is not a token` names --user w", True),
    ("an epic follows sub-issues and blockers into other repos; plan --slug creates there", "tree + candidates, cmd_plan", "keys owner/name#N, gh -R owner/name", True),
    ("wave epics lists every open epic root across the registry's repos, readiest first, one line ending in the exact command to continue", "cmd_epics -> epics_of, epic_stats", "an epic is open, has sub-issues or the `epic` label, and is nobody's sub-issue; a closed epic never appears; --json feeds the SKILL's step 0", True),
    ("every run is logged", "log_run", "~/.config/setwave/log.jsonl", False),
    ("the script never force-pushes, resets, stashes, or deletes", "by absence", "grep the source for 'force', 'reset --hard', 'stash', 'rm -rf': zero hits", True),
    ("the e2e run writes only to a sandbox: never the plugin's own repo, a name without -sandbox only with --any-repo", "scripts/e2e.py check_target", "e2e refused: ...", True),
    ("the e2e fake agent pushes only its issue's own branch, never the base", "scripts/fake_agent.py check_branch", "<branch> is not the branch of #N", True),
    # the guard hooks (hooks/guards.py): the prose rules of templates/agent.md, enforced by the environment. All fail open.
    ("no AI attribution in a commit or PR-body command (fail open: a broken guard exits 0)", "hooks/guards.py attribution <- settings PreToolUse[Bash]", "exit 2: attribution-guard: this command carries AI attribution (...) — drop the trailer", True),
    ("no forbidden git command through Bash — gc --prune, reflog expire, stash, reset --hard, clean -f, push --force, branch -D, rm -rf — each refusal naming the safe alternative (fail open: a broken guard exits 0)", "hooks/guards.py forbidden-git <- settings PreToolUse[Bash]", "exit 2: forbidden-git-guard: `git stash` is refused: commit the work to a branch instead", True),
    ("no secret file's contents are printed — the registry's repos.json, .env, credentials, auth.json; ls, stat and grep -c stay open (fail open: a broken guard exits 0)", "hooks/guards.py secret-read <- settings PreToolUse[Bash]", "exit 2: secret-read-guard: use `ls -la`, `stat` or `grep -c` instead", True),
    ("a guard hook whose recorded guards.py is gone is named, never read as installed: status says `missing target` with the path, doctor warns, install replaces the dead entry; status/doctor run only the plugin's own guards.py, never a path read from settings; `$CLAUDE_PROJECT_DIR/hooks/guards.py` is active only when byte-identical to it, else `untrusted`", "guard_entries / guard_health <- cmd_hooks, cmd_doctor", "! guard hooks installed: 0/5 active, missing target: attribution -> /…/0.7.0/hooks/guards.py — the plugin moved, `wave hooks install`", True),
    ("the guards live where they cannot leak (#114): install writes .claude/settings.local.json by default — per-user, outside git, never an absolute path in a tracked file, the checkout's porcelain stays empty (the ignore line goes to .gitignore, or to .git/info/exclude with a plain note when a .gitignore edit would dirty the checkout); --shared writes .claude/settings.json; status and doctor read settings.json, settings.local.json and ~/.claude/settings.json and say which file each guard runs from", "guard_sources / guard_scan / trusted_files / ensure_local_ignored <- cmd_hooks, cmd_doctor", "! guard hooks installed: 0/5 active, missing: attribution … — `wave hooks install`; `hooks status` active  .claude/settings.local.json", True),
    ("no Agent dispatch whose prompt lacks the contract sections — where, task, gate, delivery, Done when; a fork is exempt (fail open: a broken guard exits 0)", "hooks/guards.py dispatch-contract <- settings PreToolUse[Task]", "exit 2: dispatch-contract-guard: it lacks the dispatch contract: the gate to run, ...", True),
    # the skill-lint (scripts/validate_skills.py): a skill whose frontmatter is broken silently stops being offered to the tooling
    ("no skill whose frontmatter is broken — name kebab matching its directory, a description of at least 40 chars, no dead template link", "ci.yml skill-lint <- validate_skills.py", "CI red: skills/<dir>/SKILL.md: name `X` differs from its directory ...", True),
    ("dois agentes do mesmo lote nunca recebem o mesmo recurso", "cmd_dispatch -> seat_plan",
     "dispatch refused: 3 issues, 2 SIMULATOR free; each prompt of the batch carries its own `id={SIMULATOR}`", True),
    # cost brakes (#119): a caption on a screen once cost ~600k tokens because nothing slowed the wave down
    ("a dispatch with a budget stamps the ceiling per issue and the prompt carries it with the stop-at-80% rule; `budget` in .wave.json is the default, --budget overrides", "cmd_dispatch --budget -> render_prompt, stamp; budget_note", "the `## Teto de custo` block of `wave prompt`; the stamp's `budget`", True),
    ("wave stats shows spend vs ceiling per issue, read from the usage file the prompt tells the agent to append to", "cmd_stats -> budget_rows, tokens_used", "the budget section of `wave stats`", True),
    ("prepare classifies the issue small / medium / large by Done-when items and cited files; a small one runs as one agent with no judge/fix phase", "issue_size -> handoff_block, cmd_prepare; the SKILL's step 3", "the handoff's `Size:` line", True),
    ("the Size line follows the final Done when: amend recomputes the line prepare stamped (it can predate the owner's answers) and dispatch prints the classification from the body it dispatches", "cmd_amend -> refresh_size; cmd_dispatch -> size_note(issue_size)", "Size: medium (4 Done-when items, ...) where prepare had stamped small (0 items)", True),
    ("the Miller attention gate (#126, the kit's META 5 / TETO DURO 7 / acima de 7 reproves): lint fails (exit != 0) on vermelho with the split-the-issue message, warns on âmbar with exit 0, prints nothing new on verde, and every Size stamp (prepare, amend, refresh, dispatch) carries `Miller: <class>`", "cmd_lint -> lint_body -> miller_class; issue_size -> size_note", "wave lint o/r#74 exits 1 naming the ceiling; the boundary 4/5/6/7/8 per dimension is pinned in tests/test_pure.py", True),
    ("a concerns verdict whose findings all carry scope:true is not a fix round: judge says so and the owner is asked accept / follow-up", "verdict_problems + judge_check -> cmd_judge; the SKILL's step 5", "`scope-only concerns` in `wave judge` output", True),
    ("#134: a mechanical fake-done scan (the REALITY_PATTERNS classes) runs on what the PR delivers — the added diff lines, the destination paths the diff headers name, and the PR body minus its echoed ledger — before the judge spawns; a BLOCKER grade refuses — at judge time before any spawn, at merge time re-run by judge_check at the same scope — and MAJOR (context-line matches only) never refuses, it rides the judge prompt; the verdict echoes the grade in `reality`, the kernel never trusts that echo", "cmd_judge + judge_check -> judge_reality", "`reality scan:` line; JUDGE-REALITY-BLOCKER[...]; the verdict schema's `reality` field; tests/test_reality.py", True),
    ("#135: a blocking finding without cited evidence is refused, never silently demoted — every finding may carry an `evidence` kind (executed|verified|inferred|proposed, validated against the enum) and a `quote`, and a blocking one must carry `verified` or `executed` plus the `quote` it cites, or `judge_check` refuses with JUDGE-EVIDENCE and the judge spawns again with the reason; nits never need evidence and never block", "verdict_problems + judge_check -> cmd_judge", "JUDGE-EVIDENCE[...]; the verdict schema's `evidence`/`quote`; tests/test_judge.py (Evidence, Docs)", True),
    ("lint warns when the title/body promises a visible result (tela, copy, layout) and no Done-when item verifies one", "lint_body (title=) -> VISIBLE", "WARNING: ... promises a visible result ...", True),
    ("dispatch refuses a prompt whose gate still carries a placeholder no seat resolves", "cmd_dispatch + render_prompt -> unresolved_seats", "dispatch/prompt refused: the gate carries {SIMULATOR} and no seat resolves it", True),
    ("merge never arms the CI wait for a repo that cannot produce checks, even when the checks read fails; every NO-CI stop — the verify gate's, the no-evidence refusal's and the wait's — prints the ready gh pr merge command", "merge_ci_step + match_head_commit_cmd <- cmd_merge", "NO-CI stop in seconds with `gh pr merge <N> -R <slug> --squash --match-head-commit <sha>`", True),
    ("the smart zone keeps every implementer in the context band where models perform best (#121): `smart_zone` in .wave.json validated exactly like `budget` (positive int, default 100000 — the owner's heuristic, never claimed as science), the Size line states the fit of a crude documented context estimate, dispatch warns `!` with split advice over the zone and never refuses, and stats/agents show spend and state vs zone", "zone_of -> size_note, cmd_dispatch, budget_rows, cmd_agents", "the zone clause of the Size line; the `!` over-zone warning; the zone words in `wave stats` and `wave agents` — estimate wording everywhere", True),
    ("seat progress is visible without running any command once armed (#116): `agents --line` renders `setwave: N working · N stalled · N done(#PR) · N dead` (one line, < 120 chars, exit 0 always) from local stamps/state alone — never gh, never a Repo, never a registry write, the empty line outside a wave repo — its done bucket is the PR cache every `pr_states()` refreshes, the chaining statusLine snippet ships in statusline/README.md (dispatch prints it, `init --yes` and `hooks install` offer it, never replacing the user's own), the SKILL mandates the chat seat table at every agent event, and every spawn is named wave-<N> so the host's native rows render", "cmd_agents --line / main <- seat_line <- pr cache; statusline/README.md; skills/wave/SKILL.md; tests/test_progress_bar.py", "`wave agents --line` in a wave repo, outside one and with no seats; dispatch prints the segment and the wave-<N> naming; the Docs tests fail if the SKILL mandate, the README or the guarantee leave", True),
    (WAVE_BAR_RULE + ": `agents --bars` renders `wave ▓▓▓▓░░░░ 2/4 (merged)` (#148) from the roster `dispatch` records in waves.json, counted against the PR cache — never gh, never a Repo, never a write, empty line and exit 0 outside a wave repo, with no roster or on a broken one; `--line --bars` print both lines in one process, `bar()` fills `round(8 * done / total)` capped at the 8 cells and omits the bar when total = 0", "cmd_dispatch -> note_wave; main --bars / bars_line <- wave_roster, pr_cache; statusline/README.md; tests/test_progress_bar.py", "`wave agents --bars` in a wave repo, outside one, with no roster and with a broken one; dispatch prints the `--line --bars` command; the Docs tests fail if the README or the guarantee leave", True),
    ("the owner's own progress bars render on `agents --bars` (#149): `.wave.json` `progress` names a JSON file the orchestrator edits by hand — the setwave only reads it, never writes it, never gh; each `bars` entry renders with the same `bar()` after the wave bar, ` · `-separated, alone when no wave roster exists; a bar without a label, a non-integer done/total, or total <= 0 is skipped, newlines in label/note are flattened, a relative path resolves against the repo root and `~` expands, and a missing or broken file changes nothing (exit 0)", "bars_line -> user_bars; main --bars; statusline/README.md; docs/decisions/010", "tests/test_progress_bar.py: the two user bars after the wave bar; user bars alone without a roster; the relative path against the repo root and `~`; a missing/broken file changing nothing; an invalid bar skipped and newlines flattened; the Docs tests fail if the README or the guarantee leave", True),
    # the data path reads in parallel (#167): the output is the serial command's, byte for byte
    ("verify reads its PRs through a pool capped at DATA_WORKERS, and each PR's fetch overlaps its gh reads, yet every row, the `--json` shape and the exit code stay exactly the serial command's — nothing prints from a thread", "cmd_verify, verify_one", "tests/test_perf.py: reversed completion order still prints in the selection's order; the worker cap held; the exit code is the serial one", True),
    ("epics scans the registry's repos in parallel and its stderr skip lines still leave one per repo in alphabetical slug order after the phase, whatever order the reads finished in; find_checkouts' walk is cached per search path per process, so two lookups (misses included) run `git remote get-url origin` once, and a checkout `clone_repo` creates is still found (the cache drops)", "cmd_epics, scan_checkouts <- find_checkouts, clone_repo", "tests/test_perf.py: skip slugs alphabetical under a reversed-completion fake; two lookups and two not-cloned misses walk the search path once", True),
    ("next, agents and verify read in parallel without re-asking GitHub: candidates warm one `open_prs` per repo before their blocked_by reads; agents ask the PR states once BEFORE its pool and print rows sorted by issue; blocked_by and parent call the paginated endpoint directly — one gh call per issue — and an endpoint GitHub answers `not found` for is asked once per repo and process, while any other gh failure stays absent/unknown as before", "candidates, agent_rows <- cmd_agents, blocked_by, parent", "tests/test_perf.py: one open-PR query per repo; one `gh pr list` warms the agents pool and the rows print sorted by issue; one gh call per issue and zero after the not-found answer (FAKE_GH_NO_DEPS)", True),
    ("#139: the `quote` a blocking finding cites is grounded — `judge_check` re-reads the cited file at the verdict's head (read-only `git show head:file`, never the working tree, never cached between judge and merge) and refuses with JUDGE-EVIDENCE — 'quote not found in the cited file' — when the quote is not a substring of it after the one normalization (runs of whitespace collapse to a single space — spaces, tabs, newlines, at the ends too; case, punctuation and the words are compared exactly) or when the file does not exist at that head; the quote's distance from the cited line is the judge's contract, never a mechanical one; nits are never grounded", "judge_check -> quote_problems <- cmd_judge, cmd_merge", "JUDGE-EVIDENCE[quote not found in the cited file]; tests/test_judge.py (QuoteGrounding, Docs)", True),
    ("an agent's gate is what the repo declares in origin/<base>'s `.wave.json` (#113): a `gate` in the registry entry is only a fallback for a repo that declares none, and the one override is the `gate_explicit` marker `wave repos add . --gate ...` writes — doctor ✗s a registry gate that differs from the repo's, naming both gates and the fix, `facts` carries `gate_origin`, and dispatch's header names where the gate came from", "Repo._load_cfg, cmd_repos add, cmd_doctor, cmd_facts, cmd_dispatch", "tests/test_gate_origin.py: the stale registry gate loses to .wave.json; the marked override stands; doctor ✗s the difference and names the fix", True),
]


def cmd_guarantees(default: Repo | None, a):
    """What the plugin promises, where each promise is enforced, and whether a test pins it."""
    # the one guarantee this command proves by itself: no command line in this file is a forbidden git operation.
    # Only argument lists are scanned (a token in quotes next to its verb), so prose and this table do not count.
    forbidden = [('"push"', '--force'), ('"reset"', '"--hard"'), ('"stash"',), ('"clean"', '"-f'), ('"branch"', '"-D"'), ('"rm"', '"-rf"'), ('"gc"', '--prune'), ('"reflog"', '"expire"')]
    for src in sorted(HERE.glob("*.py")):  # wave.py and the scripts beside it: e2e.py, fake_agent.py
        for i, line in enumerate(src.read_text().splitlines(), 1):
            for combo in forbidden:
                if all(tok in line for tok in combo) and "forbidden = [" not in line:
                    raise SystemExit(f"{src.name} line {i} builds a forbidden git command: {line.strip()}")
    rows = [(g, w, h, t) for g, w, h, t in GUARANTEES]
    if a.json:
        print(json.dumps([{"guard": g, "enforced_by": w, "visible_as": h, "tested": t} for g, w, h, t in rows], indent=2)); return
    tested = sum(1 for r in rows if r[3])
    print(f"{len(rows)} guarantees, {tested} pinned by a test, {len(rows) - tested} enforced but untested (tests: `python3 -m unittest discover -s tests -v`)\n")
    for g, w, h, t in rows:
        print(f"  {'✓' if t else '!'} {g}\n      where: {w}   seen as: {h}")
    if tested < len(rows):
        print("\n! = the guard exists in code and was exercised by hand; nothing fails yet if someone removes it.")


# ---------------------------------------------------------------- plan

def fill_refs(body: str, numbers: dict[str, int]) -> str:
    """{{key}} -> #N (a mention); {{key.n}} -> N (bare, for branch names and `Closes #`)."""
    for kk, num in numbers.items():
        body = body.replace("{{" + kk + ".n}}", str(num)).replace("{{" + kk + "}}", f"#{num}")
    return body


def template_problems(repo: "Repo", d: Path, rows: list[list[str]]) -> list[tuple[str, list[str]]]:
    """(key, missing headings) for each body that lacks a `## ` section the repo's own issue template
    requires: `.claude/issue-templates/<label>.md` for the row's first labelled type, else `default.md`.
    No template, no charge — the plugin's contract stays the one `wave lint` charges on GitHub."""
    tdir = repo.root / ".claude" / "issue-templates"
    if not tdir.is_dir():
        return []
    out = []
    for k, _, labels, _ in rows:
        tpl = next((tdir / f"{l.strip()}.md" for l in labels.split(",") if (tdir / f"{l.strip()}.md").exists()), None)
        if tpl is None and (tdir / "default.md").exists():
            tpl = tdir / "default.md"
        if tpl is None:
            continue
        need = [l.strip() for l in tpl.read_text().splitlines() if l.startswith("## ")]
        body = (d / f"{k}.md").read_text().splitlines()
        missing = [h for h in need if not any(l.strip() == h for l in body)]
        if missing:
            out.append((k, missing))
    return out


def cmd_plan(default: Repo | None, a):
    """Create an epic's issues from a directory: <dir>/index.tsv, <dir>/deps.tsv, <dir>/<key>.md.

    index.tsv:  key<TAB>title<TAB>labels(comma or -)<TAB>parent   (parent = a key created earlier, '#12' for an existing issue, or '-')
    deps.tsv:   blocked-key<TAB>blocker   (blocker = a key, or '#12' for an existing issue)
    Bodies may reference issues as {{key}} (-> #N) or {{key.n}} (-> N, for branch names); filled once every issue exists.
    Creates in order, links sub-issues, wires blocked_by, applies --milestone, writes numbers.json — the map hits
    disk as each issue lands (#164), so a run that dies partway leaves a re-runnable directory: re-running without
    --force finds its own issues by the map, repairs labels, fills the references and creates nothing new; a stale
    map or a duplicate title this plan did not create still refuses.
    """
    repo = Repo.get(a.slug) if a.slug else default
    if repo is None:
        raise SystemExit("run inside the repo or pass --slug owner/name")
    d = Path(a.dir)
    rows = [l.split("\t") for l in (d / "index.tsv").read_text().splitlines() if l.strip() and not l.startswith("#")]
    deps = [l.split("\t") for l in (d / "deps.tsv").read_text().splitlines() if l.strip() and not l.startswith("#")] if (d / "deps.tsv").exists() else []
    for r in rows:
        if len(r) != 4:
            raise SystemExit(f"index.tsv row needs 4 tab-separated fields: {r}")
        if not (d / f"{r[0]}.md").exists():
            raise SystemExit(f"missing body {d / (r[0] + '.md')}")
    problems = template_problems(repo, d, rows)
    if problems and not a.force:
        raise SystemExit("plan refused: " + "; ".join(f"{k} lacks the repo template's {', '.join(m)}"
                                                      for k, m in problems) + " (`--force` creates anyway)")
    if a.dry_run:
        for k, title, labels, parent in rows:
            print(f"{k:<6} parent={parent:<6} [{labels}] {title}")
        print(f"{len(rows)} issues, {len(deps)} dependencies — nothing created")
        return
    nj = d / "numbers.json"
    numbers: dict[str, int] = {}
    ids: dict[str, int] = {}
    if nj.exists() and not a.force:
        # a previous run of this same plan died partway (#164): its key->number map says which issues are
        # already in place, and this run finishes them instead of refusing — or worse, duplicating
        numbers = json.loads(nj.read_text())
        for k, title, _, _ in rows:
            if k not in numbers:
                continue
            try:
                iss = repo.issue(int(numbers[k]))
            except (SystemExit, ValueError) as e:
                if not (isinstance(e, SystemExit) and endpoint_missing(str(e))):
                    raise
                iss = None
            if iss is None or iss.get("title") != title:
                raise SystemExit(f"{nj} names #{numbers[k]} for {k!r}, but that is not an issue titled {title!r} "
                                 f"in {repo.slug}: the map is not this plan's. Fix or delete {nj} (or pass --force "
                                 f"to create a second copy on purpose).")
        have = [k for k, _, _, _ in rows if k in numbers]
        if have:
            print(f"finishing the interrupted run: {', '.join(f'{k} -> #{numbers[k]}' for k in have)} exists already", flush=True)
    if not a.force:
        pending = [r for r in rows if r[0] not in numbers]
        if pending:
            existing = {i["title"] for i in json.loads(repo.gh(["issue", "list", "-R", repo.slug, "--state", "all", "--limit", "500", "--json", "title"]))}
            dup = [t for _, t, _, _ in pending if t in existing]
            if dup:
                raise SystemExit(f"{len(dup)} title(s) already exist as issues in {repo.slug} (e.g. {dup[0]!r}) and {nj} "
                                 f"does not record them as this plan's: re-running would duplicate them. Pass --force to create anyway.")
    step = "creating issues"
    try:
        for k, title, labels, parent in rows:
            wanted = [x.strip() for x in labels.split(",") if x.strip() and x != "-"]
            if k in numbers:
                iss = repo.issue(numbers[k])  # read again, for the id and the labels: the map vouches it is this plan's
                ids[k] = iss["id"]
                print(f"#{numbers[k]}: {k} already exists from the interrupted run", flush=True)
            else:
                body = fill_refs((d / f"{k}.md").read_text(), numbers)
                cmd = ["issue", "create", "-R", repo.slug, "--title", title, "--body", body]
                for l in wanted:
                    cmd += ["--label", l]
                if a.milestone:
                    cmd += ["--milestone", a.milestone]
                url = repo.gh(cmd).strip()
                n = int(url.rstrip("/").split("/")[-1])
                numbers[k] = n
                nj.write_text(json.dumps(numbers, indent=2))  # the map hits disk as each issue lands, never only at the end
                step = f"reading #{n} back ({k})"
                iss = repo.issue(n)
                ids[k] = iss["id"]
                print(f"{k} -> #{n}", flush=True)
            step = f"checking the labels of {k} (#{numbers[k]})"
            missing = [l for l in wanted if l not in [x["name"] for x in iss.get("labels", [])]]
            for l in missing:  # a gh call can leave a --label off: the issue never stays half-labelled (#164)
                try:
                    repo.gh(["issue", "edit", str(numbers[k]), "-R", repo.slug, "--add-label", l])
                except SystemExit as e:
                    raise SystemExit(f"#{numbers[k]} ({k}): label {l!r} is missing on the issue and could not be added: {e}")
                if l not in [x["name"] for x in repo.issue(numbers[k]).get("labels", [])]:
                    raise SystemExit(f"#{numbers[k]} ({k}): label {l!r} is missing and `gh issue edit --add-label` did not keep it")
                print(f"#{numbers[k]}: label {l} added", flush=True)
            if parent and parent != "-":
                parent_n = int(parent[1:]) if parent.startswith("#") else numbers[parent]   # "#12" = an existing issue
                if ids[k] not in [s["id"] for s in repo.sub_issues(parent_n)]:  # never linked twice
                    step = f"linking {k} (#{numbers[k]}) under #{parent_n}"
                    repo.api(f"repos/{repo.slug}/issues/{parent_n}/sub_issues", "POST", {"sub_issue_id": ids[k]})
        for blocked, blocker in deps:
            blocker_id = repo.issue(int(blocker[1:]))["id"] if blocker.startswith("#") else ids[blocker]   # "#12" = existing
            if blocker_id not in [s["id"] for s in repo.blocked_by(numbers[blocked])]:
                step = f"wiring the blocked_by link of #{numbers[blocked]}"
                repo.api(f"repos/{repo.slug}/issues/{numbers[blocked]}/dependencies/blocked_by", "POST", {"issue_id": blocker_id})
            print(f"#{numbers[blocked]} blocked by {blocker if blocker.startswith('#') else '#' + str(numbers[blocker])}", flush=True)
        for k, title, labels, parent in rows:  # bodies that referenced later issues get their numbers now
            body = (d / f"{k}.md").read_text()
            if re.search(r"\{\{[\w.]+\}\}", body):
                step = f"filling the references of {k} (#{numbers[k]})"
                repo.gh(["issue", "edit", str(numbers[k]), "-R", repo.slug, "--body", fill_refs(body, numbers)])
                print(f"#{numbers[k]}: references filled", flush=True)
    except SystemExit as e:
        raise SystemExit(f"wave plan failed at {step}: {e}\ncreated so far: "
                         f"{', '.join(f'{k} -> #{n}' for k, n in numbers.items()) or '(nothing)'}; the key->number map is in {nj} — "
                         f"re-run `wave plan {d}` (no --force) and it resumes from there")
    print(f"\n{len(rows)} issues created; key->number map in {nj}", flush=True)


# ---------------------------------------------------------------- adopt

ADOPT_NOTE_TAG = "`wave adopt`"
ADOPT_NOTE = (ADOPT_NOTE_TAG + ": this issue has no `## Done when` list, so `next` cannot tell done from to-do "
              "and a PR cannot carry its ledger. Add one — every item an observable criterion: a test that "
              "passes, a command that prints what it should.")


def textual_deps(text: str, slug: str) -> set[tuple[str, int]]:
    """The (owner/name, n) of every textual dependency in `text`: a verb (`depends on`, `blocked by`, `after`,
    `needs`) followed by a ref — a bare #N is this repo's issue, `owner/name#N` another repo's."""
    return {(m.group(1) or slug, int(m.group(2))) for m in DEPENDS.finditer(text)}


def pick_by_selector(issues: list[dict], milestone: str | None, label: str | None) -> list[dict]:
    """The issues that carry the milestone title or the label, in `gh issue list` order."""
    if milestone:
        return [i for i in issues if (i.get("milestone") or {}).get("title") == milestone]
    return [i for i in issues if label in {l["name"] for l in i["labels"]}]


def cmd_adopt(default: Repo | None, a):
    """Turn an existing milestone, label or explicit issue list into an epic the plugin can run: `--epic N`
    designates the epic, or one is created titled after the milestone/label with the `epic` label — a title
    an open issue already carries is reused, one a closed issue carries refuses with `ADOPT-TITLE-EXISTS`
    (reopening is the owner's call, `--epic N` is the explicit door into it). Every
    selected open issue is attached as a sub-issue — one that already has a parent is reported, not moved —
    and the textual dependencies written in bodies and comments become real `blocked_by`. A body without a
    `## Done when` gets a comment asking for observable criteria, never an edit, and the `wave lint` output
    rides the report. Every read happens before any write, so a second run adds nothing twice."""
    repo = Repo.get(a.slug) if a.slug else default
    if repo is None:
        raise SystemExit("run inside the repo or pass --slug owner/name")
    if bool(a.milestone) + bool(a.label) + bool(a.issues) != 1:
        raise SystemExit('select the issues one way: --milestone "<title>", --label <name>, or issue refs')
    if a.issues and not a.epic:
        raise SystemExit("explicit refs need an epic to join: --epic N")
    issues = json.loads(repo.gh(["issue", "list", "-R", repo.slug, "--state", "all", "--limit", "500",
                                 "--json", "number,id,title,body,state,labels,milestone"]))
    if a.issues:
        picked = []
        for ref in a.issues:
            r, n = parse_ref(ref, repo)
            if r.slug != repo.slug:
                raise SystemExit(f"{key(r, n)}: adopt adopts one repo's issues at a time; run it again for {r.slug}")
            iss = r.issue(n)
            if iss["state"] != "open":
                print(f"{key(r, n)}: closed, not adopted")
                continue
            picked.append(iss)
    else:
        picked = [i for i in pick_by_selector(issues, a.milestone, a.label) if i["state"] == "open"]
    if not picked:
        sel = f'milestone "{a.milestone}"' if a.milestone else f'label "{a.label}"' if a.label else "the refs given"
        raise SystemExit(f"no open issue selected: nothing in {repo.slug} carries {sel}")

    epic_repo, epic_n, created = repo, None, False
    if a.epic:
        epic_repo, epic_n = parse_ref(a.epic, repo)
    else:  # read before create: a second adopt finds the epic the first one made and reuses it
        title = a.milestone or a.label
        hit = next((i for i in issues if i["title"] == title and i["state"] == "open"), None)
        closed = next((i for i in issues if i["title"] == title and i["state"] == "closed"), None)
        if hit is None and closed is not None:  # a closed epic: refusing, never reopening one alone
            raise SystemExit(f'ADOPT-TITLE-EXISTS: "{title}" is {key(repo, closed["number"])} (closed) '
                             f'— pass --epic {closed["number"]} to adopt into it explicitly')
        epic_n = hit["number"] if hit else None
    where = f'milestone "{a.milestone}"' if a.milestone else f'label "{a.label}"' if a.label else "explicit refs"
    print(f"adopt {repo.slug}: {where} — {len(picked)} open issue(s)")

    attached = set()
    if epic_n is not None:
        attached = {(slug_of_api(s["repository_url"]), s["number"]) for s in epic_repo.sub_issues(epic_n)}

    # reads: parent, existing blockers, comments — per issue, before any write below
    entries, unreadable = [], []
    for iss in sorted(picked, key=lambda i: i["number"]):
        n, body = iss["number"], iss.get("body") or ""
        bodies = [c.get("body") or "" for c in repo.api(f"repos/{repo.slug}/issues/{n}/comments")]
        body_deps = textual_deps(body, repo.slug)
        comment_deps = textual_deps("\n".join(bodies), repo.slug) - body_deps
        blockers, unread = [], []
        for slug, dn in sorted((body_deps | comment_deps) - {(repo.slug, n)}):
            try:
                blockers.append((slug, dn, Repo.get(slug).issue(dn)["id"]))
            except SystemExit:
                unread.append((slug, dn, n))
        unreadable += unread
        entries.append({"n": n, "id": iss["id"], "title": iss["title"], "parent": repo.parent(n),
                        "comment_deps": comment_deps, "blockers": blockers,
                        "wired": {(slug_of_api(b["repository_url"]), b["number"]) for b in repo.blocked_by(n)},
                        "attach": epic_n is None or (repo.slug, n) not in attached,
                        "epic_itself": epic_n is not None and (epic_repo.slug, epic_n) == (repo.slug, n),
                        "nudge": done_when(body) is None
                                 and not any(ADOPT_NOTE_TAG in t and "## Done when" in t for t in bodies),
                        "lint": lint_body(body, n, issue_type(iss))})

    if epic_n is None and not a.dry_run:
        name = a.milestone or a.label
        url = repo.gh(["issue", "create", "-R", repo.slug, "--title", name, "--label", "epic", "--body",
                       f"`wave adopt` gathered the open issues of {repo.slug} that carried the "
                       f"{'milestone' if a.milestone else 'label'} \"{name}\" under this issue and wired "
                       f"their textual dependencies as blocked_by."])
        epic_n, created = int(url.strip().rstrip("/").split("/")[-1]), True
    if epic_n is None:  # a dry run with no epic to reuse: only the promise of one
        print(f'epic: would create one titled "{a.milestone or a.label}" with the `epic` label')
    else:
        print(f"epic: {key(epic_repo, epic_n)} (" + (f"created from {where}, label `epic`)" if created else "existing)"))

    counts = {"attached": 0, "wired": 0, "commented": 0}
    for e in entries:
        n, notes = e["n"], []
        if e["parent"] is not None:
            notes.append("already has a parent: " + key(Repo.get(slug_of_api(e["parent"]["repository_url"])),
                                                        e["parent"]["number"]) + " — reported, not moved")
        elif e["epic_itself"]:
            notes.append("is the epic")
        elif not e["attach"]:
            notes.append("already a sub-issue")
        elif a.dry_run:
            notes.append("would attach as a sub-issue")
        else:
            epic_repo.api(f"repos/{epic_repo.slug}/issues/{epic_n}/sub_issues", "POST", {"sub_issue_id": e["id"]})
            counts["attached"] += 1
            notes.append("attached")
        for slug, dn, bid in e["blockers"]:
            if (slug, dn) in e["wired"]:
                notes.append(f"already blocked by {slug}#{dn}")
            elif a.dry_run:
                notes.append(f"would wire blocked by {slug}#{dn}")
            else:
                repo.api(f"repos/{repo.slug}/issues/{n}/dependencies/blocked_by", "POST", {"issue_id": bid})
                counts["wired"] += 1
                notes.append(f"blocked by {slug}#{dn}" + (" (from a comment)" if (slug, dn) in e["comment_deps"] else ""))
        if e["nudge"]:
            if a.dry_run:
                notes.append("would comment: no `## Done when`")
            else:
                repo.gh(["issue", "comment", str(n), "-R", repo.slug, "--body", ADOPT_NOTE])
                counts["commented"] += 1
                notes.append("commented: no `## Done when` (asked for observable criteria)")
        print(f"  #{n} {e['title'][:50]} — " + ("; ".join(notes) if notes else "nothing to do"))
        for m in e["lint"]:
            print(f"      lint: {m}")
    if unreadable:
        print("could not read: " + ", ".join(f"{slug}#{dn} (wanted by #{n})" for slug, dn, n in unreadable))
    print(f"{counts['attached']} sub-issue(s) attached, {counts['wired']} blocked_by wired, "
          f"{counts['commented']} Done-when ask(s) commented" + (" — nothing written (--dry-run)" if a.dry_run else ""))


# ---------------------------------------------------------------- main

def main(argv=None):
    p = argparse.ArgumentParser(prog="wave", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", help="path inside the default repo (default: cwd)")
    s = p.add_subparsers(dest="cmd", required=True)

    x = s.add_parser("repos", help="registry: list | add <path> [--slug] [--account] [--base] [--gate ...] [--protected ...] | scan")
    x.add_argument("action", choices=["list", "add", "scan"]); x.add_argument("path", nargs="?"); x.add_argument("--slug"); x.add_argument("--account"); x.add_argument("--base"); x.add_argument("--worktree-prefix", help="where worktrees go, e.g. ~/kyte-worktrees/demeter-  (default ../<repo>-)"); x.add_argument("--gate", nargs="*"); x.add_argument("--protected", nargs="*")
    x = s.add_parser("facts", help="what was discovered about repos"); x.add_argument("slugs", nargs="*")
    x = s.add_parser("init", help="first run in a repo: print the one proposal (every line detected or guessed); --yes accepts it, --from <file> writes an edited proposal file, --again reopens a repo already answered")
    x.add_argument("slug", nargs="?", help="owner/name, when not running inside the repo")
    x.add_argument("--yes", action="store_true", help="accept the whole proposal, guessed lines included")
    x.add_argument("--from", dest="from_file", metavar="FILE", help="write an edited init-proposal.json as the answer")
    x.add_argument("--again", action="store_true", help="re-propose for a repo already answered (a `.wave.json` or a confirmed entry)")
    x = s.add_parser("next", help="leaf issues ready to dispatch"); x.add_argument("epic"); x.add_argument("--batch", type=int, default=4); x.add_argument("--json", action="store_true")
    x = s.add_parser("epics", help="every open epic across the registry's repos (--slug / --repo for one), readiest first: leaves, closed, ready, blocked, in progress, last status comment"); x.add_argument("--slug", help="owner/name: scan that repo instead of the whole registry"); x.add_argument("--repo", default=argparse.SUPPRESS, help="path inside a repo: scan that repo instead of the whole registry"); x.add_argument("--json", action="store_true", help="one object per epic, for the SKILL's step 0")
    x = s.add_parser("dispatch", help="create worktrees + prompt files (runs doctor and refuses issues that are not READY)"); x.add_argument("issues", nargs="+"); x.add_argument("--dry-run", action="store_true"); x.add_argument("--force", action="store_true"); x.add_argument("--warm", action="store_true", help="Rust: `cargo fetch` in the main checkout first, so parallel builds only extract"); x.add_argument("--addendum", metavar="FILE", help="append this file verbatim to the end of every prompt of the batch and record it in the stamp — a --force/--respawn re-applies the recorded one"); x.add_argument("--respawn", action="store_true", help="this dispatch returns with a new strategy after the same failure twice: the stamp counts a respawn, not a plain resume"); x.add_argument("--no-prepare", action="store_true", help="do not run `wave prepare` on an issue whose body has no `## Handoff`"); x.add_argument("--budget", type=int, metavar="TOKENS", help="token ceiling per issue of this batch, stamped and carried by the prompt with the stop-at-80% rule (default: `budget` in .wave.json; `wave stats` shows spend vs ceiling)")
    x = s.add_parser("prepare", help="write the facts of a handoff (branch, worktree, base, gate, skills, non-negotiables, Closes #N) into the issue's `## Handoff` — appended, or an existing one replaced in place — and print the judgement it cannot write, one question per gap, for the orchestrator to ask"); x.add_argument("issues", nargs="+"); x.add_argument("--comment-gaps", action="store_true", help="also post the gap-trail comment, once — " + PREPARE_COMMENT_RULE)
    x = s.add_parser("amend", help="write the owner's answered criteria into the issue once: --done-when <file>, one `- [ ] item` per line, written before the Handoff, never over one that exists"); x.add_argument("issue"); x.add_argument("--done-when", metavar="FILE", required=True)
    x = s.add_parser("release", help="prepare a release and stop: bump both manifests on release/<version>, open the `Release <version>` PR with one note per PR since the last tag; --dry-run prints the branch, the diff and the notes. Merge, tag and gh release stay yours"); x.add_argument("version"); x.add_argument("--dry-run", action="store_true")
    x = s.add_parser("why", help="the premises behind READY / NOT READY for an issue, with evidence"); x.add_argument("refs", nargs="+")
    x = s.add_parser("doctor", help="preflight: gh, git, clean checkout, gate, protected paths, dead agents, retry ceiling, leftover worktrees, cargo cache, disk, batch size"); x.add_argument("--batch", type=int, default=4); x.add_argument("--fix-cache", action="store_true", help="move each half-extracted crate to ~/.config/setwave/quarantine/ (never deletes)"); x.add_argument("--epic", help="also run the state sweep of this epic as a soft check")
    x = s.add_parser("agents", help="every issue worktree: age since dispatch, minutes since the newest change, PR, verdict (working | stalled | likely dead | done); --check exits 1 naming the recovery; --watch reports each new stall and keeps polling (--once: exit 1 at the first)")
    x.add_argument("--line", action="store_true", help="one statusline line instead of the table: `setwave: N working · N stalled · N done(#PR) · N dead` — local stamps/state only, never gh, empty line and exit 0 outside a wave repo (< 120 chars, no color); wins over --check/--watch")
    x.add_argument("--bars", action="store_true", help="a second statusline line, the wave bar (#148): `wave ▓▓▓▓░░░░ 2/4 (merged)` — the roster `dispatch` records in waves.json counted against the local PR cache, never gh, empty line and exit 0 outside a wave repo, with no roster or on a broken one; combinable with --line in one process")
    x.add_argument("--check", action="store_true", help="exit 1 when an agent is stalled or likely dead, printing SendMessage (gate in foreground) or dispatch --force --respawn")
    x.add_argument("--watch", action="store_true", help="keep watching, printing each new stall or death once and never ending — one false hit consumes nothing; GitHub is re-asked every cycle")
    x.add_argument("--once", action="store_true", help="with --watch: exit 1 with the first hit's line instead of keeping watch — the ending is the notification, re-arm after handling")
    x.add_argument("--transcripts", metavar="DIR", action="append", help="a Claude Code projects dir (e.g. ~/.claude/projects), repeatable or comma-separated: a seat's newest session transcript in any of them counts as activity, so a thinking agent with a still worktree is working, never stalled")
    x.add_argument("--every", default="5m", metavar="N", help="watch poll interval: 45s | 5m | 1h | bare seconds (default 5m)")
    x = s.add_parser("prompt", help="print the agent prompt for one issue"); x.add_argument("issue"); x.add_argument("--parallel", type=int, default=4); x.add_argument("--budget", type=int, metavar="TOKENS", help="token ceiling the prompt carries (default: `budget` in .wave.json)")
    x = s.add_parser("verify", help="check PRs: attribution, protected paths, CI, mergeability, worktree"); x.add_argument("prs", nargs="*"); x.add_argument("--epic"); x.add_argument("--json", action="store_true")
    x = s.add_parser("judge", help="write a PR's scoped patch for the judge agent, validate the verdict it writes (merge refuses without a pass at the head)"); x.add_argument("prs", nargs="+"); x.add_argument("--since", action="store_true", help="a round: read the previous judge-<PR>.json, write judge-<PR>.delta.patch (<previous head>..<head>) and print the round prompt with the previous findings in it"); x.add_argument("--max-rounds", type=int, default=MAX_JUDGE_ROUNDS, metavar="N", help=f"autonomous judge/fix round cap (default {MAX_JUDGE_ROUNDS}; refuses with JUDGE-ROUND-CAP past it)")
    x = s.add_parser("order", help="pairwise merge-tree -> merge order, per repo"); x.add_argument("prs", nargs="*"); x.add_argument("--epic"); x.add_argument("--json", action="store_true"); x.add_argument("--plan", help="write the approved delta (base sha + PR heads + order) to this file"); x.add_argument("--run-gate", action="store_true", help="run the repo's gate on the tree after each step of the chain, in a throwaway worktree: names the PR that turns it red")
    x = s.add_parser("merge", help="merge PRs in order, one at a time, CI green before each"); x.add_argument("prs", nargs="*"); x.add_argument("--yes", action="store_true"); x.add_argument("--plan", help="plan file from `order --plan`: refuses if the base or any PR head moved since"); x.add_argument("--force", action="store_true"); x.add_argument("--squash", action="store_true"); x.add_argument("--ci-timeout", type=int, default=1200); x.add_argument("--wait-base-ci", action="store_true"); x.add_argument("--no-ci", action="store_true", help="merge a PR with no CI at all — " + no_ci_reason())
    x = s.add_parser("resolve", help="merge the base into a conflicting PR's branch in its worktree, gate, push (never --force), comment; a conflict is left for you, then --continue"); x.add_argument("pr"); x.add_argument("--continue", dest="cont", action="store_true")
    x = s.add_parser("close-parents", help="close parents whose sub-issues are all closed"); x.add_argument("epic"); x.add_argument("--include-epic", action="store_true"); x.add_argument("--dry-run", action="store_true")
    x = s.add_parser("cleanup", help="remove worktrees whose work lives elsewhere (a merged PR, an empty seat), printing the disk each removal reclaims; branches stay"); x.add_argument("slugs", nargs="*"); x.add_argument("--dry-run", action="store_true"); x.add_argument("--include-closed", action="store_true", help="also remove worktrees whose PR closed without merging"); x.add_argument("--stale-days", type=int, metavar="N", help="also list kept worktrees with no open PR and nothing newer than N days, with their size; with --yes, remove those too"); x.add_argument("--yes", action="store_true", help="with --stale-days: remove the stale worktrees as well")
    x = s.add_parser("status", help="tree with states; --post comments it on the epic"); x.add_argument("epic"); x.add_argument("--post", action="store_true")
    x = s.add_parser("sweep", help="re-verify claimed done and closed leaves against merged PRs, and the retry ceiling; read-only unless --fix"); x.add_argument("epic"); x.add_argument("--fix", action="store_true", help="apply the state fixes (untick, reopen, apply the ledger) and comment the escalations")
    x = s.add_parser("lint", help="check issues carry what /wave needs"); x.add_argument("issues", nargs="+")
    x = s.add_parser("tick", help="tick (--done) or strike (--strike + --why) items of an issue's `## Done when`, by index or text; what merge does with a PR's ledger"); x.add_argument("issue"); x.add_argument("--done", action="append", metavar="ITEM"); x.add_argument("--strike", action="append", metavar="ITEM"); x.add_argument("--why", action="append", metavar="REASON", help="one per --strike, in the same order"); x.add_argument("--dry-run", action="store_true", help="print the lines that would change, write nothing")
    x = s.add_parser("plan", help="create an epic's issues from <dir>/index.tsv + deps.tsv + <key>.md, wiring sub-issues and blocked_by"); x.add_argument("dir"); x.add_argument("--slug"); x.add_argument("--milestone"); x.add_argument("--dry-run", action="store_true"); x.add_argument("--force", action="store_true")
    x = s.add_parser("adopt", help="turn an existing milestone or label (or explicit refs) into an epic: attaches sub-issues, wires textual dependencies as blocked_by, comments what is missing"); x.add_argument("issues", nargs="*"); x.add_argument("--milestone"); x.add_argument("--label"); x.add_argument("--epic", help="an existing issue to designate as the epic; without it one is created titled after the milestone/label, with the `epic` label"); x.add_argument("--slug"); x.add_argument("--dry-run", action="store_true", help="print what would be wired and what could not be read; write nothing")

    x = s.add_parser("hooks", help="guard hooks: install [--dry-run] writes them into the project's .claude/settings.local.json by default — per-user, outside git, no tracked file touched (#114); --shared writes .claude/settings.json instead; status: active | missing | missing target | untrusted | broken, and the file each guard runs from (settings.json, settings.local.json, ~/.claude/settings.json); install --check: each guard's target and whether it exists")
    x.add_argument("action", choices=["install", "status"]); x.add_argument("--dry-run", action="store_true")
    x.add_argument("--shared", action="store_true", help="install into .claude/settings.json (the tracked, shared file) instead of the default .claude/settings.local.json")
    x.add_argument("--check", action="store_true", help="with install: list each guard's target and whether it exists, write nothing; exit 1 when one is missing")
    x = s.add_parser("providers", help="every agent CLI preset and custom provider: installed, version, the roles it resolves to and from where (config/auto)"); x.add_argument("--json", action="store_true")
    x = s.add_parser("spawn", help="run the implementer CLI headless in an issue's worktree on its dispatch prompt (exit code propagated); --judge <PR> runs the judge CLI and validates its verdict")
    x.add_argument("target", help="the issue (or with --judge, the PR)"); x.add_argument("--judge", action="store_true", help="target is a PR: render templates/judge.md (judge-round.md with --since), run the judge provider, exit 0 only on a valid non-blocking verdict")
    x.add_argument("--since", action="store_true", help="with --judge: a round over the delta since the previous verdict"); x.add_argument("--max-rounds", type=int, default=MAX_JUDGE_ROUNDS, metavar="N", help=f"with --judge: autonomous judge/fix round cap (default {MAX_JUDGE_ROUNDS}; refuses with JUDGE-ROUND-CAP past it)"); x.add_argument("--provider", help="override the configured provider for this run"); x.add_argument("--model", help="override the model for this run")
    x.add_argument("--unsafe-implementer", action="store_true", help="accept an implementer CLI with no OS sandbox (claude, opencode, cursor-agent, custom): shell and edits pre-approved, the prompt is its only fence"); x.add_argument("--unsafe-judge", action="store_true", help="with --judge: accept a judge CLI with no read-only switch (opencode, cursor-agent, custom) — the prompt is its only barrier"); x.add_argument("--dry-run", action="store_true", help="print the argv and cwd, run nothing"); x.add_argument("--json", action="store_true", help="print the manifest {provider, model, argv, cwd, prompt}, run nothing"); x.add_argument("--timeout", type=int, metavar="SECONDS", help="stop the CLI after this long (exit 124); default none")
    x = s.add_parser("stats", help="what the log says: runs, durations, failures per command")
    x = s.add_parser("guarantees", help="every promise the plugin makes, where it is enforced, whether a test pins it"); x.add_argument("--json", action="store_true")

    a = p.parse_args(argv)
    if a.cmd == "stats":
        return cmd_stats()
    if a.cmd == "agents" and (getattr(a, "line", False) or getattr(a, "bars", False)):
        if getattr(a, "line", False):
            print(seat_line(Path.cwd()))  # before Repo.from_cwd: a statusline render never gh's for the base, never registers the repo, never logs a run — exit 0 always
        if getattr(a, "bars", False):
            print(bars_line(Path.cwd()))  # the wave bar (#148): the same contract, the roster `dispatch` wrote against the PR cache
        return
    default: Repo | None
    try:
        default = Repo.from_cwd(a.repo)
    except SystemExit:
        default = None
    t0 = time.time(); exit_code = 0
    try:
        {"repos": cmd_repos, "facts": cmd_facts, "init": cmd_init, "next": cmd_next, "epics": cmd_epics, "dispatch": cmd_dispatch, "prompt": cmd_prompt,
     "verify": cmd_verify, "judge": cmd_judge, "order": cmd_order, "merge": cmd_merge, "resolve": cmd_resolve, "close-parents": cmd_close_parents,
             "cleanup": cmd_cleanup, "status": cmd_status, "lint": cmd_lint, "plan": cmd_plan, "adopt": cmd_adopt, "why": cmd_why, "doctor": cmd_doctor,
             "agents": cmd_agents, "tick": cmd_tick, "prepare": cmd_prepare, "amend": cmd_amend, "sweep": cmd_sweep, "hooks": cmd_hooks,
         "release": cmd_release, "guarantees": cmd_guarantees, "providers": cmd_providers, "spawn": cmd_spawn}[a.cmd](default, a)
    except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else 1
        raise
    finally:
        log_run(a, default, time.time() - t0, exit_code)


def log_run(a, default: Repo | None, seconds: float, exit_code: int) -> None:
    """Append one line per run: the raw material for `stats`. Never fails the command."""
    rec = {"at": now_iso(), "cmd": a.cmd, "args": [x for x in sys.argv[1:] if x != a.cmd], "repo": default.slug if default else None,
           "seconds": round(seconds, 1), "exit": exit_code}
    st = getattr(a, "stamp_totals", None)  # a dispatch records the escalation mix it stamped: plain resumes vs respawns
    if st:
        rec["resumes"], rec["respawns"] = st["resumes"], st["respawns"]
    append_log(rec)


def append_log(rec: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with (CONFIG_DIR / "log.jsonl").open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def tokens_used(wt: Path) -> int | None:
    """The newest cumulative `tokens` total in the worktree's usage file (`TOKENS`), or None when the
    agent has appended nothing yet."""
    try:
        lines = [json.loads(l) for l in (wt / TOKENS).read_text().splitlines() if l.strip()]
    except (OSError, ValueError):
        return None
    totals = [r["tokens"] for r in lines if isinstance(r, dict) and isinstance(r.get("tokens"), int)]
    return totals[-1] if totals else None


def budget_rows() -> list[str]:
    """One row per stamped issue worktree with a ceiling (#119): spend vs ceiling, or the ceiling alone
    while nothing has been recorded. A repo that cannot be opened is skipped, never fatal to `stats`."""
    rows = []
    for slug, entry in sorted(load_registry()["repos"].items()):
        if "path" not in entry or not Path(entry["path"]).exists():
            continue
        try:
            repo = Repo.get(slug, True)
            wts = issue_worktrees(repo)
        except SystemExit:
            continue
        zone = zone_or_none(repo)  # read-only: an invalid `smart_zone` simply carries no zone clause
        for wt, _branch, n in wts:
            b = stamp_of(wt).get("budget")
            if not isinstance(b, int) or isinstance(b, bool) or b <= 0:
                continue
            used = tokens_used(wt)
            # the zone clause carries a state word only when there is spend to state it against: with none,
            # the ceiling clause already said "no usage" — saying it twice was the #127 dedup
            z = (f" — zone {zone}: {zone_state(used, zone)} (crude estimate)" if used is not None and zone
                 else f" — zone {zone} (crude estimate)" if zone else "")
            rows.append(f"  {slug}#{n}: " + (f"{used} / {b} tokens ({round(used * 100 / b)}%)" if used is not None
                                             else f"ceiling {b}, no usage recorded") + z)
    return rows


def cmd_stats() -> None:
    f = CONFIG_DIR / "log.jsonl"
    if not f.exists():
        print("no runs logged yet"); return
    runs = [json.loads(l) for l in f.read_text().splitlines() if l.strip()]
    by: dict[str, list] = {}
    for r in runs:
        by.setdefault(r["cmd"], []).append(r)
    print(f"{len(runs)} runs since {runs[0]['at']} — {f}")
    print(f"{'command':<14}{'runs':>5}{'failed':>8}{'median s':>10}{'max s':>8}")
    for cmd, rs in sorted(by.items()):
        secs = sorted(r["seconds"] for r in rs)
        med = secs[len(secs) // 2]
        print(f"{cmd:<14}{len(rs):>5}{sum(1 for r in rs if r['exit']):>8}{med:>10.1f}{secs[-1]:>8.1f}")
    merges = [r for r in by.get("merge", []) if "--yes" in r["args"]]
    if merges:
        print(f"\nmerge runs with --yes: {len(merges)}, stopped by conflict/CI: {sum(1 for r in merges if r['exit'])}")
    d = by.get("dispatch", [])
    resumes = sum(r.get("resumes", 0) for r in d)
    respawns = sum(r.get("respawns", 0) for r in d)
    if resumes or respawns:
        print(f"\ndispatch escalations: {resumes} plain resumes, {respawns} respawns with a new strategy")
    rows = budget_rows()
    if rows:
        print("\nbudget, spend vs ceiling per issue:")
        print("\n".join(rows))


if __name__ == "__main__":
    main()
