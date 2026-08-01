---
name: usage-limit-handoff
description: Use when a usage-limit warning or critical handoff message tagged [usage-limit-handoff] appears, when the user asks about session/weekly/context usage or /usage-status, when a handoff must be created before a limit hits (/create-handoff), or when resuming work after a limit reset (/resume-handoff, CLAUDE-HANDOFF.md exists).
---

# Usage Limit Handoff Manager

Continuously monitors three limits - session usage, weekly usage, and
context-window usage - warns at 90%, and at 95% forces a structured handoff
(`CLAUDE-HANDOFF.md` + `.claude/handoff-state.json`) so work survives the
limit. Thresholds are configurable in
`~/.claude/usage-limit-handoff/config.json`.

Engine: `scripts/usage_monitor.py` (this skill's directory). All commands
below run from the **project root**. `PY` = the Python that installed the
hooks (see the hook command registered in `~/.claude/settings.json`).

## Detection - never invent numbers

| Limit | Primary source | Label | Fallback |
|---|---|---|---|
| Session (5h) | exact-provider `state.json` (read-only, if installed) | exact | transcript token estimate - percent ONLY if budget calibrated, else tokens + "uncalibrated" |
| Weekly | same | exact | same |
| Context window | current transcript `usage` fields | measured | "unknown" if no transcript |

Every reported value carries a confidence label (exact / measured /
estimated / simulated / stale / unknown). Stale or simulated values are
labeled as such; stale values never trigger handoffs. If detection fails,
say so and rely on manual `/create-handoff` - do not claim exact detection.

## Quick reference

| Task | Command |
|---|---|
| Status | `PY scripts/usage_monitor.py status --json` |
| Manual handoff | `handoff prepare --trigger manual --force` -> fill draft -> `handoff finalize --trigger manual` |
| Resume | `resume check` -> work -> `resume mark` |
| Monitoring on/off | `monitor on` / `monitor off` |
| Simulate usage (testing) | `simulate set --session 96` / `simulate clear` |
| Full demo without real usage | `dry-run` |

## Warning procedure (>= 90%)

When a `[usage-limit-handoff] WARNING` appears: tell the user, finish the
current atomic task, and avoid starting large new work. Do not create a
handoff yet unless the user asks.

## Handoff procedure (>= 95%, or /create-handoff)

Follow exactly, in order:

1. **Stop starting new implementation tasks.**
2. **Safely finish or pause the current atomic operation** (complete the
   in-progress edit/test so nothing is left half-written).
3. Run `handoff prepare --trigger <session|weekly|context|manual>`. It
   records git facts and writes `CLAUDE-HANDOFF.md.draft.md`.
4. **Fill every `_TODO_` section of the draft** with real content from this
   conversation (objective, work completed, decisions, stopped-at point,
   priority-ordered remaining tasks, risks, restart commands, read-first
   files, do-not-repeat list, next action). Write
   `.claude/handoff-meta.draft.json` with `completed_tasks`, `active_task`,
   `pending_tasks`, `validation_status`, `resume_mode`.
5. **Run only quick, safe validation** (a fast test or build check) and
   record the result in the draft; skip anything slow or risky.
6. Run `handoff finalize --trigger <same>`. It validates sections, redacts
   secrets, atomically promotes the draft, writes
   `.claude/handoff-state.json`, and prints the resume instruction -
   **end your reply with that resume instruction verbatim.**

Never put API keys, credentials, tokens, or secret file contents in a
handoff. Never run destructive git operations (reset --hard, force-push,
clean, checkout --) as part of a handoff. Do not commit unless
`auto_commit` is true in config (then finalize commits with a clear
checkpoint message, excluding secret-looking paths).

## Resume procedure (same conversation or new)

Trigger: `[usage-limit-handoff]` recovery message, /resume-handoff, or a
`CLAUDE-HANDOFF.md` found in a project.

1. Run `resume check` - it compares the recorded branch/commit/changed files
   against the repository now.
2. Read `CLAUDE-HANDOFF.md` and `.claude/handoff-state.json`.
3. Report any drift to the user before acting; if the repo contradicts the
   handoff, ask how to proceed.
4. Continue from **Next Action**. Do not redo anything in **Work Completed**
   or **Do Not Repeat Or Change**. Ask the user only when a real decision or
   missing credential blocks progress.
5. After work has genuinely resumed, run `resume mark` - this archives the
   handoff to `.claude/handoff-archive/` and re-arms monitoring so a later
   95% breach produces a fresh handoff.

## Coexistence with an exact-usage provider (e.g. Claude Usage Tracker)

If a companion tracker is installed (separate tool; do not modify it), this
skill READS its state file for exact percentages and adds:
earlier warnings, context-window coverage, the rich structured handoff, and
resume verification. The tracker checkpoints independently at its own
threshold and then restricts writes to `.claude/usage-tracker/` only - so
this skill's handoff threshold must stay BELOW the tracker's threshold
(installer warns if not). If the tracker's checkpoint message appears, its
procedure takes precedence; finish this skill's handoff first only if
already mid-procedure.

## More

- Sources, exact-vs-estimated, limitations: `references/detection-sources.md`
- Install / uninstall / manual testing: `README.md`
- Config keys and defaults: `README.md` + `~/.claude/usage-limit-handoff/config.json`
