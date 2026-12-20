---
name: fix-until-clean
description: Autonomous fix-until-clean review loop for a PR diff — sends the diff to the independent read-only judge (ADR 002), requires a failing test before fixing each blocking finding, and re-reviews the delta up to 3 rounds before halting with an unresolved report. Use when the user says "/setwave:fix-until-clean", "fix until clean", "review loop", "judge and fix PR #N", or wants autonomous judge-fix convergence before looking at the code.
---

# fix-until-clean — independent review, failing test first, max 3 rounds

```
/setwave:fix-until-clean <PR>          e.g. /setwave:fix-until-clean 42   or   /setwave:fix-until-clean owner/repo#42
```

Autonomous convergence loop between two separate minds: the **independent read-only judge** and the **implementing agent**. Script: `python3 "${CLAUDE_PLUGIN_ROOT}/scripts/wave.py"` (aliased as `wave`).

## The separation (ADR 002)

- **The implementing agent never judges its own diff.** Every judgement enters the kernel only as `judge-<PR>.json`, written by the read-only `judge` agent (`agents/judge.md`, tools `Read, Grep, Glob, Write` — the Write is the verdict file only) and re-validated by `wave.py` against `head_sha`, `patch_sha`, evidence quotes, and the fake-done reality scan.
- **You are the orchestrator of the loop, never the judge.** Dispatch the judge and the implementer in separate sessions.

## The loop (hard cap: 3 rounds)

Default cap: **3 rounds** (`--max-rounds 3`). Never run unbounded fix loops.

1. **Round 1 — whole-diff review.**
   - Run `wave judge <PR>` to cut `judge-<PR>.patch` (`origin/<base>...head`) and check the reality scan.
   - Spawn the plugin's `judge` agent (`agents/judge.md`, tools `Read, Grep, Glob, Write`) with `templates/judge.md`, the patch path, head sha, patch sha, reality grade, and issue body. (On any other host: `wave spawn --judge <PR>`.)
   - Re-run `wave judge <PR>` to validate the verdict.
2. **Stop immediately if clean or owner-scoped.**
   - `pass` → clean. Stop and report ready for `wave order` / owner review.
   - `concerns` with nits only (zero `blocking` findings) → clean to merge; carry the nits to the owner.
   - `scope-only concerns` → not a fix round; ask the owner (accept as is or split a follow-up).
3. **Fix step (only on `fail` or any `blocking` finding) — failing test first.**
   Send the blocking findings (each `file:line`, `note`, `quote`) back to the implementing agent in the PR's worktree with these mandatory steps for **every** blocking finding:
   1. **Reproduce** the fault from the cited `file:line` and `quote`.
   2. **Write a failing test first** that proves the fault exists, and run it in foreground to confirm it fails for the right reason.
   3. **Apply the minimal fix** until the new regression test and the full repo gate pass in foreground.
   4. **Commit and push** to the PR branch (never force-push).
4. **Rounds 2..3 — delta re-review.**
   - Run `wave judge <PR> --since` (or `wave spawn --judge <PR> --since`). The kernel cuts `judge-<PR>.delta.patch` (`<prev_sha>..<head_sha>`), tracks the round counter in `judge-<PR>.rounds.json`, and renders `templates/judge-round.md` with the previous findings and the round number (`Round N of 3`).
   - Spawn the independent `judge` agent on the delta prompt. It answers every previous finding `fixed` / `not fixed`, checks that blocking fixes are backed by tests, and opens new findings only for faults the delta introduced or standing blockers.
   - Validate with `wave judge <PR>`. If clean, stop (step 2). If blocking findings remain and `round < max_rounds`, return to step 3.
5. **Honest termination at the cap (round 3 / `--max-rounds`).**
   - If blocking findings still stand after round 3, or if a 4th round is attempted past the cap, `wave judge` and `wave spawn --judge` refuse with `JUDGE-ROUND-CAP` and print a structured **Unresolved Report** listing every remaining blocking finding (`file:line`, `note`, `evidence`, `quote`), rounds attempted (`3/3`), and head SHA.
   - **Halt immediately. Never claim done. Never merge. Never soften a blocking finding into a nit to force a pass.** Hand the unresolved report verbatim to the owner.

## Non-negotiables

- No self-grading: producer and judge are always separate sessions (ADR 002).
- No fix without a failing test first for every blocking finding.
- No round past the cap: 3 rounds autonomous max by default (`JUDGE-ROUND-CAP`).
- No fake green: if blockers remain at round 3, stop and report what is unresolved.
- No force-push, no auto-merge (`--auto` never), no AI attribution lines.
