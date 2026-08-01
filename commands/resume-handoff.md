---
description: Resume work from the latest usage-limit handoff (verifies repo drift first)
---
Invoke the usage-limit-handoff skill and follow its Resume Procedure:

1. Run in the project root: `"{{PYTHON}}" "{{SCRIPT}}" resume check`
2. Read the handoff file it points to, and its state JSON.
3. Report any drift the check found (branch, commit, changed files) to the
   user BEFORE acting; if drift contradicts the handoff, ask how to proceed.
4. Continue from the handoff's "Next Action" section. Do NOT redo anything
   listed under "Work Completed" or "Do Not Repeat Or Change".
5. Once work has genuinely resumed, run:
   `"{{PYTHON}}" "{{SCRIPT}}" resume mark`
   (this archives the handoff and re-arms monitoring for future breaches).
