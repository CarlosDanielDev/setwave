"""Shared by every test: a sandbox that makes `wave.py` run offline.

`sandbox()` builds, once per test run, a temporary bare remote `o/r` and a clone of it,
with branches whose merges conflict (t/a x t/b) or not (t/c, feat/4-x), puts the fake `gh`
(tests/bin/gh, answering from tests/fixtures) first on PATH, and points the registry and the
run log at the temporary directory. Nothing outside that directory is read or written:
git runs with a throwaway global config, and the registry never scans ~/projects.
"""
import atexit
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TESTS = Path(__file__).resolve().parent
WAVE = TESTS.parent / "scripts" / "wave.py"

_tmp = tempfile.TemporaryDirectory(prefix="setwave-tests-")
atexit.register(_tmp.cleanup)
TMP = Path(_tmp.name).resolve()
CLONE = TMP / "r"

(TMP / "gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.com\n"
                               "[init]\n\tdefaultBranch = main\n[commit]\n\tgpgsign = false\n"
                               # core.excludesFile: the runner's real global git ignore must not reach the
                               # tests — on a machine that ignores .claude/settings.local.json the #114
                               # porcelain pins would pass without the plugin's own ignore logic running
                               "[core]\n\texcludesFile = " + str(TMP / "gitignore-global") + "\n")
(TMP / "gitignore-global").touch()
os.environ.update({
    "PATH": f"{TESTS / 'bin'}{os.pathsep}{os.environ['PATH']}",
    "SETWAVE_CONFIG": str(TMP / "config"),
    "GIT_CONFIG_GLOBAL": str(TMP / "gitconfig"),
    "GIT_CONFIG_NOSYSTEM": "1",
    "FAKE_GH_LOG": str(TMP / "gh.log"),
    "FAKE_GH_ENV_LOG": str(TMP / "gh-env.log"),
    "FAKE_MAKE_LOG": str(TMP / "make.log"),
})
os.environ.pop("GH_TOKEN", None)
# a fake gh that lost its executable bit would let the real one answer, against real GitHub: refuse to run
if shutil.which("gh") != str(TESTS / "bin" / "gh"):
    raise SystemExit(f"tests/bin/gh is not the gh on PATH ({shutil.which('gh')}): `chmod +x tests/bin/gh`")

_spec = importlib.util.spec_from_file_location("wave", WAVE)
wave = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wave)

_built = False


def git(*args, cwd=CLONE):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def commit_on(branch: str, path: str, text: str, message: str = ""):
    git("checkout", "-q", "-b", branch, "main")
    (CLONE / path).parent.mkdir(parents=True, exist_ok=True)
    (CLONE / path).write_text(text)
    git("add", path)
    git("commit", "-q", "-m", message or f"{branch}: {path}")
    git("push", "-q", "origin", branch)
    git("checkout", "-q", "main")


