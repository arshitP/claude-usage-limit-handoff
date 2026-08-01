#!/usr/bin/env python3
"""Usage Limit Handoff Manager - core engine.

Detects session / weekly / context-window usage, warns at a configurable
threshold, forces a structured handoff at a critical threshold, and manages
re-arm + resume cycles.

Detection sources (see references/detection-sources.md):
  session/weekly : Claude Usage Tracker state.json (EXACT, read-only reuse)
                   -> fallback: local transcript token estimation (ESTIMATE)
  context window : current session transcript usage fields (MEASURED)

No network calls are made by this script, ever. No destructive git operations.
All state/handoff writes are atomic (temp file + os.replace).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

VERSION = "1.0.0"

# Env overrides so tests / dry-run never touch real data.
ENV_HOME = "USAGE_HANDOFF_HOME"                # config + state base dir
ENV_TRACKER_STATE = "USAGE_HANDOFF_TRACKER_STATE"  # tracker state.json path
ENV_CLAUDE_DIR = "USAGE_HANDOFF_CLAUDE_DIR"    # ~/.claude (transcript root)

SKILL_DIR = Path(__file__).resolve().parent.parent

DEFAULTS = {
    "warning_threshold": 90,
    "handoff_threshold": 95,
    "rearm_threshold": 70,
    "polling_interval": 60,          # seconds between full hook re-checks
    "warning_cooldown": 600,         # seconds between repeated warnings
    "auto_commit": False,
    "handoff_filename": "CLAUDE-HANDOFF.md",
    "state_filename": ".claude/handoff-state.json",
    "archive_dirname": ".claude/handoff-archive",
    "monitor_session_usage": True,
    "monitor_weekly_usage": True,
    "monitor_context_window": True,
    "redact_sensitive_data": True,
    "context_window_tokens": 200000,
    "context_window_auto": True,     # bump to 1M if model/usage indicates it
    "session_token_budget": None,    # calibrate to get fallback percentages
    "weekly_token_budget": None,
    "tracker_state_path": None,      # default: %LOCALAPPDATA%/ClaudeUsageTracker/state.json
    "tracker_stale_seconds": 600,    # matches the tracker's own staleness rule
    "estimation_max_bytes_per_file": 5000000,
    "stop_block_limit": 2,           # max Stop-hook blocks per breach (loop guard)
}

REQUIRED_SECTIONS = [
    "## Objective", "## Work Completed", "## Files Changed",
    "## Architectural Decisions", "## Tests And Validation",
    "## Failures And Unresolved Errors", "## Current State", "## Stopped At",
    "## Remaining Tasks", "## Risks Assumptions Blockers",
    "## Restart And Validation Commands", "## Read These Files First",
    "## Do Not Repeat Or Change", "## Next Action", "## Resume Prompt",
]

REDACTIONS = [
    (re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"), "[REDACTED:anthropic-key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[REDACTED:api-key]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:github-token]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED:aws-key]"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"), "[REDACTED:slack-token]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}"),
     "[REDACTED:jwt]"),
    (re.compile(r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token)"
                r"(\s*[=:]\s*)\S+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{16,}"), "Bearer [REDACTED]"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
     "[REDACTED:private-key]"),
]


# ---------------------------------------------------------------- paths / io

def now_ts() -> float:
    return time.time()


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def home_dir() -> Path:
    override = os.environ.get(ENV_HOME)
    base = Path(override) if override else Path.home() / ".claude" / "usage-limit-handoff"
    (base / "state").mkdir(parents=True, exist_ok=True)
    return base


def claude_dir() -> Path:
    override = os.environ.get(ENV_CLAUDE_DIR)
    return Path(override) if override else Path.home() / ".claude"


def config_path() -> Path:
    return home_dir() / "config.json"


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def atomic_write_json(path: Path, obj) -> None:
    """Serialize FIRST, then temp-write + os.replace. A failure at any point
    leaves the previous file untouched."""
    data = json.dumps(obj, indent=2, ensure_ascii=True)
    _atomic_write_bytes(path, data.encode("utf-8"))


def atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".tmp.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, str(path))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    stored = read_json(config_path(), default={})
    if isinstance(stored, dict):
        cfg.update(stored)
    return cfg


def quarantine_corrupt(path: Path) -> None:
    """Never let a corrupt file poison state: move it aside, keep evidence."""
    if path.exists():
        try:
            os.replace(str(path), str(path) + ".corrupt-%d" % int(now_ts()))
        except OSError:
            pass


# ------------------------------------------------------------- monitor state

def project_key(project_dir: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(project_dir))


def monitor_state_path(project_dir: Path) -> Path:
    return home_dir() / "state" / (project_key(project_dir) + ".json")


def global_flags_path() -> Path:
    return home_dir() / "state" / "monitor.json"


def simulate_path() -> Path:
    return home_dir() / "state" / "simulate.json"


def default_monitor_state() -> dict:
    return {"phase": "armed", "breach_id": None, "trigger_type": None,
            "last_check": 0, "last_warn_ts": 0, "last_warn_pct": 0,
            "stop_blocks": 0, "cached_usage": None, "resume_hint_ts": 0}


def load_monitor_state(project_dir: Path) -> dict:
    st = read_json(monitor_state_path(project_dir))
    if not isinstance(st, dict) or "phase" not in st:
        if monitor_state_path(project_dir).exists():
            quarantine_corrupt(monitor_state_path(project_dir))
        st = default_monitor_state()
    return st


def save_monitor_state(project_dir: Path, st: dict) -> None:
    atomic_write_json(monitor_state_path(project_dir), st)


def monitoring_enabled() -> bool:
    flags = read_json(global_flags_path(), default={})
    return bool(flags.get("enabled", True)) if isinstance(flags, dict) else True


def set_monitoring(enabled: bool) -> None:
    atomic_write_json(global_flags_path(), {"enabled": enabled, "changed_at": iso(now_ts())})


# ----------------------------------------------------------------- detection

def tracker_state_file(cfg: dict) -> Path:
    override = os.environ.get(ENV_TRACKER_STATE) or cfg.get("tracker_state_path")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(local) / "ClaudeUsageTracker" / "state.json"


def read_tracker(cfg: dict, now: float) -> "dict | None":
    st = read_json(tracker_state_file(cfg))
    if not isinstance(st, dict) or not isinstance(st.get("limits"), list):
        return None
    stale = bool(st.get("stale"))
    age = None
    try:
        fetched = datetime.fromisoformat(st["fetched_at"]).timestamp()
        age = max(0.0, now - fetched)
        if age > cfg["tracker_stale_seconds"]:
            stale = True
    except (KeyError, ValueError, TypeError):
        stale = True
    limits = {}
    for entry in st["limits"]:
        try:
            limits[str(entry["kind"])] = {
                "percent": float(entry["percent"]),
                "resets_at": str(entry.get("resets_at", "")),
            }
        except (KeyError, TypeError, ValueError):
            continue
    return {"limits": limits, "stale": stale, "age_seconds": age,
            "fetched_at": st.get("fetched_at")}


def _iter_tail_lines(path: Path, max_bytes: int = 2 * 1024 * 1024):
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(max(0, size - max_bytes))
            chunk = f.read()
    except OSError:
        return []
    lines = chunk.split(b"\n")
    if size > max_bytes and lines:
        lines = lines[1:]  # first line probably truncated
    return lines


def find_transcript(project_dir: Path) -> "Path | None":
    proj_root = claude_dir() / "projects" / project_key(project_dir)
    try:
        candidates = sorted(proj_root.glob("*.jsonl"),
                            key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return None
    return candidates[0] if candidates else None


def read_context_usage(transcript: "Path | None", cfg: dict) -> dict:
    base = {"percent": None, "tokens": None, "window": None, "model": None,
            "source": "transcript", "confidence": "unknown",
            "note": "no transcript found"}
    if transcript is None or not transcript.exists():
        return base
    for raw in reversed(_iter_tail_lines(transcript)):
        if b'"usage"' not in raw:
            continue
        try:
            obj = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        if obj.get("type") != "assistant" or obj.get("isSidechain"):
            continue
        usage = (obj.get("message") or {}).get("usage") or {}
        if "input_tokens" not in usage:
            continue
        tokens = (int(usage.get("input_tokens") or 0)
                  + int(usage.get("cache_creation_input_tokens") or 0)
                  + int(usage.get("cache_read_input_tokens") or 0)
                  + int(usage.get("output_tokens") or 0))
        model = (obj.get("message") or {}).get("model")
        window = int(cfg["context_window_tokens"])
        inferred = False
        if cfg.get("context_window_auto"):
            if (model and ("1m" in str(model).lower())) or tokens > window:
                window, inferred = 1000000, True
        return {"percent": round(tokens * 100.0 / window, 1), "tokens": tokens,
                "window": window, "model": model, "source": "transcript",
                "confidence": "measured" if not inferred
                              else "measured (window size inferred)",
                "note": "sum of input+cache+output tokens of last main-loop "
                        "assistant message"}
    base["note"] = "no assistant usage entries in transcript tail"
    return base


def _estimate_tokens(hours: float, cfg: dict, now: float) -> "int | None":
    """Rolling token sum over local transcripts. Coarse, bounded, cached."""
    cache_file = home_dir() / "state" / "estimate-cache.json"
    cache = read_json(cache_file, default={})
    key = "h%g" % hours
    if isinstance(cache, dict) and key in cache:
        entry = cache[key]
        if now - entry.get("ts", 0) < max(300, cfg["polling_interval"] * 5):
            return entry.get("tokens")
    cutoff = now - hours * 3600
    total, partial = 0, False
    root = claude_dir() / "projects"
    try:
        files = [p for p in root.glob("*/*.jsonl") if p.stat().st_mtime >= cutoff]
    except OSError:
        return None
    for p in files[:200]:
        cap = cfg["estimation_max_bytes_per_file"]
        if p.stat().st_size > cap:
            partial = True
        for raw in _iter_tail_lines(p, max_bytes=cap):
            if b'"usage"' not in raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
                ts = datetime.fromisoformat(
                    obj["timestamp"].replace("Z", "+00:00")).timestamp()
                if ts < cutoff:
                    continue
                u = (obj.get("message") or {}).get("usage") or {}
                total += (int(u.get("input_tokens") or 0)
                          + int(u.get("cache_creation_input_tokens") or 0)
                          + int(u.get("output_tokens") or 0))
            except (ValueError, KeyError, TypeError):
                continue
    if isinstance(cache, dict):
        cache[key] = {"ts": now, "tokens": total, "partial": partial}
        try:
            atomic_write_json(cache_file, cache)
        except OSError:
            pass
    return total


def _estimated_limit(kind: str, cfg: dict, now: float) -> dict:
    hours = 5 if kind == "session" else 168
    budget = cfg.get("session_token_budget" if kind == "session"
                     else "weekly_token_budget")
    tokens = _estimate_tokens(hours, cfg, now)
    out = {"percent": None, "tokens": tokens, "source": "transcript-estimate",
           "confidence": "low", "resets_at": None,
           "note": "estimated from local transcripts (rolling %dh window); "
                   "quota consumption weighting is unknown" % int(hours)}
    if tokens is not None and budget:
        out["percent"] = round(tokens * 100.0 / float(budget), 1)
        out["note"] += "; percent uses user-calibrated budget"
    elif tokens is not None:
        out["note"] += "; NO percent available until *_token_budget is calibrated"
    return out


def detect_usage(cfg: dict, project_dir: Path,
                 transcript: "Path | None" = None,
                 now: "float | None" = None) -> dict:
    now = now if now is not None else now_ts()
    monitors = {}
    tracker = read_tracker(cfg, now)

    def from_tracker(kinds):
        if not tracker:
            return None
        best = None
        for k in kinds:
            lim = tracker["limits"].get(k)
            if lim and (best is None or lim["percent"] > best["percent"]):
                best = dict(lim)
                best["kind"] = k
        if best is None:
            return None
        best.update({"source": "claude-usage-tracker",
                     "confidence": "exact", "stale": tracker["stale"],
                     "fetched_at": tracker.get("fetched_at")})
        return best

    if cfg["monitor_session_usage"]:
        m = from_tracker(["session"])
        if m is None or m.get("stale"):
            est = _estimated_limit("session", cfg, now)
            if m is not None:  # keep last exact reading for display, marked stale
                m["note"] = "tracker reading is STALE; not used for decisions"
                est["stale_exact_percent"] = m["percent"]
            m = est if m is None or m.get("stale") else m
        monitors["session"] = m
    if cfg["monitor_weekly_usage"]:
        m = from_tracker(["weekly_all", "weekly_scoped", "weekly"])
        if m is None or m.get("stale"):
            est = _estimated_limit("weekly", cfg, now)
            if m is not None:
                est["stale_exact_percent"] = m["percent"]
            m = est if m is None or m.get("stale") else m
        monitors["weekly"] = m
    if cfg["monitor_context_window"]:
        if transcript is None:
            transcript = find_transcript(project_dir)
        monitors["context"] = read_context_usage(transcript, cfg)

    sim = read_json(simulate_path(), default=None)
    simulated = isinstance(sim, dict) and sim.get("enabled")
    if simulated:
        for k in ("session", "weekly", "context"):
            if sim.get(k) is not None and k in monitors:
                monitors[k] = {"percent": float(sim[k]), "source": "simulated",
                               "confidence": "simulated", "stale": False,
                               "resets_at": sim.get("resets_at")}

    active = [(k, m["percent"]) for k, m in monitors.items()
              if m.get("percent") is not None and not m.get("stale")]
    overall = max(active, key=lambda kv: kv[1]) if active else None
    return {"detected_at": iso(now), "monitors": monitors, "simulated": bool(simulated),
            "overall": {"limit": overall[0], "percent": overall[1]} if overall else None}


# ---------------------------------------------------------------- evaluation

def evaluate(cfg: dict, usage: dict, mstate: dict, now: "float | None" = None) -> dict:
    """Pure decision function: what should the hooks do right now?"""
    now = now if now is not None else now_ts()
    monitors = usage["monitors"]
    active = {k: m["percent"] for k, m in monitors.items()
              if m.get("percent") is not None and not m.get("stale")}
    result = {"action": "none", "limit": None, "percent": None}
    if not active:
        return result
    top_limit = max(active, key=lambda k: active[k])
    top = active[top_limit]

    if mstate["phase"] == "triggered":
        trig = mstate.get("trigger_type")
        trig_pct = active.get(trig, top if trig == "manual" else None)
        if trig_pct is not None and trig_pct <= cfg["rearm_threshold"]:
            return {"action": "resume_ready", "limit": trig, "percent": trig_pct}
        return {"action": "quiet", "limit": top_limit, "percent": top}

    if top >= cfg["handoff_threshold"]:
        return {"action": "critical", "limit": top_limit, "percent": top}
    if top >= cfg["warning_threshold"]:
        cooled = (now - mstate.get("last_warn_ts", 0)) >= cfg["warning_cooldown"]
        risen = top >= mstate.get("last_warn_pct", 0) + 1
        if cooled or risen:
            return {"action": "warn", "limit": top_limit, "percent": top}
        return {"action": "quiet", "limit": top_limit, "percent": top}
    return result


def describe(monitors: dict) -> str:
    parts = []
    for name in ("session", "weekly", "context"):
        m = monitors.get(name)
        if not m:
            continue
        if m.get("percent") is not None:
            tag = m.get("confidence", "?")
            stale = " STALE" if m.get("stale") else ""
            parts.append("%s %.1f%% (%s%s)" % (name, m["percent"], tag, stale))
        elif m.get("tokens") is not None:
            parts.append("%s ~%d tokens (no %% - uncalibrated)" % (name, m["tokens"]))
        else:
            parts.append("%s unknown" % name)
    return "; ".join(parts)


# ----------------------------------------------------------------- git facts

def _git(project_dir: Path, *args) -> "str | None":
    try:
        r = subprocess.run(["git", "-C", str(project_dir)] + list(args),
                           capture_output=True, text=True, timeout=15)
        return r.stdout.strip() if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def git_facts(project_dir: Path) -> dict:
    inside = _git(project_dir, "rev-parse", "--is-inside-work-tree")
    if inside != "true":
        return {"is_repo": False, "branch": None, "last_commit": None,
                "modified_files": [], "note": "not a git repository"}
    status = _git(project_dir, "status", "--porcelain") or ""
    files = [ln[3:].strip() for ln in status.splitlines() if len(ln) > 3][:200]
    return {"is_repo": True,
            "branch": _git(project_dir, "rev-parse", "--abbrev-ref", "HEAD"),
            "last_commit": _git(project_dir, "log", "-1", "--format=%H %s"),
            "modified_files": files, "note": None}


SECRET_PATH_RE = re.compile(
    r"(?i)(^|[\\/])(\.env(\..*)?|.*secret.*|.*credential.*|.*\.pem|.*\.key|"
    r".*apikey.*|.*token.*\.json)$")


def auto_commit(project_dir: Path, breach_id: str) -> dict:
    if not git_facts(project_dir)["is_repo"]:
        return {"attempted": False, "reason": "not a git repository"}
    _git(project_dir, "add", "-A")
    staged = (_git(project_dir, "diff", "--cached", "--name-only") or "").splitlines()
    excluded = [f for f in staged if SECRET_PATH_RE.search(f)]
    for f in excluded:
        _git(project_dir, "reset", "-q", "--", f)
    if not [f for f in staged if f not in excluded]:
        return {"attempted": True, "committed": False, "reason": "nothing to commit",
                "excluded_secret_paths": excluded}
    msg = "checkpoint: usage-limit-handoff auto checkpoint (%s)" % breach_id
    ok = _git(project_dir, "commit", "-m", msg) is not None
    return {"attempted": True, "committed": ok, "message": msg,
            "excluded_secret_paths": excluded}


# ------------------------------------------------------------------- handoff

def redact(text: str) -> str:
    for pattern, repl in REDACTIONS:
        text = pattern.sub(repl, text)
    return text


def template_text() -> str:
    tpl = SKILL_DIR / "templates" / "CLAUDE-HANDOFF.template.md"
    return tpl.read_text(encoding="utf-8")


def handoff_paths(cfg: dict, project_dir: Path) -> dict:
    return {
        "handoff": project_dir / cfg["handoff_filename"],
        "draft": project_dir / (cfg["handoff_filename"] + ".draft.md"),
        "meta_draft": project_dir / ".claude" / "handoff-meta.draft.json",
        "state": project_dir / cfg["state_filename"],
        "archive": project_dir / cfg["archive_dirname"],
    }


def cmd_handoff_prepare(project_dir: Path, trigger: str, force: bool) -> dict:
    cfg = load_config()
    usage = detect_usage(cfg, project_dir)
    mstate = load_monitor_state(project_dir)
    if mstate["phase"] == "triggered" and not force:
        return {"ok": False, "error": "a handoff for breach %s is already active; "
                "use --force for a fresh manual handoff or run resume first"
                % mstate.get("breach_id")}
    git = git_facts(project_dir)
    p = handoff_paths(cfg, project_dir)
    filled = template_text()
    subs = {
        "{{PROJECT_NAME}}": project_dir.name,
        "{{PROJECT_PATH}}": str(project_dir),
        "{{TIMESTAMP}}": iso(now_ts()),
        "{{BRANCH}}": str(git.get("branch")),
        "{{LAST_COMMIT}}": str(git.get("last_commit")),
        "{{GIT_NOTE}}": git.get("note") or "git repository detected",
        "{{TRIGGER}}": trigger,
        "{{USAGE_SUMMARY}}": describe(usage["monitors"]),
        "{{MODIFIED_FILES}}": "\n".join("- " + f for f in git["modified_files"]) or "- (none)",
    }
    for k, v in subs.items():
        filled = filled.replace(k, v)
    atomic_write_text(p["draft"], filled)
    return {"ok": True, "draft": str(p["draft"]), "meta_draft": str(p["meta_draft"]),
            "finalize_command": "handoff finalize --trigger " + trigger,
            "git": git, "usage": usage,
            "instructions": "Fill every section of the draft (replace _TODO_ lines), "
                            "write the meta draft JSON (completed_tasks, active_task, "
                            "pending_tasks, validation_status, resume_mode), then run "
                            "handoff finalize."}


def cmd_handoff_finalize(project_dir: Path, trigger: str) -> dict:
    cfg = load_config()
    p = handoff_paths(cfg, project_dir)
    if not p["draft"].exists():
        return {"ok": False, "error": "draft not found: %s (run handoff prepare first)"
                % p["draft"]}
    text = p["draft"].read_text(encoding="utf-8")
    missing = [s for s in REQUIRED_SECTIONS if s not in text]
    if missing:
        return {"ok": False, "error": "draft is missing required sections",
                "missing": missing}
    warnings = []
    if "_TODO_" in text:
        warnings.append("draft still contains _TODO_ markers")
    if cfg["redact_sensitive_data"]:
        redacted = redact(text)
        if redacted != text:
            warnings.append("sensitive-looking values were redacted")
        text = redacted

    usage = detect_usage(cfg, project_dir)
    git = git_facts(project_dir)
    mstate = load_monitor_state(project_dir)
    breach_id = "%d-%s" % (int(now_ts()), uuid.uuid4().hex[:8])

    meta = read_json(p["meta_draft"], default=None)
    if not isinstance(meta, dict):
        meta = {}
        warnings.append("meta draft missing/corrupt; task lists recorded as unknown")

    # Promote draft -> real handoff atomically; a bad write can never clobber
    # a valid previous handoff.
    atomic_write_text(p["handoff"], text)
    try:
        p["draft"].unlink()
    except OSError:
        pass

    existing_state = read_json(p["state"], default=None)
    if p["state"].exists() and not isinstance(existing_state, dict):
        quarantine_corrupt(p["state"])

    state_obj = {
        "schema": "usage-limit-handoff/v1",
        "skill_version": VERSION,
        "project_path": str(project_dir),
        "branch": git.get("branch"),
        "last_commit": git.get("last_commit"),
        "trigger_type": trigger,
        "detected_usage": usage,
        "threshold": cfg["handoff_threshold"],
        "timestamp": iso(now_ts()),
        "completed_tasks": meta.get("completed_tasks", "unknown"),
        "active_task": meta.get("active_task", "unknown"),
        "pending_tasks": meta.get("pending_tasks", "unknown"),
        "modified_files": git.get("modified_files", []),
        "validation_status": meta.get("validation_status", "not-provided"),
        "resume_mode": meta.get("resume_mode", "either"),
        "handoff_file": str(p["handoff"]),
        "status": "ready",
        "breach_id": breach_id,
    }
    atomic_write_json(p["state"], state_obj)
    try:
        p["meta_draft"].unlink()
    except OSError:
        pass

    commit_result = {"attempted": False, "reason": "auto_commit disabled"}
    if cfg["auto_commit"]:
        commit_result = auto_commit(project_dir, breach_id)

    mstate.update({"phase": "triggered", "breach_id": breach_id,
                   "trigger_type": trigger, "stop_blocks": 0})
    save_monitor_state(project_dir, mstate)
    return {"ok": True, "handoff_file": str(p["handoff"]), "state_file": str(p["state"]),
            "breach_id": breach_id, "warnings": warnings, "auto_commit": commit_result,
            "resume_instruction": resume_instruction(cfg, project_dir, trigger)}


def resume_instruction(cfg: dict, project_dir: Path, trigger: str) -> dict:
    p = handoff_paths(cfg, project_dir)
    new_convo = (
        "Read %s and %s. Inspect `git status`, `git log --oneline -10`, and the "
        "files listed under 'Read These Files First'. Verify the handoff still "
        "matches the repository (branch, last commit, modified files) and report "
        "any drift before acting. Then continue from the 'Next Action' section. "
        "Do not redo anything under 'Work Completed' or listed in 'Do Not Repeat "
        "Or Change'. Ask me only when a real decision or a missing credential "
        "blocks progress." % (p["handoff"], p["state"]))
    same_convo = (
        "When this session's usage limit has reset (monitoring auto-detects "
        "recovery below %d%%), say: 'resume the handoff' or run /resume-handoff. "
        "The skill will verify repo drift and continue from the recorded next "
        "action without repeating completed work." % cfg["rearm_threshold"])
    return {"new_conversation_prompt": new_convo, "same_conversation": same_convo,
            "trigger_type": trigger}


def cmd_resume_check(project_dir: Path) -> dict:
    cfg = load_config()
    p = handoff_paths(cfg, project_dir)
    state_obj = read_json(p["state"], default=None)
    if not isinstance(state_obj, dict):
        return {"ok": False, "error": "no valid handoff state at %s" % p["state"]}
    git = git_facts(project_dir)
    drift = []
    if git["is_repo"]:
        if state_obj.get("branch") != git.get("branch"):
            drift.append("branch changed: %s -> %s" % (state_obj.get("branch"),
                                                       git.get("branch")))
        if state_obj.get("last_commit") != git.get("last_commit"):
            drift.append("HEAD moved: %s -> %s" % (state_obj.get("last_commit"),
                                                   git.get("last_commit")))
        before = set(state_obj.get("modified_files") or [])
        after = set(git.get("modified_files") or [])
        if before != after:
            drift.append("working-tree changes differ (added: %s; gone: %s)" % (
                sorted(after - before) or "none", sorted(before - after) or "none"))
    usage = detect_usage(cfg, project_dir)
    return {"ok": True, "state": state_obj, "handoff_file": str(p["handoff"]),
            "handoff_exists": p["handoff"].exists(), "git": git, "drift": drift,
            "usage": usage,
            "instructions": "Read the handoff file, verify drift findings above, "
                            "continue from Next Action, then run resume mark."}


def cmd_resume_mark(project_dir: Path) -> dict:
    cfg = load_config()
    p = handoff_paths(cfg, project_dir)
    state_obj = read_json(p["state"], default=None)
    archived = None
    if p["handoff"].exists():
        p["archive"].mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        archived = p["archive"] / ("CLAUDE-HANDOFF-%s.md" % stamp)
        os.replace(str(p["handoff"]), str(archived))
    if isinstance(state_obj, dict):
        state_obj["status"] = "resumed"
        state_obj["resumed_at"] = iso(now_ts())
        if archived:
            state_obj["archived_handoff"] = str(archived)
        atomic_write_json(p["state"], state_obj)
    mstate = load_monitor_state(project_dir)
    mstate.update({"phase": "armed", "breach_id": None, "trigger_type": None,
                   "stop_blocks": 0, "last_warn_ts": 0, "last_warn_pct": 0})
    save_monitor_state(project_dir, mstate)
    return {"ok": True, "archived_handoff": str(archived) if archived else None,
            "monitoring": "re-armed",
            "note": "a fresh breach at the handoff threshold will now generate "
                    "a new handoff"}


# ---------------------------------------------------------------------- hook

CRIT_PROCEDURE = (
    "1) Do NOT start new implementation tasks. 2) Safely finish or pause the "
    "current atomic operation. 3) Run `%(py)s \"%(script)s\" handoff prepare "
    "--trigger %(trigger)s` in the project root, fill every section of the "
    "generated draft and the meta JSON, then run `%(py)s \"%(script)s\" handoff "
    "finalize --trigger %(trigger)s`. 4) Run only quick, safe validation. "
    "5) End your reply with the resume instruction printed by finalize.")


def _crit_text(action: dict, cfg: dict) -> str:
    return ("[usage-limit-handoff] CRITICAL: %s usage at %.1f%% >= handoff "
            "threshold %d%%. Follow the usage-limit-handoff skill NOW: %s" % (
                action["limit"], action["percent"], cfg["handoff_threshold"],
                CRIT_PROCEDURE % {"py": sys.executable, "script": Path(__file__),
                                  "trigger": action["limit"]}))


def cmd_check(event: str) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        payload = {}
    project_dir = Path(payload.get("cwd") or os.getcwd())
    transcript = payload.get("transcript_path")
    transcript = Path(transcript) if transcript else None
    if not monitoring_enabled():
        return 0
    cfg = load_config()
    mstate = load_monitor_state(project_dir)
    now = now_ts()
    # Throttle: reuse cached decision inside the polling interval, except for
    # Stop events (a stop at 95% must never slip through on a stale cache).
    if (event != "stop" and mstate.get("cached_usage")
            and now - mstate.get("last_check", 0) < cfg["polling_interval"]):
        usage = mstate["cached_usage"]
    else:
        usage = detect_usage(cfg, project_dir, transcript=transcript, now=now)
        mstate["cached_usage"] = usage
        mstate["last_check"] = now
    action = evaluate(cfg, usage, mstate, now)

    out = 0
    if action["action"] == "warn" and event == "prompt":
        mstate["last_warn_ts"] = now
        mstate["last_warn_pct"] = action["percent"]
        print("[usage-limit-handoff] WARNING: %s usage at %.1f%% (warning "
              "threshold %d%%). A handoff will be required at %d%%. Prefer "
              "finishing the current atomic task; avoid starting large new "
              "work. Full status: %s" % (
                  action["limit"], action["percent"], cfg["warning_threshold"],
                  cfg["handoff_threshold"], describe(usage["monitors"])))
    elif action["action"] == "critical":
        if event == "prompt":
            print(_crit_text(action, cfg))
        elif event == "stop":
            if payload.get("stop_hook_active"):
                out = 0
            elif mstate.get("stop_blocks", 0) >= cfg["stop_block_limit"]:
                out = 0  # loop guard: never trap a session that cannot comply
            else:
                mstate["stop_blocks"] = mstate.get("stop_blocks", 0) + 1
                print(json.dumps({"decision": "block",
                                  "reason": _crit_text(action, cfg)}))
    elif action["action"] == "resume_ready" and event == "prompt":
        if now - mstate.get("resume_hint_ts", 0) >= cfg["warning_cooldown"]:
            mstate["resume_hint_ts"] = now
            print("[usage-limit-handoff] Usage for '%s' recovered to %.1f%% "
                  "(<= re-arm threshold %d%%) and a completed handoff exists. "
                  "Follow the usage-limit-handoff resume procedure (or "
                  "/resume-handoff): read the handoff, verify repo drift, "
                  "continue from Next Action, then run resume mark to re-arm "
                  "monitoring." % (action["limit"], action["percent"],
                                   cfg["rearm_threshold"]))
    save_monitor_state(project_dir, mstate)
    return out


# ------------------------------------------------------------------- dry run

def _fill_draft_programmatically(draft: Path) -> None:
    text = draft.read_text(encoding="utf-8")
    text = text.replace("_TODO_", "dry-run: exercised by automated flow")
    atomic_write_text(draft, text)
    meta = draft.parent / ".claude" / "handoff-meta.draft.json"
    atomic_write_json(meta, {
        "completed_tasks": ["dry-run step A"], "active_task": "dry-run step B",
        "pending_tasks": ["dry-run step C"], "validation_status": "dry-run only",
        "resume_mode": "either"})


def cmd_dry_run() -> int:
    sandbox = Path(tempfile.mkdtemp(prefix="usage-handoff-dryrun-"))
    os.environ[ENV_HOME] = str(sandbox / "home")
    os.environ[ENV_TRACKER_STATE] = str(sandbox / "tracker-state.json")
    os.environ[ENV_CLAUDE_DIR] = str(sandbox / "claude")
    project = sandbox / "project"
    project.mkdir(parents=True)
    (project / "demo.txt").write_text("dry run\n", encoding="utf-8")
    if _git(project, "init", "-q") is not None:
        _git(project, "add", "-A")
        _git(project, "-c", "user.email=dry@run", "-c", "user.name=dryrun",
             "commit", "-q", "-m", "init")
    cfg = load_config()
    results, sequence = [], [89, 90, 94, 95, 99, 70, 95]

    def step(pct, expect):
        atomic_write_json(simulate_path(), {"enabled": True, "session": pct})
        usage = detect_usage(cfg, project)
        act = evaluate(cfg, usage, load_monitor_state(project))
        ok = act["action"] == expect
        results.append(ok)
        print("  session=%2d%% -> action=%-12s expected=%-12s %s"
              % (pct, act["action"], expect, "PASS" if ok else "FAIL"))
        return act

    print("Dry run in sandbox: %s" % sandbox)
    print("Phase 1: threshold ladder")
    step(89, "none")
    step(90, "warn")
    ms = load_monitor_state(project)
    ms["last_warn_ts"], ms["last_warn_pct"] = now_ts(), 90
    save_monitor_state(project, ms)
    step(94, "warn")           # re-warns because percent rose
    step(95, "critical")

    print("Phase 2: first handoff at 95%")
    prep = cmd_handoff_prepare(project, "session", force=False)
    _fill_draft_programmatically(Path(prep["draft"]))
    fin1 = cmd_handoff_finalize(project, "session")
    ok = fin1["ok"] and Path(fin1["handoff_file"]).exists()
    results.append(ok)
    print("  handoff #1 created: %s (breach %s) %s"
          % (fin1.get("handoff_file"), fin1.get("breach_id"),
             "PASS" if ok else "FAIL"))

    print("Phase 3: 99% after handoff -> quiet (no duplicate handoff)")
    step(99, "quiet")

    print("Phase 4: reset to 70% -> resume ready, then resume + re-arm")
    step(70, "resume_ready")
    res = cmd_resume_mark(project)
    ok = res["ok"] and res["archived_handoff"]
    results.append(bool(ok))
    print("  resumed; handoff archived to %s %s"
          % (res.get("archived_handoff"), "PASS" if ok else "FAIL"))

    print("Phase 5: second breach at 95% -> fresh handoff")
    step(95, "critical")
    prep2 = cmd_handoff_prepare(project, "session", force=False)
    _fill_draft_programmatically(Path(prep2["draft"]))
    fin2 = cmd_handoff_finalize(project, "session")
    state_obj = read_json(project / cfg["state_filename"])
    ok = (fin2["ok"] and fin2["breach_id"] != fin1["breach_id"]
          and isinstance(state_obj, dict) and state_obj["status"] == "ready"
          and state_obj["breach_id"] == fin2["breach_id"])
    results.append(ok)
    print("  handoff #2 fresh and valid (breach %s != %s) %s"
          % (fin2.get("breach_id"), fin1.get("breach_id"),
             "PASS" if ok else "FAIL"))

    print("DRY RUN %s (%d/%d checks passed). Sandbox kept for inspection: %s"
          % ("PASSED" if all(results) else "FAILED",
             sum(results), len(results), sandbox))
    return 0 if all(results) else 1


# --------------------------------------------------------------------- status

def cmd_status(project_dir: Path, as_json: bool) -> int:
    cfg = load_config()
    usage = detect_usage(cfg, project_dir)
    mstate = load_monitor_state(project_dir)
    action = evaluate(cfg, usage, mstate)
    p = handoff_paths(cfg, project_dir)
    out = {"version": VERSION, "project": str(project_dir),
           "monitoring_enabled": monitoring_enabled(),
           "phase": mstate["phase"], "breach_id": mstate.get("breach_id"),
           "thresholds": {"warning": cfg["warning_threshold"],
                          "handoff": cfg["handoff_threshold"],
                          "rearm": cfg["rearm_threshold"]},
           "usage": usage, "current_action": action,
           "handoff_file_exists": p["handoff"].exists(),
           "state_file_exists": p["state"].exists(),
           "config_path": str(config_path())}
    if as_json:
        print(json.dumps(out, indent=2, ensure_ascii=True))
    else:
        print("usage-limit-handoff v%s  monitoring=%s  phase=%s" % (
            VERSION, "on" if out["monitoring_enabled"] else "off", mstate["phase"]))
        print("  " + describe(usage["monitors"]))
        print("  thresholds: warn %d%% / handoff %d%% / re-arm %d%%" % (
            cfg["warning_threshold"], cfg["handoff_threshold"], cfg["rearm_threshold"]))
        print("  current action: %s" % action["action"])
    return 0


# ----------------------------------------------------------------------- main

def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="usage_monitor")
    ap.add_argument("--project", default=None, help="project root (default: cwd)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    st = sub.add_parser("status")
    st.add_argument("--json", action="store_true")
    ck = sub.add_parser("check")
    ck.add_argument("--event", choices=["prompt", "stop"], required=True)
    ho = sub.add_parser("handoff")
    ho.add_argument("phase", choices=["prepare", "finalize"])
    ho.add_argument("--trigger", default="manual",
                    choices=["session", "weekly", "context", "manual"])
    ho.add_argument("--force", action="store_true")
    rs = sub.add_parser("resume")
    rs.add_argument("phase", choices=["check", "mark"])
    mo = sub.add_parser("monitor")
    mo.add_argument("state", choices=["on", "off"])
    si = sub.add_parser("simulate")
    si.add_argument("phase", choices=["set", "clear"])
    si.add_argument("--session", type=float)
    si.add_argument("--weekly", type=float)
    si.add_argument("--context", type=float)
    sub.add_parser("dry-run")
    args = ap.parse_args(argv)
    project = Path(args.project) if args.project else Path(os.getcwd())

    if args.cmd == "status":
        return cmd_status(project, args.json)
    if args.cmd == "check":
        try:
            return cmd_check(args.event)
        except Exception:
            return 0  # a monitoring bug must never break a session
    if args.cmd == "handoff":
        fn = cmd_handoff_prepare if args.phase == "prepare" else \
            (lambda pr, tr, force: cmd_handoff_finalize(pr, tr))
        res = fn(project, args.trigger, getattr(args, "force", False))
        print(json.dumps(res, indent=2, ensure_ascii=True))
        return 0 if res.get("ok") else 1
    if args.cmd == "resume":
        res = cmd_resume_check(project) if args.phase == "check" \
            else cmd_resume_mark(project)
        print(json.dumps(res, indent=2, ensure_ascii=True))
        return 0 if res.get("ok") else 1
    if args.cmd == "monitor":
        set_monitoring(args.state == "on")
        print("monitoring %s" % args.state)
        return 0
    if args.cmd == "simulate":
        if args.phase == "clear":
            atomic_write_json(simulate_path(), {"enabled": False})
            print("simulation cleared")
        else:
            atomic_write_json(simulate_path(), {
                "enabled": True, "session": args.session,
                "weekly": args.weekly, "context": args.context})
            print("simulation set: session=%s weekly=%s context=%s"
                  % (args.session, args.weekly, args.context))
        return 0
    if args.cmd == "dry-run":
        return cmd_dry_run()
    return 1


if __name__ == "__main__":
    sys.exit(main())
