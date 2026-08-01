# Detection sources - how each percentage is obtained

## 1. Session usage (5-hour limit) and weekly usage

**Primary - EXACT:** a provider state file (default
`%LOCALAPPDATA%\ClaudeUsageTracker\state.json`, configurable via
`tracker_state_path`), written atomically by a companion tracker - if one is
installed - that polls claude.ai's own usage endpoints (web endpoint with
cookie, OAuth fallback). This is the same data `/usage` shows. Shape:

```json
{"fetched_at": "...", "stale": false,
 "limits": [{"kind": "session", "percent": 90.0, "resets_at": "..."},
            {"kind": "weekly_all", "percent": 32.0, "resets_at": "..."},
            {"kind": "weekly_scoped", "percent": 11.0, "resets_at": "..."}]}
```

- `session` -> our "session" monitor; max of `weekly_all`/`weekly_scoped`
  -> our "weekly" monitor.
- **Why read this file instead of polling ourselves:** the endpoint is
  rate-limited and the tracker's docs record real lockouts from duplicate
  pollers. One poller (the tracker) + readers (us) is the correct topology.
  This skill makes **zero network calls**.
- **Staleness:** readings older than `tracker_stale_seconds` (600s, matching
  the tracker's own rule) or flagged `stale` are shown with a STALE label and
  **never** used for threshold decisions.

**Fallback - ESTIMATE (low confidence):** rolling token sums over
`~/.claude/projects/**/*.jsonl` (5h / 7d windows, cached, capped at
`estimation_max_bytes_per_file` per file). Quota consumption weighting
(cache reads vs fresh tokens, model multipliers) is not public, so a
percentage is only computed if the user calibrates `session_token_budget` /
`weekly_token_budget` in config; otherwise raw token counts are reported
with "no percent available". **Estimated values are always labeled.**

## 2. Context-window usage

**MEASURED** from the current session transcript
(`~/.claude/projects/<munged-cwd>/<session>.jsonl`; hooks receive the exact
`transcript_path`). The last non-sidechain assistant message's
`message.usage` gives current context size:
`input_tokens + cache_creation_input_tokens + cache_read_input_tokens +
output_tokens`. Percent = tokens / window.

- Window defaults to `context_window_tokens` (200000). With
  `context_window_auto` on, it bumps to 1,000,000 when the model id contains
  "1m" or observed tokens exceed the configured window - then labeled
  "measured (window size inferred)".
- Auto-compaction may fire before 100%; the percentage is of the raw window.

## 3. Simulated values

`simulate set --session N ...` overrides any monitor, labeled `simulated`.
Used by tests, dry-run, and manual verification. `simulate clear` removes it.

## Exact vs estimated - summary

| Value | Class | Condition |
|---|---|---|
| session/weekly % from tracker state | exact | reading fresh (<600s) |
| same, stale | stale (display only) | never drives decisions |
| session/weekly from transcripts | estimate, low confidence | only with calibrated budgets; else tokens-only |
| context % | measured | transcript exists |
| context window size 1M bump | measured (window inferred) | model "1m" or overflow |
| anything via `simulate` | simulated | testing only |

## Honest limitations - what Claude Code does not expose

1. **No official quota API for sessions.** Claude Code gives hooks no
   session/weekly rate-limit numbers (statusline/hook JSON has cost and
   transcript info, not limit utilization). Exact percentages here exist only
   because the separate tracker polls claude.ai's endpoints; those endpoints
   are undocumented and can change or rate-limit at any time.
2. **If the tracker is not running,** its state goes stale and this skill
   degrades to labeled estimates / "unknown" + manual `/create-handoff` - by
   design, rather than pretending.
3. **Quota weighting is unknowable locally.** Token sums from transcripts
   cannot be converted to a true percentage without a calibrated budget.
4. **Weekly reset schedule** is known only from the tracker's `resets_at`.
5. **Context measurement lags by one response** (usage appears on the last
   assistant message) and auto-compaction can change context asynchronously.
6. **Hook timing:** checks run at prompt-submit and stop; a limit crossed
   mid-turn is caught at the next boundary (plus the tracker's own
   every-tool-call hook as a backstop at its threshold).
7. **Same-conversation resume** requires the conversation to still be open;
   the resume prompt for new conversations covers the other case.
