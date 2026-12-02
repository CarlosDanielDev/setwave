# ADR 010 — user progress bars live behind a `progress` key in `.wave.json`

2026-12-02 · issue #149

The fork: (a) a fixed path inside a `.setwave/` directory at the repo root, or (b) a `progress` key in `.wave.json`, which the render already reads, pointing at any file. Chosen: (b). A fixed path would force the file inside the repo, while the owner keeps theirs outside it (`../maestro-handoffs/progress.json`) — and (b) is one key, with a relative path keeping personal paths out of a versioned file (the same problem `#114` fixed for hooks). The file is the orchestrator's to edit by hand: the setwave only reads it, at render time, never writing and never calling gh. Bars render with the same `bar()` as the wave bar — no second format to keep honest — and an invalid entry (no label, non-integer done/total, total <= 0) is skipped rather than breaking the line.
