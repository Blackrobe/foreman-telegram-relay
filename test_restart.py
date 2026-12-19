"""No live services, database, credentials, queue, or network."""

import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import foremen_telegram as relay
import routing

THREAD = "11111111-2222-3333-4444-555555555555"


class Restart(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        relay.setup(self.db)
        self.db.executescript("create table cursor(id integer); insert into cursor values(0);")
        self.now = int(time.time())
        self.stamp = "A"
        self.batch = []
        self.pair = dict(owner_id=1)

        def api(pair, method, **kwargs):
            if method == "getWebhookInfo":
                return dict(url="", server_time=self.now)
            self.assertEqual(method, "getUpdates")
            return self.batch

        def route(**kw):
            if self.stamp is None:
                raise ValueError()
            return THREAD, "pane", self.stamp, "idle"

        self.enterContext(
            patch.object(relay, "selection", return_value=dict(provider="gpt", session=THREAD))
        )
        self.queue = Mock()
        self.send = Mock()
        self.enterContext(
            patch.multiple(
                relay,
                api=api,
                route=route,
                local_queue=self.queue,
                send=self.send,
                SKILL=Path(__file__),
            )
        )
        self.enterContext(patch.dict(os.environ, HERDR_ENV="1", HERDR_PANE_ID="pane"))
        relay.heartbeat(self.db, "A")

    def message(self, i, date, text="go"):
        return {
            "update_id": i,
            "message": {
                "date": date,
                "text": text,
                "chat": {"type": "private", "id": 1},
                "from": {"id": 1, "is_bot": False},
            },
        }

    def test_route_owner_fresh_only(self):
        foreign = self.message(1, self.now + 1, "/route gemini")
        foreign["message"]["from"]["id"] = 2
        self.batch = [
            foreign,
            self.message(2, self.now, "/route gemini"),
            self.message(3, self.now + 1, "do work"),
        ]
        with patch.object(relay, "switch_route") as change:
            relay.poll(self.db, self.pair, None)
            change.assert_not_called()
            self.queue.assert_not_called()

    def test_route_success_barrier(self):
        self.batch = [
            self.message(1, self.now + 1, "/route gemini"),
            self.message(2, self.now + 1, "work"),
        ]
        dest = dict(provider="gemini", session=THREAD, identity="a")
        with (
            patch.object(relay, "target_profile", return_value=dest),
            patch.object(relay, "save") as saved,
            patch.object(routing, "selected_foreground", return_value=(None, "idle")),
        ):
            self.assertIsNone(relay.poll(self.db, self.pair, None))
            saved.assert_called_once()
            self.assertEqual(self.db.execute("select id from cursor").fetchone(), (2,))
            relay.poll(self.db, self.pair, None)
            self.queue.assert_not_called()

    def test_route_refusal_preserves_pending(self):
        relay.enqueue(self.db, "pending", "A")
        self.batch = [
            self.message(1, self.now + 1, "/route claude"),
            self.message(2, self.now + 1, "work"),
        ]
        with (
            patch.object(
                relay,
                "target_profile",
                return_value=dict(provider="claude", session=THREAD, identity="a"),
            ),
            patch.object(relay, "save") as saved,
        ):
            relay.poll(self.db, self.pair, ("A", self.now))
            saved.assert_not_called()
            self.assertEqual(self.queue.call_count, 1)
            self.assertEqual(relay.claim(self.db, THREAD, "pending")["message"], "pending")

    def test_switch_enrolled_idle_only(self):
        dest = dict(provider="gemini", session=THREAD, identity="a")
        with (
            patch.object(relay, "target_profile", return_value=dest),
            patch.object(relay, "save") as saved,
            patch.object(routing, "selected_foreground", return_value=(None, "working")) as old,
        ):
            self.assertFalse(relay.switch_route(self.db, "gemini")[0])
            saved.assert_not_called()
            old.return_value = (None, "idle")
            self.assertTrue(relay.switch_route(self.db, "gemini")[0])
            self.assertEqual(saved.call_args.args[1]["provider"], "gemini")
            self.assertFalse(self.db.execute("select * from live_route").fetchone())

    def test_boot_same_second_and_cursor_replay(self):
        self.batch = [self.message(i + 1, self.now + i - 1) for i in range(3)]
        state = relay.poll(self.db, self.pair, None)
        relay.poll(self.db, self.pair, state)
        self.queue.assert_called_once_with(THREAD, relay.PREFIX + "go")
        self.assertEqual(self.send.call_count, 3)

    def test_offline_then_rapid_reconnect(self):
        self.stamp = None
        self.batch = [self.message(1, self.now)]
        state = relay.poll(self.db, self.pair, None)
        self.stamp = "B"
        self.batch = [self.message(2, self.now)]
        relay.poll(self.db, self.pair, state)
        self.queue.assert_not_called()

    def test_change_during_long_poll(self):
        self.batch = [self.message(1, self.now + 1)]
        with patch.object(relay, "snapshot", side_effect=["A", "B"]):
            self.assertIsNone(relay.poll(self.db, self.pair, ("A", 1)))
        self.now += 1
        self.stamp = "B"
        relay.poll(self.db, self.pair, None)
        self.queue.assert_not_called()

    def test_dead_or_changed_relay_and_wrong_caller(self):
        relay.enqueue(self.db, "go", "A")
        for self.stamp in (None, "B"):
            with self.assertRaises(ValueError):
                relay.claim(self.db, THREAD, "go")
        self.stamp = "A"
        with patch.dict(os.environ, HERDR_PANE_ID="other"), self.assertRaises(ValueError):
            relay.claim(self.db, THREAD, "go")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "wrong", "go")
        self.db.execute("update live_route set heartbeat=heartbeat-30")
        self.db.commit()
        with self.assertRaises(ValueError):
            relay.claim(self.db, THREAD, "go")

    def test_claimed_reply_outbox_and_anti_replay(self):
        d = self.db
        relay.enqueue(d, "go", "A")
        key = relay.claim(d, THREAD, "go")["id"]
        with self.assertRaises(ValueError):
            relay.claim(d, THREAD, "go")
        relay.reply(d, THREAD, key, "progress", True)
        relay.enqueue(d, "other", "A")
        relay.enqueue(d, "third", "A")
        relay.disconnect(d)
        relay.disconnect(d)
        self.assertEqual(d.execute("select count(*) from outgoing").fetchone(), (2,))
        self.assertEqual(d.execute("select count(*) from used_prompts").fetchone(), (3,))
        relay.reply(d, THREAD, key, "complete")
        with self.assertRaises(ValueError):
            relay.reply(d, THREAD, key, "again")
        relay.deliver(d, self.pair)
        self.assertEqual(self.send.call_count, 3)
        relay.heartbeat(d, "A")
        relay.enqueue(d, "other", "A")
        with self.assertRaises(ValueError):
            relay.claim(d, THREAD, "other")
        display = self.queue.call_args.args[1].removeprefix(relay.PREFIX)
        self.assertEqual(relay.claim(d, THREAD, display)["message"], "other")

    def test_only_test_and_claimed_no_notice(self):
        relay.enqueue(self.db, "go", "A")
        relay.claim(self.db, THREAD, "go")
        relay.enqueue(self.db, "", "A", test=True)
        relay.disconnect(self.db)
        self.assertEqual(self.db.execute("select count(*) from outgoing").fetchone(), (0,))

    def test_notice_is_atomic(self):
        relay.enqueue(self.db, "go", "A")
        with (
            patch.object(relay, "queue_notice", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            relay.disconnect(self.db)
        self.assertEqual(
            self.db.execute("select count(*) from jobs where answer is null").fetchone(), (1,)
        )

    def test_watcher_unavailable_and_generation_change_at_queue(self):
        self.stamp = None
        with self.assertRaises(ValueError):
            relay.enqueue(self.db, "go", "A")
        with (
            patch.object(relay, "route", side_effect=[(THREAD, "pane", x, "idle") for x in "AB"]),
            self.assertRaises(ValueError),
        ):
            relay.enqueue(self.db, "go", "A")
        self.queue.assert_not_called()

    def test_unauthorized(self):
        update = self.message(1, self.now + 1)
        update["message"]["from"]["id"] = 2
        self.batch = [update]
        relay.poll(self.db, self.pair, None)
        self.queue.assert_not_called()
        self.send.assert_not_called()

    def test_busy_steer_only_then_match(self):
        working = (THREAD, "pane", "A", "working")
        for initial in ("working", "idle"):
            text = "different\n" + initial
            with (
                patch.object(relay, "route", side_effect=[(THREAD, "pane", "A", initial), working]),
                patch.object(relay, "steer") as submit,
            ):
                relay.handle(self.db, self.pair, text, "A")
                key = submit.call_args.args[-1]
                submit.assert_called_once_with(THREAD, "pane", "A", key)
                self.queue.assert_not_called()
                self.assertRegex(key, "^[0-9a-f]{16}$")
            tag = f"[request {key}]"
            with self.assertRaises(ValueError):
                relay.claim(self.db, THREAD, text)
            self.assertEqual(relay.claim(self.db, THREAD, tag)["message"], text)
            with self.assertRaises(ValueError):
                relay.claim(self.db, THREAD, tag)

    def test_steer_guards_and_timeout_never_resubmit(self):
        working = (THREAD, "pane", "A", "working")
        agent = dict(pane_id="pane", agent="codex", interactive_ready=True, agent_status="working")
        screen = "• Working (esc to interrupt)\n\n› Ask Codex to do anything\n\n  GPT-example · ~/project\n  ← for agents · ? for shortcuts"
        with (
            patch.object(relay, "route", return_value=working),
            patch.object(relay, "herdr", return_value={"agents": [agent]}),
            patch.object(relay.subprocess, "check_output") as read,
            patch.object(relay.subprocess, "run", side_effect=TimeoutError) as submit,
        ):
            for view in (
                "",
                screen.replace("Ask Codex to do anything", "draft"),
                screen.replace("\n\n  GPT-", "\nsecond line\n  GPT-"),
            ):
                read.return_value = view
                with self.assertRaises(ValueError):
                    relay.enqueue(self.db, "a", "A")
            submit.assert_not_called()
            read.return_value = screen
            agent["interactive_ready"] = False
            with self.assertRaises(ValueError):
                relay.enqueue(self.db, "a", "A")
            agent["interactive_ready"] = True
            with self.assertRaises(TimeoutError):
                relay.enqueue(self.db, "a", "A")
            submit.assert_called_once()
            self.assertEqual(
                submit.call_args.args[0][-2:],
                [
                    "pane",
                    relay.PREFIX
                    + "[request "
                    + self.db.execute("select id from jobs order by rowid desc limit 1").fetchone()[
                        0
                    ]
                    + "]",
                ],
            )
            self.queue.assert_not_called()
            self.assertEqual(
                self.db.execute("select count(*) from jobs where answer is null").fetchone(), (0,)
            )


class Identity(unittest.TestCase):
    def test_delayed_socket_wrong_and_duplicate_pane(self):
        pane = dict(agent="codex", pane_id="p", terminal_id="t", agent_status="idle")

        def herdr(*args):
            if args[1] == "list":
                return dict(panes=panes)
            return dict(
                process_info=dict(
                    pane_id="p", foreground_process_group_id=7, foreground_processes=[dict(pid=42)]
                )
            )

        panes = [pane]
        with (
            patch.object(routing, "owned", side_effect=FileNotFoundError),
            self.assertRaises(FileNotFoundError),
        ):
            routing.foreground(THREAD)
        with (
            patch.object(routing, "owned", return_value=Mock(st_ino=1)),
            patch.object(routing, "herdr", herdr),
            patch.object(routing, "writer", return_value=(42, 1, 7)),
        ):
            self.assertEqual(routing.foreground(THREAD)[0][0], THREAD)
            for panes in ([], [pane, pane]):
                with self.assertRaises(ValueError):
                    routing.foreground(THREAD)

    def test_many_locks_exact_pin(self):
        other = "22222222-2222-3333-4444-555555555555"
        locks = {name + ".lock": 42 for name in (other, THREAD)}
        paths = [
            routing.HOME / ".codex/sessions" / ("rollout-date-" + name + ".jsonl")
            for name in (other, THREAD)
        ]
        with (
            patch.object(routing, "lock_owner", side_effect=lambda p: locks[p.name]) as lookup,
            patch.object(routing, "owned"),
            patch.object(Path, "samefile", return_value=True),
            patch.object(Path, "read_bytes", return_value=b"--no-daemon\0"),
            patch.object(Path, "iterdir", return_value=paths),
            patch.object(os, "readlink", side_effect=str),
            patch.object(Path, "read_text", return_value=") " + "1 " * 21),
            patch.object(os, "getpgid", return_value=7),
        ):
            self.assertEqual(routing.writer(THREAD)[0], 42)
            self.assertEqual(lookup.call_args.args[0].name, THREAD + ".lock")
            paths.pop()
            with self.assertRaises(ValueError):
                routing.writer(THREAD)

    def test_mixed_units_and_dead_lock(self):
        def unit(name, transient):
            base = Path("/run/transient") if transient else routing.HOME / ".config/systemd/user"
            return f"Id={name}.service\nActiveState=active\nInvocationID={'1' * 32}\nMainPID=42\nFragmentPath={base}/{name}.service"

        for w, r in ((True, False), (False, True), (False, False)):
            data = unit(routing.WATCH, w) + "\n\n" + unit(routing.RELAY, r)
            with (
                patch.object(routing, "run", return_value=data),
                patch.object(routing, "owned"),
                patch.object(routing, "lock_owner", return_value=41),
                self.assertRaises(ValueError),
            ):
                routing.services(routing.WATCH, routing.RELAY)
        with (
            patch.object(routing, "run", return_value=data),
            patch.object(routing, "owned"),
            patch.object(routing, "lock_owner", return_value=42),
        ):
            self.assertEqual(len(routing.services(routing.WATCH, routing.RELAY)), 2)


if __name__ == "__main__":
    unittest.main()
