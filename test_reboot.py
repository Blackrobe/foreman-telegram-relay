"""Offline reboot tests. No live sessions or Telegram calls."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foremen_telegram as relay
import routing as r


class Reboot(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(r, "HOME", home))
        self.config = dict(
            provider="claude", pane="w1:p1", session="12345678-1234-1234-1234-123456789abc",
            identity="a" * 64, footer="b" * 64, lines=3,
        )
        self.pane = "w2:p2"
        self.record = home / ".claude/sessions/42.json"
        self.record.parent.mkdir(parents=True)
        self.started = self.enterContext(patch.object(r, "process_started", return_value=100))
        self.meta = dict(pid=42, sessionId=self.config["session"], procStart="77")
        self.record.write_text(json.dumps(self.meta))
        self.record.chmod(0o600)
        self.agent = dict(
            agent="claude", pane_id=self.pane, terminal_id="term", agent_status="idle",
            agent_session=dict(agent="claude", value=self.config["session"]), interactive_ready=True,
        )
        self.agents = [self.agent]
        self.proc = [42, "77", 42, "boot-a"]
        self.enterContext(patch.object(r, "process_identity", return_value=self.proc))
        self.enterContext(patch.object(r, "services", return_value={"test": (1, "invocation")}))
        self.enterContext(patch.object(r, "selection", return_value=self.config))
        self.enterContext(patch.object(relay, "selection", return_value=self.config))
        self.enterContext(patch.object(r, "herdr", side_effect=self.herdr))
        self.enterContext(patch.object(relay, "herdr", side_effect=self.herdr))
        self.enterContext(patch.object(relay, "footer_digest", return_value=self.config["footer"]))
        self.parent = self.enterContext(patch.object(r, "ancestor", return_value=True))
        self.enterContext(patch.dict(
            os.environ, HERDR_ENV="1", HERDR_PANE_ID=self.pane,
            CLAUDE_CODE_SESSION_ID=self.config["session"],
        ))
        owned = r.owned
        self.enterContext(patch.object(
            r, "owned", side_effect=lambda p, k: Mock(st_ino=7) if p.name == "herdr.sock" else owned(p, k)
        ))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        relay.setup(self.db)

    def herdr(self, *args):
        if args == ("agent", "list"):
            return dict(agents=self.agents)
        if args == ("agent", "get", self.pane):
            return dict(agent=self.agent)
        self.assertEqual(args, ("pane", "process-info", "--pane", self.pane))
        return dict(process_info=dict(
            pane_id=self.pane, foreground_process_group_id=42,
            foreground_processes=[dict(pid=42, name="claude")],
        ))

    def test_boot_and_clock_reset(self):
        os.utime(self.record, (101, 101))
        thread, _, old, _ = r.route()
        with patch.object(relay.time, "clock_gettime", return_value=9000):
            relay.heartbeat(self.db, old)
        self.proc[-1] = "boot-b"
        with patch.object(relay.time, "clock_gettime", return_value=2):
            self.started.return_value = 200
            with self.assertRaises(ValueError):
                r.route()
            with self.assertRaises(ValueError):
                r.caller_key()
            self.record.write_text(json.dumps(self.meta))
            new = r.route()
            self.assertEqual(new[0], thread)
            self.assertNotEqual(new[2], old)
            for stamp in (old, new[2]):
                with self.assertRaises(ValueError):
                    relay.live(self.db, stamp)
            relay.heartbeat(self.db, new[2])
            relay.live(self.db, new[2])

    def test_service_before_herdr_and_moved_pane(self):
        self.agents.clear()
        with patch.object(relay.time, "sleep"):
            self.assertIsNone(relay.snapshot())
        self.agents.append(self.agent)
        stamp = relay.snapshot()
        self.assertIsNotNone(stamp)
        relay.heartbeat(self.db, stamp)
        with patch.object(relay, "native_submit") as submit:
            relay.enqueue(self.db, "hello", stamp)
            relay.dispatch_pending(self.db, stamp)
            submit.assert_called_once_with(self.pane, relay.PREFIX + "hello")
        thread = r.caller_key()
        job = relay.claim(self.db, thread, "hello")
        relay.reply(self.db, thread, job["id"], "ready")
        self.assertEqual(self.config["pane"], "w1:p1")

    def test_reject_stale_registration_and_wrong_process(self):
        self.agents.append(dict(self.agent, pane_id="w3:p3"))
        with self.assertRaises(ValueError):
            r.route()
        self.agents.pop()
        for change in (dict(procStart="76"), dict(pid=41), dict(sessionId="other")):
            self.record.write_text(json.dumps(dict(self.meta, **change)))
            with self.assertRaises(ValueError):
                r.caller_key()

    def test_different_session_cannot_answer_even_with_copied_environment(self):
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="other"), self.assertRaises(ValueError):
            r.caller_key()
        self.parent.return_value = False
        with self.assertRaises(ValueError):
            r.caller_key()
        self.parent.assert_called_with(42)

    def test_busy_transition_refuses_verification(self):
        with patch.object(r, "native_identity", side_effect=[
            ("pin", 42, "idle"), ("pin", 42, "working"),
        ]), self.assertRaises(ValueError):
            r.route()

    def test_gpt_rejects_copied_thread_id(self):
        self.config["provider"] = "gpt"
        self.parent.return_value = False
        with patch.dict(os.environ, CODEX_THREAD_ID=self.config["session"]), patch.object(
            r, "writer", return_value=(42, "77", 42)
        ), self.assertRaises(ValueError):
            r.caller_key()
        self.parent.assert_called_with(42)

    def test_gemini_requires_explicit_resume_after_replacement(self):
        config = dict(self.config, provider="gemini")
        with patch.object(Path, "read_bytes") as read:
            read.return_value = b"agy\0--no-server\0--continue\0"
            with self.assertRaises(ValueError):
                r.process_session(config, "changed", 42)
            read.return_value = b"agy\0--no-server\0--resume\0" + config["session"].encode() + b"\0"
            r.process_session(config, "changed", 42)

    def test_footer_usage_change_keeps_draft_guard(self):
        with patch.object(r.subprocess, "check_output") as read:
            read.return_value = "prompt\nrule\n| ctx 2% | 5h 3% | 7d 4%"
            old = r.footer_digest(self.pane, 3)
            read.return_value = read.return_value.replace("2%", "10%")
            self.assertEqual(old, r.footer_digest(self.pane, 3))
            read.return_value = "draft " + read.return_value
            self.assertNotEqual(old, r.footer_digest(self.pane, 3))