def sandbox() -> Path:
    """The clone of o/r, built on first use. Branches: t/a and t/b conflict on f.txt; t/c adds a serial file;
    t/locked touches a protected path; t/trailer carries an AI trailer."""
    global _built
    if _built:
        return CLONE
    bare = TMP / "remote" / "o" / "r.git"
    bare.parent.mkdir(parents=True)
    git("init", "-q", "--bare", str(bare), cwd=TMP)
    git("clone", "-q", str(bare), str(CLONE), cwd=TMP)
    (CLONE / "f.txt").write_text("one\ntwo\n")
    (CLONE / ".wave.json").write_text(json.dumps({"base": "main", "serial": ["s/"], "protected": ["locked/"]}))
    (CLONE / ".claude-plugin").mkdir()
    (CLONE / ".claude-plugin" / "plugin.json").write_text('{\n  "name": "o",\n  "version": "0.0.1"\n}\n')
    git("add", ".")
    git("commit", "-q", "-m", "base")
    git("push", "-q", "origin", "main")
    commit_on("t/a", "f.txt", "a\ntwo\n")
    commit_on("t/b", "f.txt", "b\ntwo\n")
    commit_on("t/c", "s/x.txt", "serial\n")
    commit_on("feat/4-x", "g.txt", "g\n")
    commit_on("feat/3-y", "h.txt", "h\n")
    commit_on("t/locked", "locked/k.txt", "k\n")
    # the version line of the manifest: PR 35 (a feature title) must be refused, PR 36 (a Release title) passes
    commit_on("t/version", ".claude-plugin/plugin.json", '{\n  "name": "o",\n  "version": "9.9.9"\n}\n')
    # the global config is a throwaway one, so no commit-msg hook strips this trailer: verify must see it
    commit_on("t/trailer", "t.txt", "t\n", "Add t.txt\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    # closing keywords GitHub reads in commit messages at merge: one quotes a hint that closes another issue,
    # one closes its own issue only there, one says it in both places
    commit_on("feat/50-other", "o.txt", "o\n", "Add o.txt\n\nCloses #50\n\nThe old hint read: `wave resolve o/r#60`.")
    commit_on("feat/51-commit-only", "p.txt", "p\n", "Add p.txt\n\nCloses #51")
    commit_on("feat/52-both", "q.txt", "q\n", "Add q.txt\n\nCloses: #52")
    commit_on("feat/53-partial", "p53.txt", "p53\n", "Add p53.txt\n\nCloses #53")  # a ledger that leaves one item open
    (TMP / "r-5").mkdir()  # the worktree path of #5: its existence is the fact `candidates` reads
    (TMP / "config").mkdir()
    (TMP / "config" / "repos.json").write_text(json.dumps({"search_paths": [str(TMP)], "repos": {"o/r": {"path": str(CLONE)}}}))
    _built = True
    return CLONE


ONE, TWO = TMP / "one", TMP / "two"
PAGES = TMP / "pages"  # not "p": tests/test_progress_bar.py builds its seat fixture there


def pages_repo() -> None:
    """The orphan-base world of issue #143 (maestro#1089): repo o/p whose `gh-pages` branch shares no
    commit with `main`, and PR 40 (pages-index -> gh-pages, one changed file) against it. `main` carries
    no `.claude-plugin/` and no `locked/`; both live only on the orphan base, so a diff cut against the
    default branch invents a protected touch and a version bump the PR never made. Idempotent, like sandbox()."""
    sandbox()
    if (TMP / "remote" / "o" / "p.git").exists():
        return
    bare = TMP / "remote" / "o" / "p.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", str(bare), cwd=TMP)
    git("clone", "-q", str(bare), str(PAGES), cwd=TMP)
    (PAGES / ".wave.json").write_text(json.dumps({"base": "main", "protected": ["locked/"]}))
    git("add", ".", cwd=PAGES)
    git("commit", "-q", "-m", "main: config", cwd=PAGES)
    git("push", "-q", "origin", "main", cwd=PAGES)
    git("checkout", "-q", "--orphan", "gh-pages", cwd=PAGES)  # keeps the index: empty it
    git("rm", "-rqf", ".", cwd=PAGES)
    (PAGES / "site.css").write_text("body { color: black }\n")
    (PAGES / "locked").mkdir()
    (PAGES / "locked" / "k.txt").write_text("k\n")
    (PAGES / ".claude-plugin").mkdir()
    (PAGES / ".claude-plugin" / "plugin.json").write_text('{\n  "name": "p",\n  "version": "0.1.0"\n}\n')
    (PAGES / "index.html").write_text("<h1>one</h1>\n")
    git("add", ".", cwd=PAGES)
    git("commit", "-q", "-m", "pages: base", cwd=PAGES)
    git("push", "-q", "origin", "gh-pages", cwd=PAGES)
    git("checkout", "-q", "-b", "pages-index", "gh-pages", cwd=PAGES)
    (PAGES / "index.html").write_text("<h1>two</h1>\n")
    git("add", ".", cwd=PAGES)
    git("commit", "-q", "-m", "pages: index update", cwd=PAGES)
    git("push", "-q", "origin", "pages-index", cwd=PAGES)
    git("checkout", "-q", "main", cwd=PAGES)
    reg_file = TMP / "config" / "repos.json"
    reg = json.loads(reg_file.read_text())
    reg["repos"]["o/p"] = {"path": str(PAGES)}
    reg_file.write_text(json.dumps(reg))


