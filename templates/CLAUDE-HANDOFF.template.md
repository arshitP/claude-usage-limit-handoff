# CLAUDE-HANDOFF

> Machine-verified facts were filled in automatically. Every `_TODO_` line
> MUST be replaced with real content before `handoff finalize` is run.

| Field | Value |
|---|---|
| Project | {{PROJECT_NAME}} |
| Repository path | {{PROJECT_PATH}} |
| Created (UTC) | {{TIMESTAMP}} |
| Branch | {{BRANCH}} |
| Latest commit | {{LAST_COMMIT}} |
| Git note | {{GIT_NOTE}} |
| Trigger | {{TRIGGER}} |
| Detected usage at handoff | {{USAGE_SUMMARY}} |

## Objective
_TODO_ (the original objective of this work session, in 1-3 sentences)

## Work Completed
_TODO_ (bullet list of everything actually finished and verified)

## Files Changed
Working tree at handoff time (from `git status`):
{{MODIFIED_FILES}}

_TODO_ (annotate: which files were created / modified / deleted, and why)

## Architectural Decisions
_TODO_ (important decisions made and their reasons; write "none" if none)

## Tests And Validation
_TODO_ (tests/validation that were run and their results)

## Failures And Unresolved Errors
_TODO_ (failing tests, known bugs, unresolved errors; write "none" if none)

## Current State
_TODO_ (overall implementation state: what works, what is partial)

## Stopped At
_TODO_ (the exact point where work stopped - file, function, step)

## Remaining Tasks
_TODO_ (priority-ordered list of what is left)

## Risks Assumptions Blockers
_TODO_ (risks taken, assumptions made, anything blocking progress)

## Restart And Validation Commands
_TODO_ (exact commands to build/run/validate the project; redact secrets)

## Read These Files First
_TODO_ (files the next Claude instance must read before touching code)

## Do Not Repeat Or Change
_TODO_ (completed work that must not be redone; decisions not to reopen)

## Next Action
_TODO_ (the single recommended next action, stated imperatively)

## Resume Prompt
Copy-paste this into a new Claude conversation:

```
Read {{PROJECT_PATH}}\CLAUDE-HANDOFF.md and
{{PROJECT_PATH}}\.claude\handoff-state.json.
Inspect `git status`, `git log --oneline -10`, and the files listed under
"Read These Files First". Verify the handoff still matches the repository
(branch, latest commit, modified files) and report any drift before acting.
Then continue from the "Next Action" section. Do not redo anything listed
under "Work Completed" or "Do Not Repeat Or Change". Ask me only when a real
decision or a missing credential blocks progress.
```

If instead the SAME conversation becomes usable again after the limit resets:
say "resume the handoff" (or run /resume-handoff). Monitoring auto-detects
recovery and will point at this handoff.
