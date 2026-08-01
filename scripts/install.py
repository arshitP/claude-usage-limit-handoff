#!/usr/bin/env python3
"""Installer / uninstaller for the Usage Limit Handoff Manager.

install   : backs up ~/.claude/settings.json, registers two hooks
            (UserPromptSubmit + Stop), copies the five slash commands into
            ~/.claude/commands/ with real paths substituted, and creates the
            default config. Idempotent - safe to re-run.
uninstall : removes exactly the hook entries and command files this installer
            added. Config, state, and any handoff files are left in place.

It never touches the Claude Usage Tracker's hooks or files.
"""
import os
import shutil
import sys
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT = SKILL_DIR / "scripts" / "usage_monitor.py"
MARKER = "usage_monitor.py"  # our hook entries are identified by this substring
COMMANDS = ["usage-status.md", "create-handoff.md", "resume-handoff.md",
            "usage-monitor-on.md", "usage-monitor-off.md"]
CMD_MARKER = "usage-limit-handoff"

sys.path.insert(0, str(SKILL_DIR / "scripts"))
from usage_monitor import DEFAULTS, atomic_write_json, read_json  # noqa: E402


def claude_root() -> Path:
    return Path.home() / ".claude"


def settings_path() -> Path:
    return claude_root() / "settings.json"


def hook_entry(event: str) -> dict:
    cmd = '"%s" "%s" check --event %s' % (sys.executable, SCRIPT,
                                          "prompt" if event == "UserPromptSubmit"
                                          else "stop")
    return {"hooks": [{"type": "command", "command": cmd, "timeout": 20}]}


def has_our_entry(entries: list) -> bool:
    for e in entries or []:
        for h in e.get("hooks", []):
            if MARKER in str(h.get("command", "")):
                return True
    return False


def install() -> int:
    sp = settings_path()
    settings = read_json(sp, default=None)
    if not isinstance(settings, dict):
        print("ERROR: cannot parse %s - aborting, nothing changed" % sp)
        return 1
    backup = sp.with_name("settings.backup-usage-handoff-%d.json" % int(time.time()))
    shutil.copy2(sp, backup)
    print("backed up settings to %s" % backup)

    hooks = settings.setdefault("hooks", {})
    changed = False
    for event in ("UserPromptSubmit", "Stop"):
        entries = hooks.setdefault(event, [])
        if not has_our_entry(entries):
            entries.append(hook_entry(event))
            changed = True
            print("registered %s hook" % event)
        else:
            print("%s hook already registered" % event)
    if changed:
        atomic_write_json(sp, settings)

    cmd_dir = claude_root() / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    for name in COMMANDS:
        src = (SKILL_DIR / "commands" / name).read_text(encoding="utf-8")
        src = src.replace("{{PYTHON}}", sys.executable).replace("{{SCRIPT}}", str(SCRIPT))
        (cmd_dir / name).write_text(src, encoding="utf-8")
    print("installed commands: " + ", ".join("/" + n[:-3] for n in COMMANDS))

    cfg_path = Path.home() / ".claude" / "usage-limit-handoff" / "config.json"
    if not cfg_path.exists():
        atomic_write_json(cfg_path, dict(DEFAULTS))
        print("created default config at %s" % cfg_path)
    else:
        print("config already exists at %s (left untouched)" % cfg_path)

    # Coexistence check with the Claude Usage Tracker (never modified by us).
    local = os.environ.get("LOCALAPPDATA", "")
    tcfg = read_json(Path(local) / "ClaudeUsageTracker" / "config.json", default={})
    tracker_threshold = (tcfg or {}).get("threshold_percent", 95)
    my = read_json(cfg_path, default=DEFAULTS)
    if my.get("handoff_threshold", 95) >= tracker_threshold:
        print("\nWARNING: the Claude Usage Tracker checkpoints at %s%% and this "
              "skill's handoff_threshold is %s%%. At/after the tracker's "
              "threshold its restrict mode only permits writes under "
              ".claude/usage-tracker/, which can block this skill's root-level "
              "handoff writes. Recommended: set \"handoff_threshold\": %d in\n"
              "  %s\nso the rich handoff completes BEFORE the tracker locks the "
              "session. (Neither tool was modified; see the skill's "
              "references/detection-sources.md for the full rationale.)"
              % (tracker_threshold, my.get("handoff_threshold", 95),
                 max(1, int(tracker_threshold) - 1), cfg_path))
    print("\ninstall complete - monitoring is active from the NEXT session "
          "(hooks load at session start). Verify with: /usage-status")
    return 0


def uninstall() -> int:
    sp = settings_path()
    settings = read_json(sp, default=None)
    if isinstance(settings, dict):
        hooks = settings.get("hooks", {})
        changed = False
        for event in ("UserPromptSubmit", "Stop"):
            entries = hooks.get(event, [])
            kept = [e for e in entries
                    if not any(MARKER in str(h.get("command", ""))
                               for h in e.get("hooks", []))]
            if len(kept) != len(entries):
                hooks[event] = kept
                changed = True
                print("removed %s hook" % event)
        if changed:
            atomic_write_json(sp, settings)
    for name in COMMANDS:
        p = claude_root() / "commands" / name
        try:
            if p.exists() and CMD_MARKER in p.read_text(encoding="utf-8"):
                p.unlink()
                print("removed /%s" % name[:-3])
        except OSError:
            pass
    print("uninstalled. Left in place: skill directory, config/state under "
          "~/.claude/usage-limit-handoff, and any CLAUDE-HANDOFF.md / "
          ".claude/handoff-state.json files in projects.")
    return 0


if __name__ == "__main__":
    sys.exit(uninstall() if "--uninstall" in sys.argv else install())
