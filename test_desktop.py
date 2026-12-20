"""Synthetic Desktop terminal registry and Linux process fixtures."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foremen_telegram as relay
import routing as r
import select_foreman as selector


class Desktop(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = "12345678-1234-1234-1234-123456789abc"
        self.config = dict(provider="claude", session=self.session, pane="t42", identity="a"*64, lines=4)
        self.record = self.home / ".claude/sessions/43.json"
        self.record.parent.mkdir(parents=True, mode=0o700)
        self.record.parent.parent.chmod(0o755)
        self.record.write_text(json.dumps(dict(sessionId=self.session, pid=43, procStart="5")))
        self.record.chmod(0o664)
        self.agent = dict(address="t43", pid=41, created_ms=10, state="live", reported=True,
                          status=dict(app="claude-code", state="done"), argv=["bash"],
                          foreground=dict(name="claude", pid=43))
        self.viewer = dict(self.agent, address="t44", argv=["hc", "attach", "t43"],
                           foreground=dict(name="hc", pid=55))
        self.registry = [self.viewer, self.agent]
        self.screen = "❯ \n" + "─"*50 + "\nmodel\nmode"
        self.sent = []
        self.enterContext(patch.dict(os.environ, dict(
            HC_TERMINAL_ID="t43", CLAUDE_CODE_SESSION_ID=self.session), clear=True))
        self.enterContext(patch.object(r, "HOME", self.home))
        self.enterContext(patch.object(r, "hc", side_effect=self.hc))
        self.enterContext(patch.object(r, "services", return_value={"test": (1, "boot")}))
        self.enterContext(patch.object(r, "selection", return_value=self.config))
        self.enterContext(patch.object(relay, "selection", return_value=self.config))
        self.enterContext(patch.object(r, "terminal_process", return_value=(43, "1")))
        self.enterContext(patch.object(r, "process_identity", return_value=[43, "5", 43, "boot"]))
        self.enterContext(patch.object(r, "process_started", return_value=1))
        self.parent = self.enterContext(patch.object(r, "ancestor", return_value=True))
        self.config["footer"] = r.footer_digest("t43", 4)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        relay.setup(self.db)

    def hc(self, op, *args, **kw):
        if op == "ls":
            return dict(terminals=[dict(address=t["address"], state=t["state"],
                                        agent=t["status"]["app"]) for t in self.registry])
        if op == "get":
            return next(t for t in self.registry if t["address"] == args[0])
        if op == "read":
            self.assertEqual(args, ("t43", "--lines", "0"))
            return dict(text=self.screen, complete=True, how="screen")
        self.assertEqual(op, "send")
        self.sent.append(args)
        return {"started": True}

    def test_tab_and_direct_launch_ignore_viewer(self):
        self.assertEqual(selector.candidate("claude")["pane"], "t43")
        self.assertEqual(r.caller_key(), r.session_key(self.config))
        self.agent.update(pid=43, argv=["claude"], foreground=None)
        self.assertEqual(r.route()[1], "t43")
        self.registry = [self.viewer]
        with self.assertRaises(ValueError):
            r.route()

    def test_reconnect_new_address_and_generation(self):
        old = r.route()
        self.registry = []
        with patch.object(relay.time, "sleep"):
            self.assertIsNone(relay.snapshot())
        self.agent.update(address="t45", created_ms=55)
        self.registry = [self.agent]
        new = r.route()
        self.assertEqual(new[0], old[0])
        self.assertEqual(new[1], "t45")
        self.assertNotEqual(old[2], new[2])
        with self.assertRaises(ValueError):
            r.caller_key()
        with patch.dict(os.environ, HC_TERMINAL_ID="t45"):
            self.assertEqual(r.caller_key(), old[0])

    def test_untrusted_record_and_duplicate_terminal(self):
        self.record.parent.chmod(0o755)
        with self.assertRaises(ValueError):
            r.route()
        self.record.parent.chmod(0o700)
        self.registry.append(dict(self.agent, address="t46"))
        with self.assertRaises(ValueError):
            r.route()
        self.registry.pop()
        self.parent.return_value = False
        with self.assertRaises(ValueError):
            r.caller_key()
        self.record.write_text(json.dumps(dict(sessionId="other")))
        with self.assertRaises(ValueError):
            r.route()

    def test_dispatch_and_reply_only_once(self):
        thread, _, stamp, _ = r.route()
        relay.heartbeat(self.db, stamp)
        relay.enqueue(self.db, "hello", stamp)
        empty = self.screen
        self.screen = "draft" + empty
        relay.dispatch_pending(self.db, stamp)
        self.assertFalse(self.sent)
        self.screen = empty.replace("─"*50, "─"*75)
        relay.dispatch_pending(self.db, stamp)
        relay.dispatch_pending(self.db, stamp)
        self.assertEqual(self.sent, [("t43", "--", relay.PREFIX+"hello")])
        job = relay.claim(self.db, r.caller_key(), "hello")
        relay.reply(self.db, thread, job["id"], "ready")
        relay.notify(self.db, thread, "test")
        self.assertEqual(self.db.execute("select count(*) from outgoing").fetchone()[0], 2)

    def working(self):
        self.agent["status"]["state"] = "working"
        self.screen += " · esc to interrupt"
        thread, _, stamp, _ = r.route()
        relay.heartbeat(self.db, stamp)
        return thread, stamp

    def test_desktop_receipt_after_guarded_submission(self):
        _, stamp = self.working()
        with patch.object(relay, "send") as ack:
            relay.handle(self.db, {}, "hello", stamp)
            self.assertEqual(self.sent, [("--if", "working", "t43", "--", relay.PREFIX + "hello")])
            ack.assert_called_once_with({}, "Steering request submitted to Claude Foreman.")
            relay.dispatch_pending(self.db, stamp)
            self.assertEqual(len(self.sent), 1)

    def test_working_text_repeat_and_multiline(self):
        thread, stamp = self.working()
        for question in ("hello", "hello", "two\nlines", "two ↵ lines"):
            relay.enqueue(self.db, question, stamp)
            relay.dispatch_pending(self.db, stamp)
            relay.dispatch_pending(self.db, stamp)
            args, = self.sent
            self.sent.clear()
            self.assertEqual(args[:-1], ("--if", "working", "t43", "--"))
            display = args[-1].removeprefix(relay.PREFIX)
            job = relay.claim(self.db, thread, display)
            self.assertEqual(job["message"], question)
            tag = "[request " + job["id"] + "]"
            if "\n" in question:
                self.assertEqual(display, "two ↵ lines")
            elif question == "two ↵ lines":
                self.assertEqual(display, tag + " two ↵ lines")
            elif getattr(self, "repeated", False):
                self.assertEqual(display, tag + " hello")
            else:
                self.assertEqual(display, "hello")
                self.repeated = True
            with self.assertRaises(ValueError):
                relay.claim(self.db, thread, display)

    def test_steer_draft_dialog_and_transition(self):
        thread, stamp = self.working()
        clean = self.screen
        relay.enqueue(self.db, "hello", stamp)
        for state, screen in (("working", "draft" + clean), ("working", clean + "?"),
                              ("blocked", clean), ("working", clean.split(" ·")[0])):
            self.agent["status"]["state"] = state
            self.screen = screen
            relay.dispatch_pending(self.db, stamp)
            self.assertFalse(self.sent)
        self.screen = clean
        with patch.object(relay, "verify_steer", side_effect=[None, ValueError()]):
            relay.dispatch_pending(self.db, stamp)
        self.assertFalse(self.sent)
        self.agent["status"]["state"] = "idle"
        self.screen = clean.split(" ·")[0]
        relay.dispatch_pending(self.db, stamp)
        self.assertEqual(self.sent, [("--if", "idle", "t43", "--", relay.PREFIX+"hello")])

    def test_draft_during_last_route_check(self):
        _, stamp = self.working()
        relay.enqueue(self.db, "hello", stamp)
        calls = 0
        def observe(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                self.screen = "draft " + self.screen
            return r.route(**kwargs)
        with patch.object(relay, "route", side_effect=observe):
            relay.dispatch_pending(self.db, stamp)
        self.assertEqual(calls, 3)
        self.assertFalse(self.sent)
        self.assertEqual(self.db.execute("select sent from deferred").fetchone(), (0,))

    def test_steer_timeout_never_resubmits(self):
        thread, stamp = self.working()
        relay.enqueue(self.db, "hello", stamp)
        def uncertain(op, *args, **kwargs):
            result = self.hc(op, *args, **kwargs)
            if op == "send":
                raise TimeoutError()
            return result
        with patch.object(r, "hc", side_effect=uncertain):
            relay.dispatch_pending(self.db, stamp)
            relay.dispatch_pending(self.db, stamp)
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(ValueError):
            relay.claim(self.db, thread, "hello")

    def test_working_monitor_waits(self):
        thread, stamp = self.working()
        with self.db:
            self.db.execute("insert into monitor_queue values(?,?,?,0)", (thread, "2-4", stamp))
        relay.dispatch_pending(self.db, stamp)
        self.assertFalse(self.sent)

    def test_monitor_delivery_and_ack(self):
        thread, _, stamp, _ = r.route()
        relay.heartbeat(self.db, stamp)
        with self.db:
            self.db.execute("insert into monitor_queue values(?,?,?,0)", (thread, "2-4", stamp))
        relay.dispatch_pending(self.db, stamp)
        self.assertEqual(self.sent, [("t43", "--", "Inbox monitor: review lines 2-4")])
        with patch.object(relay, "acknowledged", return_value=4):
            relay.handled(self.db, r.caller_key(), "4")
        self.assertFalse(self.db.execute("select 1 from monitor_queue").fetchone())

    def test_replacement_after_footer_does_not_receive_text(self):
        thread, pane, stamp, _ = r.route()
        relay.verified_pane(thread, stamp)
        self.agent["created_ms"] += 1
        with self.assertRaises(ValueError):
            relay.desktop_submit(thread, pane, stamp, relay.PREFIX + "private")
        self.assertFalse(self.sent)

    def test_two_gemini_sessions(self):
        config = dict(self.config, provider="gemini")
        self.agent["status"]["app"] = "agy"
        self.registry = [dict(self.agent, address="t47"), self.agent]
        with patch.object(r, "resumed_conversation", side_effect=[
            b"22222222-2222-2222-2222-222222222222", self.session.encode(), self.session.encode()
        ]):
            self.assertEqual(r.desktop_observation(config)[0], "t43")
        with patch.object(r, "resumed_conversation", return_value=self.session.encode()):
            with self.assertRaises(ValueError):
                r.desktop_observation(config)

    def test_agent_changed_during_verification(self):
        with patch.object(r, "desktop_observation", side_effect=[
            ("t43", "first", 43, "idle"), ("t43", "second", 44, "idle")
        ]), self.assertRaises(ValueError):
            r.route()


class Terminal(unittest.TestCase):
    def test_controlling_tty(self):
        def stat(session, tty, group):
            return f"7 (agent) S 1 {group} {session} {tty} 9 " + "0 "*14
        with patch.object(r, "owned"), patch.object(Path, "read_text") as read:
            term = dict(pid=7, foreground=dict(pid=9))
            root = stat(7, 11, 7)
            read.side_effect = [root, stat(7, 11, 9)]
            self.assertEqual(r.terminal_process(term)[0], 9)
            for wrong in (stat(7, 11, 8), stat(7, 12, 9), stat(8, 11, 9)):
                read.side_effect = [root, wrong]
                with self.assertRaises(ValueError):
                    r.terminal_process(term)

    def test_hc_uses_local_scope_without_sender(self):
        with patch.object(r.subprocess, "check_output", return_value=b"{}") as run:
            r.hc("send", "t43", "--", "question")
            self.assertEqual(run.call_args.args[0][1:], ["send", "--json", "t43", "--", "question"])
            self.assertEqual(set(run.call_args.kwargs["env"]), {"HOME", "PATH"})
