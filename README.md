<div align="center">

# setwave

**Drive a GitHub epic to merged pull requests, wave by wave, with Claude Code.**

One git worktree per issue · one agent per worktree · verification before anything is relayed · a merge only when you say so.

[![CI](https://github.com/CarlosDanielDev/setwave/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/CarlosDanielDev/setwave/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/CarlosDanielDev/setwave?sort=semver&label=release&color=blue)](https://github.com/CarlosDanielDev/setwave/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3-3776AB?logo=python&logoColor=white)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Ubuntu-lightgrey)](.github/workflows/ci.yml)
[![Claude Code plugin](https://img.shields.io/badge/Claude%20Code-plugin-8A2BE2)](.claude-plugin/plugin.json)
[![Showcase](https://img.shields.io/badge/showcase-carlosdanieldev.github.io%2Fsetwave-45d6b8)](https://carlosdanieldev.github.io/setwave/)

In surfing, a *set* is the group of waves that arrives together. That is what this does with issues.

</div>

---

The state lives in **GitHub** (sub-issues, `blocked_by`, PRs) and in **git** (worktrees, branches). Never in a chat. So the prompt is one line, and it is the same line tomorrow, in the next repo, under another account:

```
/setwave:wave 77
```

**Status:** v0.12.2. Built on and proven against one epic (30 issues, 11 PRs merged in one wave, [numbers below](#what-has-been-measured)). Cross-repo and multi-account are pinned by tests against a fake `gh` (two repos, two accounts); no real epic has spanned two repos yet. What is planned lives in [epic #1](https://github.com/CarlosDanielDev/setwave/issues/1); nowhere in this file is a planned feature described as existing.

## Install

```
/plugin marketplace add CarlosDanielDev/setwave
/plugin install setwave@setwave
```

Then **restart Claude Code** so the skill loads. Needs `gh` (logged in), `git` ≥ 2.38, Python 3. `codegraph` is used when present.

## Quick start

From inside a checkout of the repo you want to work on. `wave` below means `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/wave.py"`.

**1. Preflight.**

```bash
wave doctor
```

Every ✗ is something a wave would trip on: `gh` not logged in, tracked changes in your main checkout (the plugin never works there), no real gate. On a repo seen for the first time (no `.wave.json`, nothing in the registry), `doctor` — and `dispatch` through it — prints **one proposal**: the `.wave.json`/registry entry it would write, every line marked `detected` (read from your CI workflow, `Makefile` targets, manifest scripts, or the command blocks in `CLAUDE.md`/`AGENTS.md`) or `guessed` (the ecosystem's convention — the only lines it will ask about). Answer the one question the first time and it is never asked again:

```bash
wave init --yes     # accept the whole proposal (in Claude Code, the skill asks it as one question)
```

That writes the registry entry (marked `confirmed_at`) and a `.wave.json` at the repo root; open a small PR committing that file so everyone who clones gets the same answer for free (see [Any repo](#any-repo-any-account-any-stack)). `wave init --again` reopens a repo that was already answered; a repo that carries a `.wave.json` is never asked anything. If a CI step is an action the plugin does not know, it is still a `!` in `doctor` until you list it under `ignore_actions` in `.wave.json`; the manual way (`wave repos add . --gate ... --protected ...`) keeps working.

**2. Have an epic the plugin can run.** Two cases.

*New work:* write one body per issue to a directory, following [`templates/issue-contract.md`](templates/issue-contract.md), plus `index.tsv` (`key<TAB>title<TAB>labels<TAB>parent`) and `deps.tsv` (`blocked<TAB>blocker`). Then:

```bash
wave plan ./my-epic --milestone "v2" --dry-run   # look
wave plan ./my-epic --milestone "v2"             # create, link, wire
```

It creates the issues in order, links sub-issues, wires `blocked_by`, fills cross-references, and refuses to run twice. `/setwave:define` is the session that authors those bodies ([Planning an epic](#planning-an-epic)); `wave lint` checks them.

*An existing project* (a milestone or label full of flat issues, "depends on #14" written in the text): `wave adopt` turns it into an epic the plugin can run — see [Adopting an existing project](#adopting-an-existing-project).

**3. Run the wave.** In Claude Code:

```
/setwave:wave 77
```

Claude runs `doctor`, `next` (the leaves that are open, unblocked, without a PR, without a worktree), `dispatch` (a worktree and a prompt per issue), spawns one agent per prompt, `verify` on each PR as it lands, `wave judge` so a read-only agent — never the producer — looks for faults in each diff, `order --plan` (conflicts predicted, the delta pinned, the verdicts recorded), then **asks you for an OK** and only then `merge --plan --yes`, one PR at a time with CI green before each. It closes parents whose leaves closed, removes worktrees that are clean, pushed and merged, and posts the tree on the epic.

**4. The next day.** Nothing to remember:

```bash
wave next 77      # what is ready now, and why the rest is not
wave why 82       # the premises behind one answer
wave status 77    # the whole tree; --post leaves it on the epic
```

The last status comment on the epic is the paper trail. `wave epics` is the single view across all your epics and repos, readiest first.

## What it does

| Step | Command (Claude runs these from inside the repo) | Who decides |
| --- | --- | --- |
| preflight | `wave doctor` — gh, git ≥ 2.38, clean checkout, real gate, protected paths, dead-agent and leftover worktrees, half-extracted crates in the cargo cache (`--fix-cache` moves them aside), disk and size of the batch; `dispatch` refuses on ✗, `dispatch --warm` runs `cargo fetch` once first | the script |
| watch agents | `wave agents` — every issue worktree: minutes since dispatch, minutes since the newest change, open PR, and a verdict (`working`, `quiet`, `likely dead`, `done`); `doctor` names the likely dead with their recovery | files and git, never processes |
| discover | `wave facts` — remote, base branch, gate from CI or manifest, protected paths, and the repo's profile: its own orchestration, one provider per phase of the loop | the repo |
| find the wave | `wave next <epic> --batch 4` — every open leaf in exactly one state: blocked, in progress, done-unclosed, worktree, ready | GitHub |
| find the epic | `wave epics` — every open epic across the registry's repos (`--slug` / `--repo` for one), readiest first, one line each ending in the exact command to continue; `--json` is what `/setwave:wave` reads when invoked with no epic | GitHub |
| explain | `wave why <issue>` — the premises behind READY / NOT READY, with evidence | the script |
| prepare | `wave prepare <issues>` — the facts of a handoff (branch, worktree, base and sha, gate, skills, non-negotiables, `Closes #N`) written into the issue's `## Handoff`: appended, or an existing one replaced in place, everything else byte-identical, idempotent. What it cannot write — the `## Done when`, the `file:line` evidence, the `## ADR stub` — comes back as one question per gap, for the orchestrator to ask; nothing is commented or posted to GitHub without opt-in (`--comment-gaps`, or `.wave.json` `"prepare_comments": true`), and the gap trail is commented once when opted in. `dispatch` runs it itself on an issue whose body has none (`--no-prepare` opts out) | the script writes facts; **you** answer the judgement |
| dispatch | `wave dispatch <issues>` — worktrees from `origin/<base>`, CodeGraph index, one prompt file per issue | Claude spawns one agent per file |
| verify | `wave verify <PR> --epic <epic>` — no AI attribution, protected paths untouched, CI green, worktree clean and pushed, no contradictions (branch number ≠ closed issue, PR closing a parent or a still-blocked issue), a `## Done when` ledger that matches the issue; names sibling issues that cite files the PR touched | the script |
| judge | `wave judge <PR>` — writes the PR's scoped diff into the handoffs dir; a read-only agent (`templates/judge.md`, Read/Grep/Glob only, writes only the verdict) looks for faults and writes `judge-<PR>.json` (`pass`/`fail`/`concerns`, findings citing `file:line`, the head sha it judged); re-run to validate. `order --plan` records the verdicts; `merge` refuses a PR without a pass at the head it merges: `JUDGE-MISSING` / `JUDGE-FAIL` / `JUDGE-STALE` (a push after the verdict) / `JUDGE-PATCH-STALE` (the patch on disk is not the diff the verdict certified) / `JUDGE-REALITY-BLOCKER` (the diff itself carries a fake-done marker) / `JUDGE-EVIDENCE` (a blocking finding without cited evidence) | the script + a read-only agent |
| order | `wave order --epic <epic> --plan p.json` — pairwise `git merge-tree`, a chain simulation naming the step that will conflict, `serial` paths flagged, the delta pinned to a file; `--run-gate` runs the gate on the tree after each step, in a throwaway worktree, and names the first PR that turns it red (`merge --plan` then refuses without `--force`) | the script |
| merge | `wave merge --plan p.json --yes --wait-base-ci` — refuses if the base or a PR head moved since the OK, refuses a still-blocked issue, one at a time, CI green before each, stops at the first conflict, applies each PR's ledger to its issue (`wave tick` by hand otherwise) | **you**, with an explicit OK on that exact plan |
| resolve | `wave resolve <PR>` — merges the base into the PR's branch in its worktree, gates the commit, plain push, PR comment; a conflict stops with files and line ranges, `--continue` after you fix it | the script; **you** resolve the conflict |
| close out | `wave close-parents`, `wave cleanup`, `wave status --post` | the script |
| plan an epic | `wave plan <dir>` — issues from bodies + `index.tsv` + `deps.tsv`; links, wires, fills references; refuses to run twice | the `/setwave:define` session writes the bodies |
| adopt an epic | `wave adopt --milestone "v2" --dry-run` / `--label backend` / explicit refs — attaches the open issues as sub-issues, wires the dependencies written in the text as `blocked_by`, comments what is missing; an issue that already has a parent is reported, not moved | the script (the epic is the only issue it creates) |
| measure | `wave stats` — every run logged to `~/.config/setwave/log.jsonl` | the log |

Conflicts are resolved by merging the base branch *into* the PR's branch and pushing normally. Never a force push. Never `--auto`. `wave resolve <PR>` does that in the PR's worktree: a clean merge is gated and pushed, and the PR gets a comment naming the base SHA; a conflicting one is left in place with each file's line ranges, for you to resolve and hand back with `wave resolve <PR> --continue`, which refuses leftover conflict markers. A dirty worktree is refused, never stashed.

## Any provider

The Claude Code plugin stays the native install: there `/setwave:wave` spawns its own agents and the plugin's read-only `judge` agent, and nothing in this section is needed. Everywhere else — Codex, OpenCode, Cursor, a plain shell — the same loop runs through two commands: `wave spawn <issue>` runs the implementer CLI headless in the issue's worktree on its dispatch prompt (output streamed, exit code propagated, `--dry-run` / `--json` print the argv and run nothing, `--provider` / `--model` override), and `wave spawn --judge <PR> [--since]` renders the judge prompt, runs the judge CLI and validates its verdict with the same kernel check `merge` uses — exit 0 only on a valid, non-blocking verdict. `wave providers [--json]` shows what is installed and what each role resolves to.

| Provider | Status | Implementer (headless) | Judge read-only barrier |
|---|---|---|---|
| `claude` | verified locally: flags read off `--help` of 2.1.347 | `claude -p <prompt> --permission-mode acceptEdits --allowedTools Bash,Edit,Write,Read,Grep,Glob` | tool allow-list: `--tools Read,Grep,Glob` — no write tool; setwave writes its stdout to the verdict file |
| `codex` | verified locally: codex-cli 0.128.0 | `codex exec -C <worktree> -s workspace-write --add-dir <git dir> --add-dir <handoffs> -c sandbox_workspace_write.network_access=true -` (prompt on stdin) | OS sandbox: `-s read-only`; the verdict comes back as the last message (`-o <verdict file>`) |
| `opencode` | verified locally: v2.5.1 | `opencode run --auto <prompt>` | **none — the prompt is the only barrier**; runs only with `--unsafe-judge` |
| `cursor-agent` | verified locally: 2025.09.12 | `cursor-agent -p --output-format text --force <prompt>` | **none — the prompt is the only barrier**; runs only with `--unsafe-judge` |
| anything else (Gemini CLI, Copilot CLI, aider, amp, crush, goose, …) | **custom** — no preset ships, since none of them could be checked here | `"providers": {"mine": {"command": ["mine", "run", "{prompt}"]}}` | **none — the prompt is the only barrier**; runs only with `--unsafe-judge` |

"Verified locally" means each flag was read off the installed CLI's own `--help`; no row was run end-to-end with a real prompt by the test suite (it runs fake CLIs). No preset passes a `--dangerously-*` flag; `opencode --auto` and `cursor-agent --force` are those CLIs' least permissive headless modes that still let the agent run the gate, and the judge never gets them. The implementer reads the issue text with shell and edits pre-approved, so `wave spawn <issue>` runs it unattended only on codex, whose `workspace-write` sandbox confines its writes; claude, opencode, cursor-agent and custom implementers refuse (`PROVIDER-IMPLEMENTER-UNSAFE`) unless you pass `--unsafe-implementer`. A judge reads an untrusted diff: on a CLI with no read-only switch it would read it with write and shell tools held back by its prompt alone, so `wave spawn --judge` refuses one (`PROVIDER-JUDGE-UNSAFE`) unless you pass `--unsafe-judge`, and `auto` never picks one for the judge.

Configure per role in `.wave.json` or the registry entry:

```json
{"providers": {"implementer": "codex", "judge": "claude:sonnet",
               "mine": {"command": ["mine", "exec", "--model", "{model}", "{prompt}"]}}}
```

A role is `"name"`, `"name:model"` (`"opencode:anthropic/claude-sonnet-4"`) or `{"name": ..., "model": ...}`; without one it is `auto` — the host the command runs inside (by its env: `CLAUDECODE`, `CODEX_THREAD_ID`, `OPENCODE`, `CURSOR_AGENT`; only the first was seen live, the others were read off the installed binaries), else the first installed of claude, codex, opencode, cursor-agent. A custom command is an argv list (never a shell string) with only `{prompt}`, `{model}`, `{worktree}`; without `{prompt}` the prompt goes on stdin. Errors refuse early by name: `PROVIDER-UNKNOWN`, `PROVIDER-NOT-FOUND`, `PROVIDER-NONE`, `PROVIDER-INVALID`, `PROVIDER-PLACEHOLDER`, `PROVIDER-NO-MODEL`, `PROVIDER-JUDGE-UNSAFE`, `PROVIDER-IMPLEMENTER-UNSAFE`; `wave doctor` marks a configured provider that is not installed ✗. `dispatch` stamps the resolved provider and model; `spawn` runs the stamped one.

Known limits outside Claude Code: progress milestones go to `../<repo>-handoffs/<N>.progress.log` (the agent appends; `wave agents` shows the last line), since only Claude Code has `SendMessage`; `wave agents --transcripts` reads only the Claude Code transcript layout (several dirs allowed) — codex sessions are not keyed by worktree and opencode keeps them in sqlite, so a thinking agent on those reads by its files and processes only; a judge on opencode, cursor-agent or a custom CLI is held read-only by its prompt alone (hence `--unsafe-judge`); the claude judge's verdict is its final stdout, so a model that wraps the JSON in prose (beyond a code fence, which is stripped) leaves `JUDGE-MISSING`.

## Any repo, any account, any stack

- Epics can span repositories: sub-issues and blockers are followed by `repository_url`. Refs are `owner/name#N`; a bare `N` means the repo of the current directory.
- `~/.config/setwave/repos.json` maps repositories to local checkouts, `gh` accounts, base branches, gate commands, protected and serial paths. Unknown repos are found by scanning the search paths; a ref to a repo that is nowhere local is cloned into the first of them by the commands that work on it (`next`, `dispatch`, `prepare`, `prompt`) — size-checked first (`clone_ask_over_mb`, default 500 MB, above it the clone command is printed instead), never shallow, and registered; the ones that only read (`epics`, `status`, `why`) say `not cloned` and write nothing. Per-repo calls use that repo's account token (`gh auth token --user`); your global `gh` login is never switched.
- Two accounts, one registry — a personal repo and a work repo, each under its own `gh` login (`gh auth login` once per account; `gh auth status` lists both):

```json
{
  "search_paths": ["~/projects"],
  "repos": {
    "a/one": {"path": "/Users/me/projects/one", "account": "me"},
    "b/two": {"path": "/Users/me/work/two",     "account": "me-at-work"}
  }
}
```

  `wave facts b/two` is the one command that proves the account works: it asks `gh auth token --user me-at-work` and stops naming the account if `gh` has none, prints `"account": "me-at-work"`, and, when no `base` is configured, reads the default branch with that token. An epic in `a/one` may then list `b/two#5` as a sub-issue or a blocker; `next`, `why` and `status` key it `b/two#5`, its worktree goes next to `b/two`'s checkout, and every call for it runs with `GH_TOKEN` of `me-at-work`. `wave plan <dir> --slug b/two` creates in `b/two` from anywhere.
- A `.wave.json` at the repo root carries the shareable part for everyone who clones:

```json
{
  "base": "main",
  "gate": ["cargo fmt --check", "cargo clippy --all-targets -- -D warnings", "cargo test", "cargo deny check"],
  "protected": ["src/safety"],
  "serial": ["src/store/mod.rs"]
}
```

`protected`: paths a PR must not touch (`verify` fails if it does). `serial`: paths where two PRs cannot land in one batch — a migrations list, a generated index, a version file — because a textual merge cannot see an index collision; `order` flags them to land one after the other in `blocked_by` order.

`design_gate` (optional): the directory the [setdesign](https://github.com/CarlosDanielDev/setdesign) plugin is installed in. With it, `verify` (and `merge`, which re-runs it) calls `scripts/design_gate.py` of that plugin for a PR whose issue has the `interface` label, and a gate that fails, is not installed, exits 127/2 or answers no JSON line turns the verdict into NOT OK with `DESIGN-GATE[...]` and the checks' evidence (also in the run log, `cmd: design-gate`). The contract is setdesign's `docs/GATE-CONTRACT.md`; setwave carries the hook and no design logic. Without the field nothing changes, and an issue without the label runs exactly as before; at most the gate's own `DESIGN-WARN[...]` appears (a UI file in the diff, no label) and never blocks. `wave facts` prints `design_gate` with `present: false` and the reason when the plugin is not there.

- The gate is read from the CI workflow (`run:` lines), or from the manifest (`Cargo.toml`, `package.json`, `pyproject.toml`, `go.mod`, `Package.swift`, or a `Makefile` with `test`/`check`/`lint`/`ci` targets). Steps that are GitHub *actions* are not seen yet ([#3](https://github.com/CarlosDanielDev/setwave/issues/3)); declare those.

## Profiles — the repo's own orchestration

A repository often carries its own way of working: skills, commands, agent definitions, hooks, issue templates, a Makefile, rule files. The plugin reads that orchestration the way it reads the gate — by name and location, deterministic — and renders it into every agent prompt as a **profile**: one provider per phase of the loop (define an issue, prepare a handoff, start work, sync before dispatch, agent rules, review, enforcement, gate, worktree location). `wave facts` prints it, each phase with its provider and where it came from — `detected` (a known name on disk), `declared` (a `phases` key in `.wave.json`), or `default` (the plugin's stack, the one proven on the first epic).

Detection is by convention: `.claude/skills/define` is the define phase; `.claude/skills/issue-handoff` the handoff; `.claude/skills/kickoff` or `.claude/commands/start-*` the kickoff; a `Makefile` `sync` target or `.claude/commands/sync-main` the sync; `CLAUDE.md`, `AGENTS.md`, `CONTRIBUTING.md` the rule files; `.claude/agents/*review*` and `*-qa*` the review; `.claude/hooks/*` and `.claude/settings.json` hooks the enforcement. A `CLAUDE.md`-only repo gets its rules named and the default stack for everything else; a hooks-only repo gets its hooks named; a repo with nothing gets the plain default stack, and the prompt says so.

What convention cannot know, `.wave.json` declares — `phases` overrides any phase, and `agent_skills` and `rules` add to what was found:

```json
{"phases": {"define": "define", "handoff": "issue-handoff", "kickoff": "kickoff",
            "sync": "make sync-main", "agent_skills": ["git-workflow", "work-tracking"],
            "rules": ["docs/CONVENTIONS.md"]}}
```

`facts` shows what was detected and what was not, so the line to add is obvious. The agent prompt names the repo's skills in order, in place of the default stack; the hooks it will trip on; and the rule files to read first — never their contents, so the prompt stays the same size in every repo. A repo rule that contradicts a non-negotiable (no AI attribution, no destructive git) loses, and the agent says so in its PR. `dispatch` runs the sync provider before creating any worktree (`make sync`, or the command `phases.sync` declares; a `.claude/commands/*` file is prose for the agent, only named). `doctor` lists the repo's hooks and warns when one cannot run (not executable, or its interpreter missing — the dispatch-contract hook would otherwise fail silently for every agent), and warns when the `Makefile` or a rule file names a command the gate does not contain.

## What an issue needs

See [`templates/issue-contract.md`](templates/issue-contract.md) — the index — and the **template for the issue's type**, read before writing the body, not paraphrased from memory: [`bug`](templates/issue/bug.md) must carry a `## Reprodução` with steps and the observed output; every [`story`](templates/issue/story.md) `## Done when` item is observable (a test that passes, a command that prints X) and names its owner; a [`chore`](templates/issue/chore.md) says why it is not a story; a [`feature`](templates/issue/feature.md) names the stories that slice it in `## Fatia`. Short version: an epic with **sub-issues** (not just mentions), dependencies as **`blocked_by`** (not just words), and a body with `file:line` evidence, a `## Done when` with owners, an `## ADR stub`, an `## Out of scope`, and a `## Handoff` block carrying the branch name and a CodeGraph query. `wave lint <issues>` resolves the type from the label, prints which template it is charging and each missing section by name; with no type label it charges the common contract and warns. A body without a handoff still runs (branch and query are derived from the title).

Agents read the issue **and its comments**: when a PR changes a symbol another open issue cites, the agent leaves a one-line comment there, and `verify` names the issues it should have told. That is how "what the next wave inherits" becomes data instead of someone's memory.

## Planning an epic

The bodies `/setwave:wave` executes are authored by **`/setwave:define`** — [`skills/define/SKILL.md`](skills/define/SKILL.md), the refinement session that only leaves an issue when an implementer would start it without asking a single question. It loads the issue, its parent and its comments, and never re-asks what the parent decided; it interviews the owner in rounds, every question numbered and each carrying a recommended answer; environment facts go to a read-only subagent, not to the owner; and five escalation sensors watch for uncertainty the session cannot resolve — any one firing, it suggests promoting the work to an epic instead of forcing it into one issue. The output is a plan directory (`index.tsv` + one body per issue, the input `wave plan` takes), linted with the same rules `wave lint` runs on GitHub before anything exists — and the only door to GitHub is `wave plan`, behind `--dry-run` and an explicit OK. What the session cannot close becomes a `## Pendências (bloqueiam o Ready)` list in the drafted body, each line with an owner.

Every PR body carries a **Done-when ledger**: a `## Done when` section (that exact heading) with the issue's list copied in order, each item `- [x]` done, `- [ ] item — not done: why`, or `- [ ] ~~item~~ — dropped: reason`. `verify` refuses a PR without one (`LEDGER-MISSING`), with items that differ from the issue's after whitespace normalisation (`LEDGER-MISMATCH`), or for an issue with no `## Done when` to compare with (`ISSUE-NO-DONE-WHEN`). After the merge, `merge` applies it to the issue with `wave tick` — only the open lines it names change — and leaves one comment, "ledger applied from PR #N: 5 done, 1 dropped"; while an item is still open the issue is reopened, so the next prompt's **Remaining** section lists only that item. An open issue whose every item is ticked or struck is `done-unclosed` in `next`: never dispatched. `status` counts the boxes per leaf and sums them on the epic line. When an issue was dispatched without a `## Done when`, the owner's answer to `prepare`'s question is written back with `wave amend <issue> --done-when <file>` — one `- [ ] item` per line, written once before the Handoff, never over one that exists. The agent prompt always says which sections the tool supplied and which the issue still lacks, so the agent verifies its premises harder where the issue is thin.

Every PR body also carries a `## Simplify` section: the agent runs `/simplify` on the branch diff before `gh pr create`, applies the fixes, re-runs the gate, and records what changed, `no findings`, or an explicit `skipped: /simplify unavailable`. `verify` refuses a PR without it (`SIMPLIFY-MISSING`, `SIMPLIFY-EMPTY`).

## Adopting an existing project

A milestone or a label full of flat issues becomes an epic the plugin can run, without rewriting anything:

```bash
wave adopt --milestone "v2" --dry-run   # look: what would be attached, wired, commented, unread
wave adopt --milestone "v2"             # the epic is created for it, with the `epic` label
wave adopt --label backend --epic 30    # or the issues join an epic that already exists
```

Every open issue carrying the milestone — or the label, or the refs named explicitly — is attached as a sub-issue, and the dependencies written in the text become real `blocked_by`: `depends on #14`, `blocked by #9`, `after #3`, `needs #21`, cross-repo `owner/name#7`, in bodies and in comments. A ref with no verb in front of it stays a mention. An issue that already has a parent is reported, not moved. A body without a `## Done when` list gets a comment asking for observable criteria — the body is never edited — and the `wave lint` output rides the adopt report. Everything is read before it is written, so running adopt twice adds nothing twice, and `--dry-run` names the refs it could not read.

## Mistake-proofing

The tool prefers making a wrong action impossible over warning about it: no `--yes`, no merge; plan SHAs moved, no merge; issue still blocked, no merge; `doctor` ✗, no dispatch; issue not READY, no dispatch; a directory already applied, no second `plan`. What cannot be made impossible is made loud: `verify` names AI attribution, protected paths touched, red CI, unclean worktrees, and contradictions. `why` prints the premises behind every READY so a "why not?" is answered with evidence, not memory. Every state is one of a fixed, exclusive set, and the code asserts it.

## Guard hooks

The prompt tells an agent what never to do; a hook is what still holds when the prompt is ignored. `hooks/guards.py` carries four `PreToolUse` guards that refuse the tool call with a message naming the safe alternative — and every one of them fails open: a guard that crashes, or cannot read its event, exits 0, because a broken guard must never wedge the loop it guards. `wave verify` stays the deep check on the finished PR; the guards stand between the command and the tool.

```bash
wave hooks install            # write the guards into <repo>/.claude/settings.local.json — per-user, outside git (#114); --shared writes .claude/settings.json instead (that one is backed up)
wave hooks install --dry-run  # print the diff, write nothing
wave hooks status             # active | missing | missing target | broken, per guard, and the file it runs from — settings.json, settings.local.json or ~/.claude/settings.json; also one line in `wave doctor`
wave hooks install --check    # each guard's target path and whether the file exists; exit 1 when one is gone
```

**Where the hook points.** `hooks install` writes the path of the `guards.py` that the running `wave.py` sits next to — for a marketplace install that is the versioned plugin cache (`~/.claude/plugins/cache/setwave/setwave/<version>/hooks/guards.py`). That is why the default target is `.claude/settings.local.json`: an absolute, per-machine path must never land in a versioned file (#114). `install` keeps the checkout clean — the local file is git-ignored via `.gitignore` when that cannot dirty the checkout, via `.git/info/exclude` otherwise, and the output says plainly which happened. A plugin update replaces the cache directory, and the entry in your settings then points at a file that no longer exists. The guard does not run, and nothing else says so; `hooks status` and `doctor` now do (`missing target`, with the recorded path). **After updating the plugin, run `wave hooks install` again**: it replaces the dead entries with the current path and leaves everything else in the file alone. The plugin does not copy `guards.py` anywhere stable: a copy would be a second guard that drifts from the plugin's.

A settings file that is committed cannot carry your absolute cache path — in another clone the script is not there. In a repo that vendors `hooks/guards.py` (this one does), commit the project-relative form instead, `python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py" <guard>`: `status` and `doctor` read it as active only when it resolves, against the project root, to the project's own `hooks/guards.py` **and** that file is byte-identical (sha256) to the plugin's; `hooks install` then leaves it alone instead of adding the absolute entry beside it. Anything else that exists is `untrusted` (a lookalike, or the plugin's guard under another path), and a missing file is `missing target`.

The settings file belongs to the repo, and `status`/`doctor` run outside Claude Code, so they never execute a path read from it: only the plugin's own `guards.py` is pinged; every other target gets a file check and a verdict. `$CLAUDE_PROJECT_DIR` is read as the project root, never from the environment.

| guard | denies |
| --- | --- |
| `attribution` (Bash) | a commit or PR-body command carrying `Co-Authored-By: Claude`, "Generated with Claude Code" or `noreply@anthropic.com` — including inside a `--body-file`/`-F` file |
| `forbidden-git` (Bash) | `git gc --prune`, `git reflog expire`, `git stash`, `git reset --hard`, `git clean -f`, `git push --force`, `git branch -D`, `rm -rf`; each refusal names the way back |
| `secret-read` (Bash) | printing the contents of a secret: the registry's `repos.json` (it carries account tokens), `.env`, `credentials`, `auth.json`; `ls -la`, `stat` and `grep -c` stay open |
| `dispatch-contract` (Task) | an agent dispatch whose prompt lacks the contract sections (where, task, gate, delivery, `Done when`); a `fork` is exempt — it inherits the conversation |

The guards are only as good as the tests that fail without them: `tests/test_hooks.py` feeds each one the stdin JSON Claude Code pipes to a hook and pins the exit codes, crash included. A denylist, not a sandbox: a guard reads the command text, so an interpreter (`python3 -c`, `node -e`) or a recursive grep already inside a secret directory is not seen — secrets stay out of the project; the guard is the backstop, not the fix.

## What has been measured

From the epic this was built on ([CarlosDanielDev/dev-cleaner#77](https://github.com/CarlosDanielDev/dev-cleaner/issues/77), 2026-09-29/30), one wave:

| | |
| --- | --- |
| issues planned / leaves in the wave | 30 / 11 |
| PRs merged, lines | 11, +2,923 / −162 |
| test suite on the base branch | 249 → 328 |
| agent tokens, total / median per agent | ≈ 2.07 M / ≈ 184 k |
| agents killed by rate limit (batch of 11) | 3 of 11, all resumed, no work lost |
| textual conflicts predicted / hit | 3 / 3 |
| semantic conflicts (not predictable textually) | 1, caught by the base branch's CI |
| `wave next` vs. the hand-picked next wave | 9 / 9 |

What is *not* measured: cross-repo and multi-account on a real epic (tests pin them against a fake `gh`, [#7](https://github.com/CarlosDanielDev/setwave/issues/7)). A merge driven end to end by `merge --plan --yes` has run once, on a sandbox: [Proving it](#proving-it). `wave stats` accumulates yours.

## Roadmap — v0.4.0, [epic #1](https://github.com/CarlosDanielDev/setwave/issues/1)

The plugin runs on itself: the epic was created by `wave plan`, and `/setwave:wave CarlosDanielDev/setwave#1` runs it.

- [#2](https://github.com/CarlosDanielDev/setwave/issues/2) tests and a CI gate for the script itself — blocks everything below
- [#3](https://github.com/CarlosDanielDev/setwave/issues/3) the gate sees CI steps that are actions
- [#4](https://github.com/CarlosDanielDev/setwave/issues/4) doctor tells a running agent from a dead one
- [#5](https://github.com/CarlosDanielDev/setwave/issues/5) doctor catches a half-extracted package cache
- [#6](https://github.com/CarlosDanielDev/setwave/issues/6) `order --run-gate`: semantic conflicts found before the merge
- [#7](https://github.com/CarlosDanielDev/setwave/issues/7) cross-repo and per-account, proven
- [#8](https://github.com/CarlosDanielDev/setwave/issues/8) `wave resolve`
- [#9](https://github.com/CarlosDanielDev/setwave/issues/9) an end-to-end run on a sandbox repository
- [#10](https://github.com/CarlosDanielDev/setwave/issues/10) `wave epics`: every open epic across your repos, and what is ready
- [#11](https://github.com/CarlosDanielDev/setwave/issues/11) `wave adopt`: an existing milestone or label becomes an epic
- [#12](https://github.com/CarlosDanielDev/setwave/issues/12) the Done-when ledger, refused by `verify` when missing and applied by `merge`

## Proving it

`scripts/e2e.py` runs the whole loop against a real repository, every step through `wave` itself: `plan` an epic of four leaves from `tests/e2e-plan/`, `dispatch` three of them, `scripts/fake_agent.py` plays each agent (the change its issue's `fake-agent` block asks for, a commit with `Closes #N`, a push, a PR), `verify --epic`, `order` (two leaves both append to `app.py`, so the chain names the one that will conflict), `order --plan` and `merge --plan --yes --wait-base-ci` for the others, `wave resolve` on the conflicting one (it stops on the conflict, by design), the fake agent keeps both sides, `resolve --continue` gates and pushes, `merge` for it, then the leaves are closed and the fake agent lies about a fourth (its ledger ticked with nothing merged): `wave sweep` finds the lie, `sweep --fix` unticks it with a comment, the sweep runs clean, and the run ends with that leaf open — the epic stays open with it, honestly — then `close-parents --include-epic`, `cleanup` and `status --post`. Each step is timed, and a step that exits other than expected stops the run and names what is left open.

Against your own sandbox, once:

```bash
gh repo create <you>/setwave-sandbox --private --add-readme
gh repo clone <you>/setwave-sandbox ~/projects/setwave-sandbox
cd ~/projects/setwave-sandbox
echo '"""The setwave sandbox."""' > app.py
echo '{"base": "main", "gate": ["python3 -m py_compile app.py"]}' > .wave.json
# plus .github/workflows/ci.yml running `python3 -m py_compile app.py` on pull_request and on push to main:
# `merge` merges only on green checks
git add . && git commit -m "Give the sandbox a gate" && git push
```

Then, each run:

```bash
python3 scripts/e2e.py ~/projects/setwave-sandbox
```

Running it is your OK for the merges it makes, in that repository only: it refuses the plugin's own repository always, and a repository whose name does not end in `-sandbox` unless `--any-repo`. The sandbox is persistent: nothing is ever deleted, each run adds an epic, its PRs and its lines to `wave stats`, and that history is the evidence. CI does not run it: it needs a real account.

## Developing

The gate, declared in this repo's `.wave.json` and run by CI on Ubuntu and macOS (`.github/workflows/ci.yml`):

```bash
python3 -m unittest discover -s tests -v
python3 scripts/wave.py guarantees
```

Setup: none. This repo eats its own dogfood, so the four guards ship in the committed `.claude/settings.json`, and each command is project-relative, `python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py" <guard>`, with no path of any machine in it: it runs from any clone. The trust rule covers what wave itself executes: `wave hooks status`, `doctor` and the ping run only the plugin's own `guards.py`, never a script read from the project's settings. A project-relative entry is reported `active` only when it resolves to this project's `hooks/guards.py` and that file is byte-identical (sha256) to the plugin's, and a path that resolves to the plugin's own script is also trusted; any other `guards.py` is reported `untrusted`. This is a report, not a gate: Claude Code itself runs `python3 "$CLAUDE_PROJECT_DIR/hooks/guards.py"` directly, so a branch that edits `hooks/guards.py` executes the edited file in your session whatever `status` says. Review changes to `hooks/guards.py` as code that runs on your machine. Failure mode: if `hooks/guards.py` is missing, or `CLAUDE_PROJECT_DIR` is unset, `python3` exits 2 and Claude Code reads that as a block, so Bash and Task calls in the repo are refused. Recover by editing or removing the four entries in `.claude/settings.json` by hand (do not commit that edit). Run `python3 scripts/wave.py doctor` to confirm `guard hooks installed: 4/4 active`; `wave hooks install` is idempotent and only adds what is missing. Hook entries from `.claude/settings.local.json` add to the committed ones, so do not count on it to remove them.

Stdlib only, tests included: nothing to install. The suite runs offline. `tests/helpers.py` builds a temporary bare remote `o/r` and a clone with branches that conflict and branches that do not, points the registry and the run log at that directory, and puts `tests/bin/gh` first on `PATH`: a fake `gh` that answers from `tests/fixtures/*.json`, keyed by the request, and refuses anything that would write to GitHub.

| request | fixture |
| --- | --- |
| `gh api repos/o/r/issues/1/sub_issues?per_page=100` | `repos_o_r_issues_1_sub_issues.json` (the path, query dropped, `/` → `_`) |
| `gh pr list --state open …` | `pr_list_open.json` |
| `gh pr checks 20 …` / `gh pr view 20 …` | `pr_checks_20.json` / `pr_view_20.json` |
| `gh issue list …` / `gh repo view …` | `issue_list.json` / `repo_view.json` |

A missing fixture answers like an unknown path on GitHub (exit 1): for `…/dependencies/blocked_by` that means "no blockers". To record a fixture from a real repo, save the same request, then rename `OWNER/REPO` to `o/r` in the file name and in the content (`repository_url`, `html_url`) so it matches the sandbox:

```bash
gh api 'repos/OWNER/REPO/issues/42/sub_issues?per_page=100' > tests/fixtures/repos_o_r_issues_42_sub_issues.json
gh pr list -R OWNER/REPO --state open --json number,title,headRefName,baseRefName,body,mergeable,url > tests/fixtures/pr_list_open.json
```

A guard is only as good as the test that fails without it: when you add one, remove it once, watch a test fail, restore it, and flip its row in `GUARANTEES` to tested. The version lives in both `.claude-plugin/*.json` (they are `serial`: one PR at a time), and it changes only in a Release PR — one titled starting with `Release`; `verify` refuses the bump anywhere else (`VERSION-OUTSIDE-RELEASE`). Releases are tags `vX.Y.Z` on `main` with notes.

`wave release <version>` is the ritual up to the owner's decision. Run it in a clean checkout (`--dry-run` first: it fetches `origin` and its tags, prints the branch, the manifest diff and the notes draft, and changes nothing else). It refuses a dirty tree (`RELEASE-DIRTY-TREE`), a version that is not above the last tag (`RELEASE-VERSION-NOT-NEWER`), a checkout whose `.wave.json` `serial` does not list a `.claude-plugin/*.json` (`RELEASE-WRONG-WORKSPACE`), a malformed version (`RELEASE-BAD-VERSION`) and an existing `release/<version>` (`RELEASE-BRANCH-EXISTS`). Without `--dry-run` it cuts `release/<version>` from `origin/main`, commits the bump of both manifests, pushes, opens the PR `Release <version>: …` whose body has one line per PR merged since the last tag, and stops, with your checkout back on the branch it started on. If the push or the PR fails the bump stays on `release/<version>` (`RELEASE-INCOMPLETE` prints the two commands that finish it). Review the notes, merge, then tag (`git tag v<version> <merge commit> && git push origin v<version>`) and `gh release create`: the tag publishes to every user of the plugin, so it is never taken for you.

## Lessons baked in

- `git merge-tree` predicts textual conflicts, not semantic ones; `order --run-gate` finds a semantic one before the merge, at the cost of one gate run per step, and the base branch's CI after each merge stays the final word.
- A dead agent can leave a package cache half-extracted (`~/.cargo/registry/src`, `node_modules`); every fresh build then fails. `wave doctor` names the crate; `--fix-cache` moves it aside and cargo re-extracts it.
- Four agents at a time, not eleven: same result, a quarter of the tokens, no rate-limit deaths. A dead agent is resumed, not redispatched.
- Everything is Python because the orchestration loop must not depend on the user's shell.
- Idempotent where it can be: `next`, `verify`, `order`, `status`, `why`, `lint`, `stats` are read-only; `dispatch` keeps an existing worktree; `close-parents` and `cleanup` skip what is done; `plan` refuses to run twice; `merge` re-checks `MERGEABLE` and CI before every single merge and stops at the first that is not.

## Layout

```
.claude-plugin/plugin.json      manifest
.claude-plugin/marketplace.json this repo is its own marketplace
.wave.json                      this repo's own gate and serial files
skills/wave/SKILL.md            the orchestrator procedure Claude follows
skills/define/SKILL.md          the authoring procedure: the refinement session that ends only at Ready
skills/architecture-designer/   vendored MIT skill (Jeffallan) with its references/; provenance in skills/THIRD_PARTY.md
improve-codebase-architecture/  the architecture review: deepening candidates as a visual report, then a grilling loop
scripts/wave.py                 the deterministic steps (stdlib only); one file by design, no section past 1100 lines (docs/decisions/008)
scripts/e2e.py                  one end-to-end run against a sandbox repository
scripts/fake_agent.py           the agent the e2e run plays: change, commit, push, PR; keeps both sides of a conflict
hooks/guards.py                 the PreToolUse guard hooks: attribution, forbidden git, secret reads, dispatch contract (fail open)
templates/agent.md              the per-issue prompt handed to each agent
templates/issue-contract.md     what an issue must carry
tests/                          the suite: a fake gh, recorded fixtures, a temporary git repo
tests/e2e-plan/                 the epic e2e.py plans each run: four leaves, two arranged to conflict, one to be caught lying
.github/workflows/ci.yml        the suite and the guarantees on Ubuntu and macOS
```

MIT.
