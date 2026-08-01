---
description: Disable usage-limit-handoff monitoring (no warnings, no automatic handoffs)
---
Run: `"{{PYTHON}}" "{{SCRIPT}}" monitor off`
Then confirm to the user that usage-limit-handoff monitoring is disabled and
remind them that no automatic warnings or handoffs will occur until they run
/usage-monitor-on (manual /create-handoff still works).
