"""Tests for the Usage Limit Handoff Manager engine.

Covers the spec's required matrix: threshold crossings (89/90/94/95/99),
handoff creation, re-arm at 70, a second 95 breach producing a fresh valid
handoff, corrupted state recovery, missing git repositories, atomic-write
safety, redaction, context measurement, and stale-tracker exclusion.

Everything runs in per-test sandboxes via env overrides; no real state,
no network, no user data.
"""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import usage_monitor as um  # noqa: E402


def write_tracker(path: Path, session=None, weekly=None, age_seconds=0):
    fetched = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
    limits = []
    if session is not None:
        limits.append({"kind": "session", "percent": session,
                       "resets_at": "2026-01-01T00:00:00+00:00"})
    if weekly is not None:
        limits.append({"kind": "weekly_all", "percent": weekly,
                       "resets_at": "2026-01-07T00:00:00+00:00"})
    um.atomic_write_json(path, {"fetched_at": fetched.isoformat(),
                                "stale": False, "limits": limits})


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ulh-test-"))
        os.environ[um.ENV_HOME] = str(self.tmp / "home")
        os.environ[um.ENV_TRACKER_STATE] = str(self.tmp / "tracker.json")
        os.environ[um.ENV_CLAUDE_DIR] = str(self.tmp / "claude")
        self.project = self.tmp / "project"
        self.project.mkdir(parents=True)
        self.cfg = um.load_config()

    def tearDown(self):
        for var in (um.ENV_HOME, um.ENV_TRACKER_STATE, um.ENV_CLAUDE_DIR):
            os.environ.pop(var, None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers ---------------------------------------------------------------
    def sim(self, session=None, weekly=None, context=None):
        um.atomic_write_json(um.simulate_path(), {
            "enabled": True, "session": session, "weekly": weekly,
            "context": context})

    def action(self):
        usage = um.detect_usage(self.cfg, self.project)
        return um.evaluate(self.cfg, usage, um.load_monitor_state(self.project))

    def make_handoff(self, trigger="session"):
        prep = um.cmd_handoff_prepare(self.project, trigger, force=False)
        self.assertTrue(prep["ok"], prep)
        um._fill_draft_programmatically(Path(prep["draft"]))
        fin = um.cmd_handoff_finalize(self.project, trigger)
        self.assertTrue(fin["ok"], fin)
        return fin


class TestThresholds(Sandbox):
    def test_ladder_89_90_94_95_99(self):
        self.sim(session=89)
        self.assertEqual(self.action()["action"], "none")

        self.sim(session=90)
        act = self.action()
        self.assertEqual((act["action"], act["limit"]), ("warn", "session"))

        ms = um.load_monitor_state(self.project)
        ms["last_warn_ts"], ms["last_warn_pct"] = um.now_ts(), 90
        um.save_monitor_state(self.project, ms)

        self.sim(session=94)  # rose >=1 point -> re-warn despite cooldown
        self.assertEqual(self.action()["action"], "warn")

        self.sim(session=95)
        self.assertEqual(self.action()["action"], "critical")

        self.make_handoff()
        self.sim(session=99)  # already handed off -> no duplicate handoff
        self.assertEqual(self.action()["action"], "quiet")

    def test_thresholds_configurable(self):
        um.atomic_write_json(um.config_path(),
                             {"warning_threshold": 50, "handoff_threshold": 60})
        self.cfg = um.load_config()
        self.sim(session=55)
        self.assertEqual(self.action()["action"], "warn")
        self.sim(session=60)
        self.assertEqual(self.action()["action"], "critical")

    def test_exact_tracker_readings_drive_decisions(self):
        write_tracker(Path(os.environ[um.ENV_TRACKER_STATE]), session=96)
        usage = um.detect_usage(self.cfg, self.project)
        m = usage["monitors"]["session"]
        self.assertEqual((m["confidence"], m["percent"]), ("exact", 96.0))
        self.assertEqual(self.action()["action"], "critical")

    def test_stale_tracker_excluded_from_decisions(self):
        write_tracker(Path(os.environ[um.ENV_TRACKER_STATE]),
                      session=96, age_seconds=7200)
        usage = um.detect_usage(self.cfg, self.project)
        m = usage["monitors"]["session"]
        self.assertEqual(m["source"], "transcript-estimate")
        self.assertIsNone(m["percent"])  # no budget calibrated -> no percent
        self.assertEqual(self.action()["action"], "none")


class TestHandoffCycle(Sandbox):
    def test_full_cycle_rearm_and_second_breach(self):
        self.sim(session=95)
        self.assertEqual(self.action()["action"], "critical")
        fin1 = self.make_handoff()

        p = um.handoff_paths(self.cfg, self.project)
        state1 = json.loads(p["state"].read_text(encoding="utf-8"))
        for field in ("project_path", "branch", "last_commit", "trigger_type",
                      "detected_usage", "threshold", "timestamp",
                      "completed_tasks", "active_task", "pending_tasks",
                      "modified_files", "validation_status", "resume_mode",
                      "handoff_file", "status", "breach_id"):
            self.assertIn(field, state1)
        self.assertEqual(state1["status"], "ready")
        self.assertTrue(p["handoff"].exists())
        self.assertFalse(p["draft"].exists())

        self.sim(session=99)
        self.assertEqual(self.action()["action"], "quiet")

        self.sim(session=70)
        self.assertEqual(self.action()["action"], "resume_ready")

        res = um.cmd_resume_mark(self.project)
        self.assertTrue(res["ok"])
        self.assertTrue(Path(res["archived_handoff"]).exists())
        self.assertFalse(p["handoff"].exists())
        self.assertEqual(um.load_monitor_state(self.project)["phase"], "armed")
        state_resumed = json.loads(p["state"].read_text(encoding="utf-8"))
        self.assertEqual(state_resumed["status"], "resumed")

        self.sim(session=95)  # second breach after re-arm
        self.assertEqual(self.action()["action"], "critical")
        fin2 = self.make_handoff()
        self.assertNotEqual(fin1["breach_id"], fin2["breach_id"])
        state2 = json.loads(p["state"].read_text(encoding="utf-8"))
        self.assertEqual(state2["status"], "ready")
        self.assertEqual(state2["breach_id"], fin2["breach_id"])
        self.assertTrue(p["handoff"].exists())

    def test_prepare_blocked_while_triggered_unless_forced(self):
        self.sim(session=95)
        self.make_handoff()
        again = um.cmd_handoff_prepare(self.project, "manual", force=False)
        self.assertFalse(again["ok"])
        forced = um.cmd_handoff_prepare(self.project, "manual", force=True)
        self.assertTrue(forced["ok"])

    def test_finalize_rejects_incomplete_draft(self):
        prep = um.cmd_handoff_prepare(self.project, "manual", force=False)
        draft = Path(prep["draft"])
        draft.write_text("# CLAUDE-HANDOFF\n\n## Objective\nonly this\n",
                         encoding="utf-8")
        fin = um.cmd_handoff_finalize(self.project, "manual")
        self.assertFalse(fin["ok"])
        self.assertTrue(fin["missing"])

    def test_missing_git_repo(self):
        git = um.git_facts(self.project)
        self.assertFalse(git["is_repo"])
        self.assertEqual(git["note"], "not a git repository")
        fin = self.make_handoff(trigger="manual")
        state = json.loads((self.project / ".claude" / "handoff-state.json")
                           .read_text(encoding="utf-8"))
        self.assertIsNone(state["branch"])
        self.assertIsNone(state["last_commit"])
        self.assertTrue(Path(fin["handoff_file"]).exists())


class TestRobustness(Sandbox):
    def test_corrupted_monitor_state_recovers(self):
        path = um.monitor_state_path(self.project)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json!!", encoding="utf-8")
        st = um.load_monitor_state(self.project)
        self.assertEqual(st["phase"], "armed")
        self.assertTrue(list(path.parent.glob(path.name + ".corrupt-*")))

    def test_corrupted_handoff_state_quarantined_on_finalize(self):
        p = um.handoff_paths(self.cfg, self.project)
        p["state"].parent.mkdir(parents=True, exist_ok=True)
        p["state"].write_text("garbage", encoding="utf-8")
        self.make_handoff(trigger="manual")
        fresh = json.loads(p["state"].read_text(encoding="utf-8"))
        self.assertEqual(fresh["status"], "ready")
        self.assertTrue(list(p["state"].parent.glob(
            p["state"].name + ".corrupt-*")))

    def test_atomic_write_failure_preserves_original(self):
        target = self.tmp / "important.json"
        um.atomic_write_json(target, {"valid": True})
        with self.assertRaises(TypeError):
            um.atomic_write_json(target, {"bad": {1, 2, 3}})  # unserializable
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                         {"valid": True})
        leftovers = [f for f in target.parent.iterdir()
                     if f.name.startswith("important.json.tmp")]
        self.assertEqual(leftovers, [])

    def test_redaction(self):
        text = ("key sk-ant-abc123def456ghi789 and password = hunter2secret\n"
                "Bearer abcdefghij1234567890xyz and AKIAIOSFODNN7EXAMPLE\n")
        out = um.redact(text)
        self.assertNotIn("sk-ant-abc123def456ghi789", out)
        self.assertNotIn("hunter2secret", out)
        self.assertNotIn("abcdefghij1234567890xyz", out)
        self.assertNotIn("AKIAIOSFODNN7EXAMPLE", out)
        self.assertIn("[REDACTED", out)


