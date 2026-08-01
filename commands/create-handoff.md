---
description: Create or refresh a structured usage-limit handoff (CLAUDE-HANDOFF.md) right now
---
Invoke the usage-limit-handoff skill and follow its Handoff Procedure with
trigger `manual`:

1. Run in the project root: `"{{PYTHON}}" "{{SCRIPT}}" handoff prepare --trigger manual --force`
2. Open the generated `CLAUDE-HANDOFF.md.draft.md` and replace EVERY `_TODO_`
   line with real, specific content from this conversation. Never include
   secrets, API keys, or credential values.
3. Write `.claude/handoff-meta.draft.json` with: completed_tasks (list),
   active_task (string), pending_tasks (list), validation_status (string),
   resume_mode ("same_conversation" | "new_conversation" | "either").
4. Run: `"{{PYTHON}}" "{{SCRIPT}}" handoff finalize --trigger manual`
5. Show the user the resume instruction that finalize prints, and where the
   handoff files are.
