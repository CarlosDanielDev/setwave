# ADR 009 — prepare comments only on opt-in

2026-12-01 · issue #151

The fork: the gap trail as a default comment on the issue (it gives the next session a trail) versus opt-in. Chosen: opt-in — a public comment is a publication the owner did not approve, and the trail already lives in the body's `## Handoff` and in the printed questions, so the default comment added nothing the owner could not already see. `wave prepare --comment-gaps`, or `.wave.json` `"prepare_comments": true` (which `dispatch`'s implicit prepare also reads), posts it once, deduplicated against an existing trail comment as before.
