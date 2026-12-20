"""Isolated provider checks. No Telegram, desktop, worker or live state."""

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foremen_telegram as relay
import routing as r
import select_foreman as switch

REAL_RUN = subprocess.run
REAL_NATIVE = r.native_identity
SESSION = "11111111-2222-3333-4444-555555555555"
PANE = "w9:pZ"


class Providers(unittest.TestCase):
    def setUp(self):
        mail = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(relay, "MAIL", mail))
        self.config = dict(
            provider="gemini",
            session=SESSION,
            identity="a" * 64,
            pane=PANE,
            lines=3,
            footer="b" * 64,
        )
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        relay.setup(self.db)
        relay.heartbeat(self.db, "live")
        self.state = "idle"
        self.enterContext(
            patch.dict(
                os.environ,
                HERDR_ENV="1",
                HERDR_PANE_ID=PANE,
                ANTIGRAVITY_CONVERSATION_ID=SESSION,
                ANTIGRAVITY_ROOT_CONVERSATION_ID=SESSION,
                CLAUDE_CODE_SESSION_ID=SESSION,
            )
        )
        self.enterContext(patch.object(relay, "SKILL", Path(__file__)))
        self.enterContext(patch.object(relay, "selection", return_value=self.config))
        self.enterContext(patch.object(r, "selection", return_value=self.config))
        self.identity = self.enterContext(
            patch.object(r, "native_identity", return_value=("a" * 64, 32, "idle"))
        )
        self.enterContext(patch.object(r, "registered_pane", return_value=PANE))
        self.enterContext(patch.object(r, "process_session"))
        self.parent = self.enterContext(patch.object(r, "ancestor", return_value=True))
        self.route = self.enterContext(
            patch.object(
                relay,
                "route",
                side_effect=lambda **kw: (r.session_key(self.config), PANE, "live", self.state),
            )
        )
        self.footer = self.enterContext(patch.object(relay, "footer_digest", return_value="b" * 64))
        self.enterContext(
            patch.object(
                relay,
                "herdr",
                side_effect=lambda *_: dict(
                    agent=dict(
                        pane_id=PANE,
                        agent=r.PROVIDERS[self.config["provider"]][0],
                        agent_status=self.state,
                        agent_session=dict(
                            agent=r.PROVIDERS[self.config["provider"]][0], value=SESSION
                        ),
                        interactive_ready=True,
                    )
                ),
            )
        )
        self.send = self.enterContext(patch.object(relay, "send"))
        self.run = self.enterContext(patch.object(relay.subprocess, "run"))
        self.queue = self.enterContext(patch.object(relay, "local_queue"))

    def test_notify_long_unicode_transient_route(self):
        body = ("Forecast – café. Next ✓. " * 240).strip()
        key = r.caller_key()
        self.route.side_effect = [ValueError("private"), (key, PANE, "live", "working")]
        with patch.object(relay.time, "sleep"):
            relay.notify(self.db, key, body)
        chunks = [v for (v,) in self.db.execute("select body from outgoing order by seq")]
        self.assertGreater(len(chunks), 2)
        self.assertEqual("".join(chunks), "Gemini Foreman\n" + body)
        self.assertTrue(all(len(c) <= 2000 for c in chunks))
        self.assertNotIn("private", relay.diagnostic(ValueError("private")))

    def test_early_and_repeat_ack_real_watcher(self):
        key = r.caller_key()
        (relay.MAIL / "inbox-foreman.log").write_text("x\n" * 5)
        with patch.object(relay.subprocess, "run", REAL_RUN):
            relay.handled(self.db, key, "5")
            relay.handled(self.db, key, "5")
            relay.handled(self.db, key, "4")
            self.assertEqual(relay.acknowledged(), 5)
            with self.assertRaises(subprocess.CalledProcessError):
                relay.handled(self.db, key, "6")
            self.assertEqual(relay.acknowledged(), 5)
        with (
            patch.object(relay, "check"),
            patch.object(relay.sqlite3, "connect", return_value=self.db),
            patch.object(sys, "argv", ["relay", "monitor", "3-5", "GEMINI"]),
            self.assertRaises(SystemExit) as done,
        ):
            relay.main()
        self.assertEqual(done.exception.code, 0)
        self.assertFalse(self.db.execute("select 1 from monitor_queue").fetchone())

    def test_ack_rejects_stale_and_partial(self):
        key = r.caller_key()
        with self.db:
            self.db.execute("insert into monitor_queue values(?,?,?,0)", (key, "4-9", "old"))
        with self.assertRaises(relay.RelayError):
            relay.handled(self.db, key, "9")
        with self.db:
            self.db.execute("update monitor_queue set stamp='live'")
        with self.assertRaises(relay.RelayError):
            relay.handled(self.db, key, "8")
        self.run.assert_not_called()

    def test_receipts_follow_submission_for_each_provider(self):
        for provider, name in (("claude", "Claude"), ("gemini", "Gemini"), ("gpt", "GPT")):
            self.config["provider"] = provider
            for state in ("idle", "done", "working"):
                with self.subTest(provider=provider, state=state), sqlite3.connect(":memory:") as db:
                    relay.setup(db)
                    relay.heartbeat(db, "live")
                    self.state = state
                    self.send.reset_mock()
                    self.run.reset_mock()
                    self.queue.reset_mock()
                    with patch.object(relay, "steer") as steer:
                        relay.handle(db, {}, "hello", "live")
                        held = provider == "gemini" and state == "working"
                        lead = "Queued for " if held else (
                            "Steering request submitted to " if state == "working" else "Sent to "
                        )
                        self.send.assert_called_once_with({}, lead + name + " Foreman.")
                        self.assertEqual(self.run.call_count, int(provider != "gpt" and not held))
                        self.assertEqual(steer.call_count, int(provider == "gpt" and state == "working"))
                        self.assertEqual(self.queue.call_count, int(provider == "gpt" and state != "working"))
                        relay.dispatch_pending(db, "live")
                        self.assertEqual(self.run.call_count, int(provider != "gpt" and not held))
                db.close()

    def test_receipts_for_draft_and_older_unclaimed_request(self):
        self.config["provider"] = "claude"
        self.state = "working"
        self.footer.side_effect = ValueError
        relay.handle(self.db, {}, "first", "live")
        self.send.assert_called_once_with({}, "Queued for Claude Foreman.")
        self.run.assert_not_called()
        self.send.reset_mock()
        self.footer.side_effect = None
        relay.handle(self.db, {}, "second", "live")
        self.send.assert_called_once_with({}, "Queued for Claude Foreman.")
        self.run.assert_not_called()
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][-1], relay.PREFIX + "first")

    def test_receipt_route_read_failure_before_reservation(self):
        with patch.object(relay, "verified_read", side_effect=ValueError):
            relay.handle(self.db, {}, "hello", "live")
        self.send.assert_called_once_with({}, "Queued for Gemini Foreman.")
        self.run.assert_not_called()
        relay.dispatch_pending(self.db, "live")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()

    def test_claim_racing_timeout_is_not_a_successful_submission(self):
        def pickup(*args, **kwargs):
            relay.claim(self.db, r.session_key(self.config), "hello")
            raise TimeoutError
        self.run.side_effect = pickup
        relay.handle(self.db, {}, "hello", "live")
        self.send.assert_called_once_with({}, "Already claimed by Gemini Foreman.")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()

    def test_claim_before_receipt_is_not_queued(self):
        def pickup(db, stamp, expected_id):
            relay.claim(db, r.session_key(self.config), "hello")
        with patch.object(relay, "dispatch_pending", side_effect=pickup):
            relay.handle(self.db, {}, "hello", "live")
        self.send.assert_called_once_with({}, "Already claimed by Gemini Foreman.")
        self.run.assert_not_called()

    def test_tui_multiline_plain_text_and_exact_match(self):
        self.config["provider"] = "claude"
        self.state = "working"
        original = "first line\nsecond line"
        relay.handle(self.db, {}, original, "live")
        self.run.assert_called_once()
        display = "first line ↵ second line"
        self.assertEqual(self.run.call_args.args[0][-1], relay.PREFIX + display)
        thread = r.session_key(self.config)
        with self.assertRaises(ValueError):
            relay.claim(self.db, thread, original)
        self.assertEqual(relay.claim(self.db, thread, display)["message"], original)
        self.send.assert_called_once_with({}, "Steering request submitted to Claude Foreman.")

    def test_same_session_recovery_after_delivery(self):
        key = r.caller_key()
        self.db.executescript("create table cursor(id integer); insert into cursor values(0)")
        relay.handle(self.db, {}, "go", "live")
        self.send.assert_called_once_with({}, "Sent to Gemini Foreman.")
        relay.dispatch_pending(self.db, "live")
        tag = self.run.call_args.args[0][-1].removeprefix(relay.PREFIX)
        self.route.side_effect = [ValueError(), (key, PANE, "live", "working")]
        with patch.object(relay.time, "sleep"):
            previous = relay.recover(self.db, ("live", 1))
        self.assertEqual(previous, ("live", None))
        self.route.side_effect = lambda **kw: (key, PANE, "live", "idle")
        with patch.object(relay, "api", side_effect=[{"url": "", "server_time": 10}, []]):
            self.assertEqual(relay.poll(self.db, {}, previous), ("live", 10))
        self.run.assert_called_once()
        with (
            patch.object(relay, "check"),
            patch.object(relay.sqlite3, "connect", return_value=self.db),
            patch.object(sys, "argv", ["relay", "pending"]),
            patch("builtins.print") as out,
        ):
            relay.main()
            self.assertEqual(json.loads(out.call_args.args[0]), tag)
        self.assertEqual(relay.claim(self.db, key, tag)["message"], "go")
        with self.assertRaises(relay.RelayError):
            relay.claim(self.db, key, tag)

    def test_first_poll_failure(self):
        relay.enqueue(self.db, "go", "live")
        self.assertEqual(relay.recover(self.db, None), ("live", None))
        with patch.object(relay, "api") as api:

            def slow(*args, **kw):
                with self.db:
                    self.db.execute("update live_route set heartbeat=heartbeat-30")
                return {"url": "", "server_time": 11}

            api.side_effect = slow
            with self.assertRaisesRegex(relay.RelayError, "expired"):
                relay.poll(self.db, {}, ("live", None))
        self.assertIsNone(relay.recover(self.db, ("live", None)))

    def test_changed_generation_cancels(self):
        relay.enqueue(self.db, "go", "live")
        with patch.object(relay, "snapshot", return_value="other"):
            self.assertIsNone(relay.recover(self.db, ("live", 10)))
        self.assertFalse(self.db.execute("select 1 from live_route").fetchone())
        self.assertFalse(self.db.execute("select 1 from jobs where answer is null").fetchone())

    def test_expired_heartbeat_cannot_recover(self):
        with self.db:
            self.db.execute("update live_route set heartbeat=heartbeat-30")
        self.assertIsNone(relay.recover(self.db, ("live", 10)))
        with self.assertRaisesRegex(relay.RelayError, "heartbeat"):
            relay.notify(self.db, r.caller_key(), "go")
        self.assertFalse(self.db.execute("select 1 from outgoing").fetchone())

    def test_idle_display_and_exact_claim(self):
        for provider, state in (("gemini", "idle"), ("claude", "done")):
            self.config["provider"] = provider
            self.state = state
            thread = r.caller_key()
            text = 'Can you explain "the handoff" – in two sentences?'
            relay.enqueue(self.db, text, "live")
            relay.dispatch_pending(self.db, "live")
            self.assertEqual(self.run.call_args.args[0][-1], relay.PREFIX + text)
            with self.assertRaises(ValueError):
                relay.claim(self.db, thread, text + "!")
            job = relay.claim(self.db, thread, text)
            self.assertEqual(job["message"], text)
            relay.reply(self.db, thread, job["id"], "ok")
            relay.enqueue(self.db, text, "live")
            relay.dispatch_pending(self.db, "live")
            duplicate = self.run.call_args.args[0][-1].removeprefix(relay.PREFIX)
            self.assertRegex(duplicate, r"^\[request [a-f0-9]{16}\] ")
            self.assertTrue(duplicate.endswith(text))
            with self.assertRaises(ValueError):
                relay.claim(self.db, thread, text)
            self.assertEqual(relay.claim(self.db, thread, duplicate)["message"], text)

    def test_special_messages_still_tagged(self):
        for text in (
            "first\n@file",
            "a\tb",
            "read @file",
            "x" * 901,
            "$HOME",
            "[request spoof]",
            "[Telegram] Q: hi",
            "x\x1b",
            "x\u202e",
        ):
            relay.enqueue(self.db, text, "live")
            relay.dispatch_pending(self.db, "live")
            display = self.run.call_args.args[0][-1].removeprefix(relay.PREFIX)
            self.assertRegex(display, r"^\[request [a-f0-9]{16}\]$")
            self.assertEqual(relay.claim(self.db, r.caller_key(), display)["message"], text)

    def test_quoted_shell_transport(self):
        # Run the actual submit wrapper with only an echo stand-in in a temporary home.
        home = relay.MAIL
        stub = home / ".local/bin/herdr"
        stub.parent.mkdir(parents=True)
        stub.write_text('#!/usr/bin/bash\n[[ $# == 4 ]] || exit 1\nprintf "%s %s %s %s\\n" "$@"\n')
        stub.chmod(0o700)
        REAL_RUN(["/usr/bin/bash", "-n", str(stub)], check=True)
        cmd = ["/usr/bin/bash", str(Path(__file__).with_name("relay_once.sh")), PANE]
        text = relay.PREFIX + 'It\'s a test; & | * "quoted" `false`'
        result = REAL_RUN(
            cmd + [text], env={"HOME": str(home)}, text=True, capture_output=True, check=True
        )
        self.assertEqual(result.stdout, "agent prompt " + PANE + " " + text + "\n")
        for bad in ("plain", "[Telegram] Q: "):
            self.assertEqual(REAL_RUN(cmd + [bad], env={"HOME": str(home)}).returncode, 2)

    def test_tui_working_plain_steer_progress_and_reply(self):
        self.config["provider"] = "claude"
        self.state = "working"
        thread = r.caller_key()
        text = "How far along are we?"
        relay.enqueue(self.db, text, "live")
        with patch.object(relay, "footer_digest", r.footer_digest), patch.object(
            r.subprocess, "check_output"
        ) as read:
            read.return_value = "❯ \nrule\nmode"
            self.config["footer"] = r.footer_digest(PANE, 3)
            relay.dispatch_pending(self.db, "live")
            self.run.assert_not_called()
            read.return_value += " · esc to interrupt"
            clean = read.return_value
            read.return_value = "draft " + clean
            relay.dispatch_pending(self.db, "live")
            self.run.assert_not_called()
            read.return_value = clean
            relay.dispatch_pending(self.db, "live")
            relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][-2:], [PANE, relay.PREFIX + text])
        job = relay.claim(self.db, thread, text)
        with self.assertRaises(ValueError):
            relay.claim(self.db, thread, text)
        relay.reply(self.db, thread, job["id"], "started", progress=True)
        relay.reply(self.db, thread, job["id"], "done")
        with self.assertRaises(ValueError):
            relay.reply(self.db, thread, job["id"], "again")
        bodies = self.db.execute("select body from outgoing order by seq").fetchall()
        self.assertEqual(bodies, [("Claude Foreman\nstarted",), ("Claude Foreman\ndone",)])

    def test_tui_working_readiness_fallback(self):
        self.config["provider"] = "claude"
        agent = dict(pane_id=PANE, agent="claude", agent_status="working",
                     agent_session=dict(agent="claude", value=SESSION))
        flags = dict(visible_idle=False, visible_working=True, visible_blocker=False,
                     screen_detection_skipped=False, skip_state_update=False)
        with patch.object(relay, "herdr", return_value=dict(agent=agent)), patch.object(
            relay.subprocess, "check_output", side_effect=lambda *a, **kw: json.dumps(flags)
        ):
            relay.ready(self.config, "working")
            for name in flags:
                flags[name] = not flags[name]
                with self.assertRaises(ValueError):
                    relay.ready(self.config, "working")
                flags[name] = not flags[name]
            agent["interactive_ready"] = False
            with self.assertRaises(ValueError):
                relay.ready(self.config, "working")

    def test_round_trip(self):
        for provider in ("gemini", "claude"):
            self.config["provider"] = provider
            thread = r.caller_key()
            self.state = "working" if provider == "gemini" else "blocked"
            self.assertEqual(relay.enqueue(self.db, "private instruction\n@file", "live"), "pending")
            relay.dispatch_pending(self.db, "live")
            self.run.assert_not_called()
            self.state = "idle"
            relay.dispatch_pending(self.db, "live")
            relay.dispatch_pending(self.db, "live")
            self.run.assert_called_once()
            cmd = self.run.call_args.args[0]
            self.assertNotIn("private instruction\n@file", str(cmd))
            self.assertEqual(cmd[-2], PANE)
            display = cmd[-1].removeprefix(relay.PREFIX)
            self.assertRegex(display, r"^\[request [0-9a-f]{16}\]$")
            job = relay.claim(self.db, thread, display)
            self.assertEqual(job["message"], "private instruction\n@file")
            with self.assertRaises(ValueError):
                relay.claim(self.db, thread, display)
            relay.reply(self.db, thread, job["id"], "done")
            relay.deliver(self.db, {})
            self.assertEqual(self.send.call_args.args[1], provider.title() + " Foreman\ndone")
            self.queue.assert_not_called()
            self.run.reset_mock()

    def test_wrong_candidate(self):
        for field in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
            with patch.dict(os.environ, {field: "wrong"}), self.assertRaises(ValueError):
                r.caller_key()
        self.parent.return_value = False
        with self.assertRaises(ValueError):
            r.caller_key()
        self.identity.side_effect = [("a" * 64, 32, "idle"), ("c" * 64, 32, "idle")]
        with self.assertRaises(ValueError):
            r.selected_foreground(self.config)

    def test_blocked_draft_handoff_expiry(self):
        relay.enqueue(self.db, "private", "live")
        self.state = "blocked"
        relay.dispatch_pending(self.db, "live")
        self.state = "done"
        self.footer.return_value = "changed"
        relay.dispatch_pending(self.db, "live")
        self.footer.return_value = "b" * 64
        relay.dispatch_pending(self.db, "old")
        self.db.execute("update jobs set created=created-901")
        self.db.commit()
        relay.dispatch_pending(self.db, "live")
        self.run.assert_not_called()
        relay.disconnect(self.db)
        self.assertEqual(self.db.execute("select question,answer from jobs").fetchone(), ("", ""))

    def test_uncertain_submit_and_wrong_target(self):
        for cmd in ("/gpt go", "/gpt\ngo", "/gpt@bot go", "/other"):
            relay.handle(self.db, {}, cmd, "live")
        self.assertEqual(self.db.execute("select count(*) from jobs").fetchone()[0], 0)
        self.send.reset_mock()
        self.run.side_effect = TimeoutError
        relay.handle(self.db, {}, "/gemini go", "live")
        self.send.assert_not_called()
        relay.dispatch_pending(self.db, "live")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()
        self.assertEqual(self.db.execute("select count(*) from outgoing").fetchone()[0], 1)

    def test_pending_pickup(self):
        self.state = "working"
        relay.enqueue(self.db, "go", "live")
        with (
            patch.object(relay, "check"),
            patch.object(relay.sqlite3, "connect", return_value=self.db),
            patch.object(sys, "argv", ["relay", "pending"]),
            patch("builtins.print") as out,
        ):
            relay.main()
            tag = json.loads(out.call_args.args[0])
        job = relay.claim(self.db, r.caller_key(), tag)
        self.assertEqual(job["message"], "go")
        self.state = "idle"
        relay.dispatch_pending(self.db, "live")
        self.run.assert_not_called()

    def test_blocked_poll_keeps_request(self):
        self.db.executescript("create table cursor(id integer); insert into cursor values(0)")
        relay.enqueue(self.db, "go", "live")
        self.state = "blocked"
        with patch.object(relay, "api", return_value=[]):
            self.assertEqual(relay.poll(self.db, {}, ("live", 0)), ("live", 0))
        self.run.assert_not_called()
        self.assertEqual(
            self.db.execute("select count(*) from jobs where answer is null").fetchone()[0], 1
        )

    def test_single_sender_and_ack(self):
        key = r.caller_key()
        with self.db:
            self.db.execute("insert into monitor_queue values(?,?,?,0)", (key, "4-9", "live"))
        relay.dispatch_pending(self.db, "live")
        relay.enqueue(self.db, "go", "live")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()
        self.assertEqual(self.run.call_args.args[0][-1], "Inbox monitor: review lines 4-9")
        with (
            patch.object(relay, "check"),
            patch.object(relay.sqlite3, "connect", return_value=self.db),
            patch.object(sys, "argv", ["relay", "handled", "9"]),
        ):
            relay.main()
        relay.dispatch_pending(self.db, "live")
        self.assertEqual(self.run.call_count, 3)
        self.assertTrue(self.run.call_args.args[0][-1].startswith(relay.PREFIX))

    def test_unacked_monitor_cannot_starve_telegram(self):
        with self.db:
            self.db.execute(
                "insert into monitor_queue values(?,?,?,unixepoch()-31)",
                (r.caller_key(), "4-9", "live"),
            )
        relay.enqueue(self.db, "go", "live")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()
        self.assertTrue(self.run.call_args.args[0][-1].startswith(relay.PREFIX))

    def test_readiness_fallback(self):
        agent = dict(
            pane_id=PANE,
            agent="agy",
            agent_status="idle",
            agent_session=dict(agent="agy", value=SESSION),
        )
        flags = dict(
            visible_idle=True,
            visible_working=False,
            visible_blocker=False,
            screen_detection_skipped=False,
            skip_state_update=False,
        )
        with (
            patch.object(relay, "herdr", return_value=dict(agent=agent)),
            patch.object(
                relay.subprocess, "check_output", side_effect=lambda *a, **k: json.dumps(flags)
            ),
        ):
            relay.ready(self.config, "idle")
            flags["visible_blocker"] = True
            with self.assertRaises(ValueError):
                relay.ready(self.config, "idle")

    def test_stale_notice_and_reconnect(self):
        thread = r.caller_key()
        relay.enqueue(self.db, "go", "live")
        relay.disconnect(self.db)
        with self.assertRaises(ValueError):
            relay.notify(self.db, thread, "notice")
        relay.heartbeat(self.db, "new")
        with self.assertRaises(ValueError):
            relay.dispatch_pending(self.db, "live")
        self.run.assert_not_called()
        self.assertEqual(
            self.db.execute("select count(*) from jobs where answer is null").fetchone()[0], 0
        )

    def test_open_settings_keeps_pending(self):
        relay.enqueue(self.db, "go", "live")
        self.footer.side_effect = ValueError
        relay.dispatch_pending(self.db, "live")
        self.run.assert_not_called()
        self.assertEqual(self.db.execute("select sent from deferred").fetchone(), (0,))
        self.footer.side_effect = None
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()

    def test_changed_input_at_submit(self):
        self.footer.side_effect = ["b" * 64, "changed"]
        relay.enqueue(self.db, "go", "live")
        relay.dispatch_pending(self.db, "live")
        self.run.assert_not_called()
        self.assertEqual(self.db.execute("select sent from deferred").fetchone(), (0,))
        self.assertIsNone(self.db.execute("select answer from jobs").fetchone()[0])
        self.footer.side_effect = None
        relay.dispatch_pending(self.db, "live")
        self.run.assert_called_once()

    def test_ambiguous_process(self):
        from unittest.mock import Mock

        agents = dict(
            agents=[dict(pane_id=PANE, agent="agy", terminal_id="t", agent_status="idle")]
        )
        info = dict(
            process_info=dict(
                pane_id=PANE,
                foreground_process_group_id=42,
                foreground_processes=[dict(pid=42, name="agy"), dict(pid=43, name="agy")],
            )
        )
        with (
            patch.object(r, "owned", return_value=Mock(st_ino=5)),
            patch.object(r, "herdr", side_effect=[agents, info]),
            self.assertRaises(ValueError),
        ):
            REAL_NATIVE("gemini", PANE)

    def test_switch_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.enterContext(
                patch.object(
                    r,
                    "herdr",
                    return_value=dict(
                        agent=dict(pane_id=PANE, agent_session=dict(agent="agy", value=SESSION))
                    ),
                )
            )
            with (
                patch.multiple(r, BASE=root, SELECT=root / "foreman.json"),
                patch.object(r, "run", return_value="active") as service,
                patch.object(r, "footer_digest", return_value="b" * 64),
            ):
                db = sqlite3.connect(root / "relay.sqlite")
                self.addCleanup(db.close)
                relay.setup(db)
                switch.main(["probe", "gemini"])
                self.assertFalse(r.SELECT.exists())
                args = ["select", "gemini", "3", "b" * 64]
                with self.assertRaises(ValueError):
                    switch.main(args)
                service.return_value = "inactive"
                with db:
                    db.execute("insert into jobs values('test',0,'',null,0)")
                with self.assertRaises(ValueError):
                    switch.main(args)
                with db:
                    db.execute("update jobs set answer=''")
                with self.assertRaises(ValueError):
                    switch.main(args[:-1] + ["c" * 64])
                switch.main(args)
                self.assertEqual(json.loads(r.SELECT.read_text()), self.config)
                self.assertFalse(r.SELECT.stat().st_mode & 0o077)


if __name__ == "__main__":
    unittest.main()