def cross_repos() -> None:
    """Two more registered repos, a/one and b/two, each with its own gh `account` — the world of the
    cross-repo tests (tests/test_cross_repo.py, tests/test_epics.py). Idempotent, like sandbox()."""
    sandbox()
    if TWO.exists():
        return
    reg_file = TMP / "config" / "repos.json"
    reg = json.loads(reg_file.read_text())
    for slug, clone in (("a/one", ONE), ("b/two", TWO)):
        bare = TMP / "remote" / f"{slug}.git"
        bare.parent.mkdir(parents=True, exist_ok=True)
        git("init", "-q", "--bare", str(bare), cwd=TMP)
        git("clone", "-q", str(bare), str(clone), cwd=TMP)
        (clone / ".wave.json").write_text(json.dumps({"base": "main"}))
        git("add", ".", cwd=clone)
        git("commit", "-q", "-m", "base", cwd=clone)
        git("push", "-q", "origin", "main", cwd=clone)
        reg["repos"][slug] = {"path": str(clone), "account": slug.split("/")[0]}
    reg_file.write_text(json.dumps(reg))
    (TMP / "two-5").mkdir()


def run_wave(*args, cwd=None, home=None) -> subprocess.CompletedProcess:
    """`wave.py <args>` as a user runs it, from inside the clone (or `cwd`), against the fake gh.
    `home` pins HOME for the run (#114): status/doctor/install read `~/.claude/settings.json`, so the
    hook-state tests pin a fixture home instead of whatever the machine running the suite has."""
    env = {**os.environ, "HOME": str(home)} if home is not None else None
    return subprocess.run([sys.executable, str(WAVE), *args], cwd=cwd or sandbox(), capture_output=True, text=True, env=env)


def judge_pass(pr: int, verdict: str = "pass", sha: str | None = None, severity: str = "blocking",
               slug: str = "o/r") -> Path:
    """Seed the judge verdict for `pr` the way the read-only judge agent would write it: at its head (or `sha`)."""
    repo = wave.Repo.get(slug)
    branch = next(x["headRefName"] for x in repo.open_prs() if x["number"] == pr)
    d = repo.handoffs
    d.mkdir(parents=True, exist_ok=True)
    f = d / f"judge-{pr}.json"
    f.write_text(json.dumps({
        "verdict": verdict, "head_sha": sha or repo.git(["rev-parse", f"origin/{branch}"]).strip(),
        "reality": "clean",
        "findings": [] if verdict == "pass"
        else [{"file": "g.txt", "line": 1, "severity": severity, "note": "the seeded fault",
               # #135: the way the judge writes a blocking finding since the evidence gate — a nit needs none
               **({"evidence": "verified", "quote": "g"} if severity == "blocking" else {})}]}))
    return f


def writes_allowed(*args, log: str, comment: bool = False):
    """`wave.py <args>` with the fake gh accepting PR merges and issue edits, logged to their own file so the
    no-writes audit of the rest of the suite never sees them. `comment=True` also accepts issue comments
    (the ledger application comments its issue). Returns (process, gh calls recorded in that log)."""
    env = {**os.environ, "FAKE_GH_EDIT": "1", "FAKE_GH_MERGE": "1",
           **({"FAKE_GH_COMMENT": "1"} if comment else {}), "FAKE_GH_LOG": str(TMP / f"gh-{log}.log")}
    p = subprocess.run([sys.executable, str(WAVE), *args], cwd=sandbox(), capture_output=True, text=True, env=env)
    calls = [json.loads(l) for l in (TMP / f"gh-{log}.log").read_text().splitlines()] \
        if (TMP / f"gh-{log}.log").exists() else []
    return p, calls


def gh_calls() -> list[list[str]]:
    log = TMP / "gh.log"
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []


def gh_env_calls() -> list[dict]:
    """Every gh call with the GH_TOKEN it ran with (None when unset): {"args": [...], "GH_TOKEN": ...}."""
    log = TMP / "gh-env.log"
    return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
