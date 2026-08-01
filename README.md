# Usage Limit Handoff Manager

A [Claude Code](https://claude.com/claude-code) skill that continuously
monitors **session usage**, **weekly usage**, and **context-window usage**,
warns at 90%, and at 95% forces a structured, atomic handoff
(`CLAUDE-HANDOFF.md` + `.claude/handoff-state.json`) so work survives the
limit. It auto-detects recovery (default 70%), re-arms, and handles repeated
breaches. Stdlib-only Python, zero network calls, atomic writes everywhere.

Created by Arshit Dobariya. MIT licensed - see `LICENSE`.

## How it works

- **Session / weekly %** - read (read-only) from a companion tracker's state
  file if present (see *Exact detection providers* below): **exact**,
  labeled with fetch time and staleness. Without a provider it falls back to
  rolling token sums over local transcripts - **estimated**, and a percent is
  shown only if you calibrate a token budget; otherwise raw tokens +
  "uncalibrated". It never invents percentages.
- **Context-window %** - **measured** from the current session transcript's
  `usage` fields (input + cache + output tokens vs. the model's window;
  auto-detects 1M-context models).
- Two hooks (UserPromptSubmit + Stop) inject warnings at the warning
  threshold, and at the critical threshold walk Claude through a structured
  handoff - the Stop hook blocks ending the turn until the handoff exists
  (with loop guards so a session can never be trapped).
- Five slash commands: `/usage-status`, `/create-handoff`, `/resume-handoff`,
  `/usage-monitor-on`, `/usage-monitor-off`.

## Install

Requirements: Claude Code, Python 3.10+, git (optional but recommended).

```
git clone https://github.com/arshitP/claude-usage-limit-handoff "%USERPROFILE%\.claude\skills\usage-limit-handoff"
python "%USERPROFILE%\.claude\skills\usage-limit-handoff\scripts\install.py"
```

(macOS/Linux: clone into `~/.claude/skills/usage-limit-handoff` and run
`python3 .../scripts/install.py`.)

The installer backs up `~/.claude/settings.json`, registers the two hooks,
installs the five slash commands with your real paths substituted, and
creates the default config. Idempotent; hooks take effect from the next
session. Verify with `/usage-status`.

## Layout

```
SKILL.md                      # procedures Claude follows
scripts/usage_monitor.py      # engine (detection, thresholds, handoff, resume)
scripts/install.py            # installer / uninstaller
commands/*.md                 # the five slash commands
templates/CLAUDE-HANDOFF.template.md
references/detection-sources.md   # sources, exact-vs-estimated, limitations
tests/test_usage_monitor.py
```

Runtime data: `~/.claude/usage-limit-handoff/` (config + state).
Per-project artifacts: `CLAUDE-HANDOFF.md`, `.claude/handoff-state.json`,
archives in `.claude/handoff-archive/`.

## Configuration - `~/.claude/usage-limit-handoff/config.json`

| Key | Default | Meaning |
|---|---|---|
| warning_threshold | 90 | warn at/above this percent |
| handoff_threshold | 95 | force handoff at/above |
| rearm_threshold | 70 | recovery point for resume + re-arm |
| polling_interval | 60 | seconds between full hook re-checks |
| warning_cooldown | 600 | seconds between repeated warnings/hints |
| auto_commit | false | checkpoint commit at finalize (secret-looking paths excluded) |
| handoff_filename | CLAUDE-HANDOFF.md | |
| state_filename | .claude/handoff-state.json | |
| monitor_session_usage / monitor_weekly_usage / monitor_context_window | true | per-limit switches |
| redact_sensitive_data | true | redaction pass on handoff text |
| context_window_tokens / context_window_auto | 200000 / true | window size + 1M auto-bump |
| session_token_budget / weekly_token_budget | null | calibrate to give fallback estimates a percent |
| tracker_state_path / tracker_stale_seconds | auto / 600 | exact-provider state location + staleness rule |
| stop_block_limit | 2 | max Stop-hook blocks per breach (anti-loop) |

## Exact detection providers

Claude Code does not expose session/weekly quota numbers to hooks, so exact
percentages require an external provider that polls claude.ai's usage
endpoints. This skill reads (never writes) a provider state file - default
`%LOCALAPPDATA%\ClaudeUsageTracker\state.json`, configurable via
`tracker_state_path` - in this shape:

```json
{"fetched_at": "<ISO-8601>", "stale": false,
 "limits": [{"kind": "session",    "percent": 42.0, "resets_at": "<ISO-8601>"},
            {"kind": "weekly_all", "percent": 17.0, "resets_at": "<ISO-8601>"}]}
```

Any tool that atomically writes this file can serve as the provider. Readings
older than `tracker_stale_seconds` are labeled STALE and never drive
decisions. **Run exactly one poller per machine** - the endpoints are
rate-limited. If a provider also enforces its own checkpoint threshold, keep
this skill's `handoff_threshold` below it (the installer warns if not).
Without any provider, the skill degrades honestly to labeled estimates and
manual `/create-handoff`.

## Manual testing

Full flow without waiting for real usage (sandboxed; prints PASS/FAIL):

```
python scripts/usage_monitor.py dry-run
```

runs 89 -> 90 (warn) -> 94 -> 95 (handoff #1) -> 99 (no duplicate) -> 70
(resume + re-arm) -> 95 (fresh handoff #2).

Live in a session: `python scripts/usage_monitor.py simulate set --session 96`,
send any prompt, then `... simulate clear`.

Test suite:

```
python -m unittest discover -s tests -v
```

PowerShell note: if you quote the python path, prefix the call operator
(`& "C:\...\python.exe" ...`); unquoted paths need no `&`.

## Uninstall

```
python scripts/install.py --uninstall
```

Removes exactly the two hook entries and five command files it installed.
Then optionally delete the skill directory, `~/.claude/usage-limit-handoff/`,
and per-project `CLAUDE-HANDOFF*` / `.claude/handoff-state.json` /
`.claude/handoff-archive/` files.

## Safety properties

- Never runs destructive git operations; never commits unless `auto_commit`
  is enabled (and then excludes secret-looking paths).
- Redacts API keys, tokens, JWTs, private keys, and password-like values from
  handoffs.
- All state/handoff writes are atomic - a partial write can never replace a
  valid previous handoff.
- A monitoring bug exits 0 rather than breaking your session; stale or
  missing data degrades to labeled estimates, never fabricated numbers.

## Feedback

Issues and PRs welcome: https://github.com/arshitP/claude-usage-limit-handoff/issues
