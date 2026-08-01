---
description: Show current Claude usage (session, weekly, context window) with exact/estimated labels
---
This machine uses the usage-limit-handoff skill.

Run this in the project root (Bash tool):

```
"{{PYTHON}}" "{{SCRIPT}}" status --json
```

Then report to the user, in plain prose:
- each limit's percentage WITH its source and confidence label
  (exact / measured / estimated / simulated / stale / unknown),
- reset times where present,
- the monitoring phase, thresholds, and whether a handoff or resume is pending.

If a value is estimated or unavailable, say so plainly. Never invent a
percentage that the tool did not report.
