"""Offline integration checks. No real network, message data or terminal inputs."""
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foremen_telegram as relay
import routing as r
import select_foreman as selector


class Fixture(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(os.umask, os.umask(0o077))
        self.enterContext(patch.multiple(r, BASE=self.home, SELECT=self.home/"foreman.json"))
        self.enterContext(patch.multiple(relay, BASE=self.home, MAIL=self.home))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(patch.object(relay, "api", side_effect=AssertionError("unexpected API")))
        self.send = self.enterContext(patch.object(relay, "send"))
        self.submit = self.enterContext(patch.object(r, "submit"))
        self.status = self.enterContext(patch.object(r, "status", return_value="done"))
        self.db = sqlite3.connect(self.home/"relay.sqlite")
        self.addCleanup(self.db.close)
        relay.setup(self.db)
        with self.db:
            self.db.execute("insert into cursor values(0)")
        self.uid = 0
        r.save(r.SELECT, r.profile("claude", "t42"))

    def row(self, query):
        return self.db.execute(query).fetchone()

    def message(self, text, **kw):
        self.uid += 1
        msg = {"chat": {"id": 7, "type": "private"}, "from": {"id": 7, "is_bot": False},
               "date": 1, "text": text}
        msg.update(kw)
        return dict(update_id=self.uid, message=msg)

    def accept(self, text, **kw):
        relay.incoming(self.db, self.message(text, **kw), 7)

    def command(self, *args, stdin=""):
        with patch.object(sys, "argv", ["relay", *args]), patch.object(
            sys, "stdin", io.StringIO(stdin)
        ), patch.object(sys, "stdout", io.StringIO()) as out:
            result = relay.main()
            return result, out.getvalue().strip()

class Relay(Fixture):
    def test_six_provider_backends_steer_submit_and_claim(self):
        for provider in r.PROVIDERS:
            for pane in ("t42", "w2:p9"):
                r.save(r.SELECT, r.profile(provider, pane))
                for state in ("working", "idle", "done", "blocked", "unknown"):
                    with self.subTest(provider=provider, pane=pane, state=state):
                        self.status.return_value = state
                        text = f"Question {self.uid}?"
                        self.accept(text)
                        relay.dispatch_pending(self.db)
                        relay.dispatch_pending(self.db)
                        if state == "unknown":
                            self.submit.assert_not_called()
                            self.status.return_value = "idle"
                            relay.dispatch_pending(self.db)
                            self.submit.assert_called_once_with(pane, relay.PREFIX + text)
                            self.submit.reset_mock()
                            self.assertEqual(relay.claim(self.db, text)["message"], text)
                            continue
                        self.submit.assert_called_once_with(pane, relay.PREFIX + text)
                        self.submit.reset_mock()
                        receipt = self.row("select body from outbox order by seq desc")[0].lower()
                        self.assertIn(provider, receipt)
                        self.assertIn("steer" if state == "working" else "sent", receipt)
                        self.assertEqual(relay.claim(self.db, text)["message"], text)
                        with self.assertRaises(ValueError):
                            relay.claim(self.db, text)

    def test_multiline_repeat_and_literal_collision(self):
        for text in ("first\nsecond", "first ↵ second", "first\nsecond"):
            self.accept(text)
            relay.dispatch_pending(self.db)
            shown = self.submit.call_args.args[1].removeprefix(relay.PREFIX)
            self.assertTrue(shown.endswith("first ↵ second"))
            self.assertNotIn("\n", shown)
            if self.uid == 1:
                self.assertEqual(shown, "first ↵ second")
            else:
                self.assertIn("[request ", shown)
            self.assertEqual(relay.claim(self.db, shown)["message"], text)

    def test_owner_private_only_and_no_timestamp_or_forward_refusal(self):
        for bad in ({"chat": {"id": 7, "type": "group"}}, {"chat": {"id": 8, "type": "private"}},
                    {"from": {"id": 8, "is_bot": False}}, {"from": {"id": 7, "is_bot": True}}):
            self.accept("/route gpt", **bad)
            self.accept("x", **bad)
        self.assertFalse(self.row("select 1 from outbox"))
        self.assertFalse(self.row("select 1 from jobs"))
        self.accept("older", forward_origin={}, via_bot={})
        self.accept(None, caption="photo caption")
        self.accept(None, voice={})
        relay.dispatch_pending(self.db)
        self.assertEqual(self.submit.call_count, 3)
        self.assertIn("voice", self.submit.call_args.args[1])

    def test_pair_bot_webhook_and_owner(self):
        pair = dict(bot="example", owner_id=7, last_update_id=5)
        with patch.object(relay, "api") as api:
            for name, webhook, owner, bot_id, valid in (
                ("example", "", 7, 1, True), ("example", "", 7, 1, True),
                ("other", "", 7, 1, False), ("example", "url", 7, 1, False),
                ("example", "", 8, 1, False), ("example", "", 7, 2, False),
            ):
                api.side_effect = [dict(username=name, id=bot_id), dict(url=webhook)]
                if valid:
                    relay.authenticate(self.db, pair)
                else:
                    with self.assertRaises(ValueError):
                        relay.authenticate(self.db, dict(pair, owner_id=owner))

    def test_commands_route_switch_keeps_pending_and_previous_claim(self):
        for provider in r.PROVIDERS:
            with patch("builtins.print"):
                selector.main(["probe", provider, "t9"])
                selector.main(["preview", provider])
                selector.main(["enroll", provider])
            self.accept("/route " + provider)
            self.assertEqual(r.selection(), dict(provider=provider, pane="t9"))
            self.accept("/" + provider + " task " + provider)
        self.accept("/route typo")
        self.assertEqual(r.selection()["provider"], provider)
        self.accept("/help")
        self.accept("/start")
        self.accept("/route")
        relay.dispatch_pending(self.db)
        self.assertEqual(self.submit.call_count, 3)
        self.assertEqual(self.command("provider")[1], provider.upper())
        self.assertIn("t9", self.command("check")[1])
        job = relay.claim(self.db, "task claude")
        relay.reply(self.db, job["id"], "answer")
        self.assertIn("Claude", self.row("select body from outbox where kind='reply'")[0])
        with patch("builtins.print"):
            selector.main(["select", "gpt", "w1:p2"])
            self.assertEqual(r.selection()["pane"], "w1:p2")
            with self.assertRaises(ValueError):
                selector.main(["reconciled", "wrong"])
            selector.main(["reconciled", *[x for x, in self.db.execute("select id from jobs where answer is null")]])
        self.assertFalse(self.row("select 1 from jobs where answer is null"))

    def test_status_does_not_claim_availability_on_failure(self):
        self.status.return_value = "offline"
        self.accept("hello")
        relay.dispatch_pending(self.db)
        self.assertIn("queued", self.row("select body from outbox")[0].lower())
        self.accept("/status")
        report = self.row("select body from outbox order by seq desc")[0].lower()
        self.assertIn("offline", report)
        self.assertIn("waiting 1", report)
        self.status.side_effect = None
        self.status.return_value = "blocked"
        self.accept("/status")
        self.assertIn("blocked", self.row("select body from outbox order by seq desc")[0])

    def test_local_cli_no_caller_binding_and_once(self):
        self.accept("hello")
        display = self.command("pending")[1]
        self.assertEqual(json.loads(display), "hello")
        job = json.loads(self.command("match", stdin=display)[1])
        self.assertIsNone(json.loads(self.command("pending")[1]))
        relay.dispatch_pending(self.db)
        self.submit.assert_not_called()
        self.command("progress", job["id"], stdin="progress")
        self.command("notify", stdin="–✓"*2400)
        self.command("reply", job["id"], stdin="answer")
        with self.assertRaises(Exception):
            self.command("reply", job["id"], stdin="again")
        relay.deliver(self.db, {})
        self.assertEqual(self.send.call_count, 5)
        self.assertTrue(all(len(call.args[1]) <= 2000 for call in self.send.call_args_list))
        self.assertIn("answer", self.send.call_args.args[1])

    def test_monitor_wait_failure_ack_and_no_resend(self):
        (self.home/"inbox-foreman.log").write_text("x\n"*5)
        for _ in range(2):
            self.assertEqual(self.command("monitor", "1-4", "CLAUDE")[0], 3)
            relay.dispatch_monitor(self.db)
        self.submit.assert_called_once()
        with self.assertRaises(ValueError):
            self.command("handled", "2")
        self.command("handled", "4")
        self.command("handled", "3")
        self.assertEqual(relay.acknowledged(), 4)
        self.assertEqual(self.command("monitor", "1-4", "CLAUDE")[0], 0)
        self.submit.side_effect = TimeoutError
        self.command("monitor", "5-5", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.command("monitor", "5-5", "CLAUDE")[0], 3)
        self.assertFalse(self.row("select 1 from outbox"))

    def test_owner_outbound_and_telegram_rejection(self):
        with patch.object(relay, "api", return_value={"chat": {"id": 7}}) as post:
            REAL_SEND({"owner_id": 7}, "answer")
            self.assertEqual(post.call_args.kwargs["chat_id"], 7)
            self.assertFalse(post.call_args.kwargs.get("protect_content", False))
        with patch.object(relay.http.client, "HTTPSConnection") as https:
            https.return_value.getresponse.return_value.status = 400
            with self.assertRaises(relay.Rejected):
                REAL_API({"token": "example"}, "sendMessage")

    def test_route_switch_does_not_move_waiting_job(self):
        self.accept("prior")
        r.save(self.home/"enrolled-gpt.json", r.profile("gpt", "t52"))
        self.accept("/route gpt")
        self.accept("later")
        relay.dispatch_pending(self.db)
        self.assertEqual([c.args[0] for c in self.submit.call_args_list], ["t42", "t52"])


REAL_SEND, REAL_API = relay.send, relay.api