class TestContextMeasurement(Sandbox):
    def _write_transcript(self, lines):
        d = Path(os.environ[um.ENV_CLAUDE_DIR]) / "projects" / \
            um.project_key(self.project)
        d.mkdir(parents=True)
        f = d / "session.jsonl"
        f.write_text("\n".join(json.dumps(x) for x in lines) + "\n",
                     encoding="utf-8")
        return f

    def test_context_tokens_and_percent(self):
        self._write_transcript([
            {"type": "assistant", "message": {"model": "claude-sonnet-5",
             "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 2000,
                       "cache_read_input_tokens": 3000, "output_tokens": 500}}},
            {"type": "assistant", "isSidechain": True,  # subagent: ignored
             "message": {"usage": {"input_tokens": 999999,
                                   "cache_read_input_tokens": 0,
                                   "cache_creation_input_tokens": 0,
                                   "output_tokens": 1}}},
        ])
        usage = um.detect_usage(self.cfg, self.project)
        m = usage["monitors"]["context"]
        self.assertEqual(m["tokens"], 6500)
        self.assertEqual(m["window"], 200000)
        self.assertAlmostEqual(m["percent"], 3.2, places=1)
        self.assertEqual(m["confidence"], "measured")

    def test_window_auto_bumps_to_1m(self):
        self._write_transcript([
            {"type": "assistant", "message": {"model": "claude-fable-5",
             "usage": {"input_tokens": 2, "cache_creation_input_tokens": 4097,
                       "cache_read_input_tokens": 702976,
                       "output_tokens": 152}}},
        ])
        m = um.detect_usage(self.cfg, self.project)["monitors"]["context"]
        self.assertEqual(m["window"], 1000000)
        self.assertIn("inferred", m["confidence"])
        self.assertAlmostEqual(m["percent"], 70.7, places=1)

    def test_no_transcript_is_unknown_not_invented(self):
        m = um.detect_usage(self.cfg, self.project)["monitors"]["context"]
        self.assertIsNone(m["percent"])
        self.assertEqual(m["confidence"], "unknown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
