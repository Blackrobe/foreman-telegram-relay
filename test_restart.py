import json
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_providers as fixtures
import foremen_telegram as relay


class Restart(fixtures.Fixture):
    def restart(self):
        self.db.close()
        self.db = sqlite3.connect(self.home/"relay.sqlite")
        self.addCleanup(self.db.close)
        relay.setup(self.db)
        relay.recover(self.db)

    def test_cursor_and_insert_atomic_under_crash_and_replay(self):
        msg = self.message("atomic")
        real = relay.enqueue
        def crash(*args):
            real(*args)
            raise SystemExit()
        with patch.object(relay, "enqueue", side_effect=crash), self.assertRaises(SystemExit):
            relay.incoming(self.db, msg, 7)
        self.restart()
        self.assertEqual(self.row("select id from cursor"), (0,))
        self.assertFalse(self.row("select 1 from jobs"))
        with patch.object(relay, "api", return_value=[msg, msg]):
            relay.poll(self.db, {"owner_id": 7})
        self.restart()
        self.assertEqual(self.row("select id from cursor"), (1,))
        relay.dispatch_pending(self.db)
        self.restart()
        relay.incoming(self.db, msg, 7)
        relay.dispatch_pending(self.db)
        self.submit.assert_called_once()

    def test_crash_inside_send_preserves_claim_and_never_replays(self):
        self.accept("interrupted")
        self.submit.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            relay.dispatch_pending(self.db)
        self.restart()
        relay.dispatch_pending(self.db)
        self.submit.assert_called_once()
        job = relay.claim(self.db, "interrupted")
        self.restart()
        self.assertEqual(json.loads(self.command("unfinished")[1])[0]["id"], job["id"])
        with self.assertRaises(ValueError):
            relay.claim(self.db, "interrupted")
        relay.reply(self.db, job["id"], "completed")
        self.assertEqual(json.loads(self.command("unfinished")[1]), [])

    def test_steer_timeout_never_resubmits_and_match_succeeds(self):
        self.status.return_value = "working"
        self.submit.side_effect = TimeoutError
        self.accept("steer")
        relay.dispatch_pending(self.db)
        self.restart()
        relay.dispatch_pending(self.db)
        self.submit.assert_called_once()
        self.assertIn("unconfirmed 1", self.command("check")[1])
        self.assertEqual(relay.claim(self.db, "steer")["message"], "steer")

    def test_early_notice_and_named_expiry_survive_restart(self):
        self.status.return_value = "offline"
        self.accept("A"*65 + "private tail")
        relay.dispatch_pending(self.db)
        with self.db:
            self.db.execute("update jobs set created=created-120")
        relay.reminders(self.db)
        self.restart()
        relay.reminders(self.db)
        self.assertEqual(self.row("select count(*) from outbox where kind='delay'"), (1,))
        with self.db:
            self.db.execute("update jobs set created=created-800")
        relay.reminders(self.db)
        self.restart()
        relay.reminders(self.db)
        rows = self.db.execute("select body from outbox where kind='expiry'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertIn("A"*60, rows[0][0])
        self.assertNotIn("A"*61, rows[0][0])
        self.assertIn("unavailable", rows[0][0])
        self.assertFalse(self.row("select 1 from jobs"))
        self.status.side_effect = None
        relay.dispatch_pending(self.db)
        self.submit.assert_not_called()

    def test_submitted_unclaimed_and_claimed_expiry(self):
        self.accept("unclaimed")
        self.accept("claimed")
        relay.dispatch_pending(self.db)
        key = relay.claim(self.db, "claimed")["id"]
        with self.db:
            self.db.execute("update jobs set created=created-7300")
            self.db.execute("update delivery set sent_at=sent_at-7300")
        relay.reminders(self.db)
        self.assertEqual(self.row("select count(*) from outbox where kind='expiry'"), (1,))
        self.assertIn("unclaimed", self.row("select body from outbox where kind='expiry'")[0])
        relay.reply(self.db, key, "done")

    def test_crash_after_telegram_send_does_not_repeat(self):
        self.command("notify", stdin="once")
        self.send.side_effect = SystemExit
        with self.assertRaises(SystemExit):
            relay.deliver(self.db, {})
        self.restart()
        self.send.side_effect = None
        relay.deliver(self.db, {})
        self.assertEqual(sum("once" in c.args[1] for c in self.send.call_args_list), 1)
        self.assertTrue(self.row("select 1 from outbox where stage='uncertain'"))

    def test_400_progress_chunk_does_not_suppress_final(self):
        self.accept("job")
        key = relay.claim(self.db, "job")["id"]
        relay.reply(self.db, key, "x"*2500, True)
        relay.reply(self.db, key, "final")
        self.send.side_effect = [relay.Rejected(), None, None, None]
        relay.deliver(self.db, {})
        relay.deliver(self.db, {})
        self.assertEqual(self.send.call_count, 4)
        self.assertIn("final", self.send.call_args_list[2].args[1])
        self.assertIn("rejected", self.send.call_args_list[3].args[1])
        self.assertEqual(self.row("select count(*) from outbox where stage='rejected'"), (1,))

    def test_preconnect_failure_retries_named_expiry(self):
        self.accept("delayed request")
        with self.db:
            self.db.execute("update jobs set created=created-905")
        relay.reminders(self.db)
        self.send.side_effect = [relay.NotSent(), None]
        relay.deliver(self.db, {})
        self.restart()
        relay.deliver(self.db, {})
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("delayed request", self.send.call_args.args[1])
        self.assertFalse(self.row("select 1 from outbox"))

    def test_legacy_upgrade_once_without_retyping(self):
        self.db.executescript("""
            create table live_route(stamp);
            create table deferred(id,sent);
            create table monitor_queue(span,sent);
            create table outgoing(seq,id,body);
            create table rejected(id);
            insert into jobs values('old',unixepoch(),'before',null,0);
            insert into requests values('old','before',null);
            insert into deferred values('old',1);
            insert into monitor_queue values('1-2',1);
            insert into outgoing values(1,'old','existing');
        """)
        relay.upgrade(self.db)
        relay.upgrade(self.db)
        relay.dispatch_pending(self.db)
        relay.dispatch_monitor(self.db)
        self.submit.assert_called_once()
        self.assertIn("1-2", self.submit.call_args.args[1])
        self.assertEqual(relay.claim(self.db, "before")["id"], "old")
        self.assertEqual(self.row("select count(*) from outbox"), (1,))

    def test_long_turn_and_late_claim(self):
        self.accept("long")
        relay.dispatch_pending(self.db)
        with self.db:
            self.db.execute("update jobs set created=created-4000")
            self.db.execute("update delivery set sent_at=sent_at-4000")
        relay.reminders(self.db)
        self.assertTrue(self.row("select 1 from outbox where kind='delay'"))
        self.assertEqual(json.loads(self.command("pending")[1]), "long")
        self.assertEqual(relay.claim(self.db, "long")["message"], "long")

    def test_bounded_transient_retries_only_for_telegram(self):
        self.command("notify", stdin="hello")
        self.send.side_effect = [relay.ServerFailure(), TimeoutError(), None]
        for _ in range(3):
            relay.deliver(self.db, {})
        self.assertEqual(self.send.call_count, 3)
        self.assertFalse(self.row("select 1 from outbox"))
        self.command("notify", stdin="failed")
        self.send.side_effect = TimeoutError
        for _ in range(8):
            relay.deliver(self.db, {})
        self.assertEqual(self.row("select count(*) from outbox where stage='uncertain'"), (2,))
        self.assertEqual(self.send.call_count, 9)

    def test_each_step_isolated_and_repeated_failure_alerted_once(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            steps = [stack.enter_context(patch.object(relay, name, side_effect=RuntimeError))
                     for name in ("poll", "dispatch_pending", "reminders", "dispatch_monitor", "deliver")]
            stack.enter_context(patch.object(relay.time, "sleep"))
            stack.enter_context(patch("builtins.print"))
            failures = {}
            for _ in range(5):
                relay.cycle(self.db, {}, failures)
            self.assertEqual([step.call_count for step in steps], [5]*5)
        self.assertEqual(self.row("select count(*) from outbox"), (4,))

    def test_route_intent_survives_crash_and_pending_is_scoped(self):
        import routing as r
        r.save(self.home/"enrolled-gpt.json", r.profile("gpt", "t44"))
        self.accept("previous")
        switch = self.message("/route\ngpt")
        with patch.object(r, "save", side_effect=SystemExit), self.assertRaises(SystemExit):
            relay.incoming(self.db, switch, 7)
        self.restart()
        relay.apply_route(self.db)
        self.assertEqual(r.selection()["provider"], "gpt")
        self.assertIsNone(json.loads(self.command("pending")[1]))
        self.accept("/claude\nwrong")
        self.assertIsNone(json.loads(self.command("pending")[1]))
        self.accept("/gpt\nright")
        self.assertEqual(json.loads(self.command("pending")[1]), "right")
        self.assertEqual(self.row("select count(*) from jobs"), (2,))

    def test_old_digest_blocks_stale_repetition(self):
        import hashlib
        with self.db:
            (self.home/"enrolled-claude.json").write_text(
                json.dumps(dict(provider="claude", session="former", pane="t42")))
            self.db.execute("insert into used_prompts values(?)",
                            (hashlib.sha256(b"claude:former\0continue").digest(),))
        relay.upgrade(self.db)
        self.accept("continue")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "continue")
        shown = json.loads(self.command("pending")[1])
        self.assertEqual(relay.claim(self.db, shown)["message"], "continue")

    def test_no_destination_starvation(self):
        import routing as r
        for n in range(25):
            self.accept("offline " + str(n))
        r.save(r.SELECT, r.profile("gpt", "t98"))
        self.accept("online")
        self.status.side_effect = lambda pane: "offline" if pane == "t42" else "working"
        relay.dispatch_pending(self.db)
        self.submit.assert_called_once_with("t98", relay.PREFIX + "online")
        self.assertEqual(self.row("select count(*) from delivery where receipt=1 and reason!=''"), (25,))
        self.assertEqual(self.row("select count(*) from outbox"), (26,))

    def test_reconcile_monitor_ack_after_crash_and_late_warning(self):
        self.command("monitor", "1-2", "CLAUDE")
        relay.dispatch_monitor(self.db)
        with self.db:
            self.db.execute("update monitor set created=created-1800")
        relay.dispatch_monitor(self.db)
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.row("select count(*) from outbox"), (1,))
        (self.home/relay.HANDLED).write_text("2")
        self.command("monitor", "3-5", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_count, 2)
        self.assertIn("3-5", self.submit.call_args.args[1])

    def test_new_monitor_lines_and_rotation(self):
        self.command("monitor", "1-3", "CLAUDE")
        self.command("monitor", "1-5", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertIn("1-5", self.submit.call_args.args[1])
        self.command("monitor", "1-7", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertIn("1-7", self.submit.call_args.args[1])
        with self.db:
            self.db.execute("update monitor set stage='uncertain'")
        self.command("monitor", "8-9", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertIn("1-9", self.submit.call_args.args[1])
        (self.home/relay.HANDLED).write_text("4")
        self.command("inbox-reset")
        self.assertEqual(relay.acknowledged(), 0)
        self.assertFalse(self.row("select 1 from monitor"))
        self.assertFalse(self.row("select 1 from outbox"))

    def test_single_poller_lock(self):
        with (self.home/"relay.lock").open("a") as lock:
            relay.fcntl.flock(lock, relay.fcntl.LOCK_EX | relay.fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                relay.serve(self.db)

    def test_all_chunks_retained_and_status_counts(self):
        body = "a"*2000 + " "*2000 + "tail"
        with self.db:
            relay.queue(self.db, body)
        self.assertEqual("".join(row[0] for row in self.db.execute("select body from outbox order by seq")), body)
        self.accept("claim")
        relay.claim(self.db, "claim")
        result = self.command("check")[1]
        self.assertIn("claimed 1", result)
        self.assertIn("waiting 3", result)

    def test_actual_http_classification_and_owner_mismatch(self):
        def fake(status):
            with patch.object(relay.http.client, "HTTPSConnection") as client:
                client.return_value.getresponse.return_value.status = status
                fixtures.REAL_API({"token": "example"}, "sendMessage")
        for status, error in ((400, relay.Rejected), (429, relay.NotSent), (503, relay.ServerFailure)):
            with self.assertRaises(error):
                fake(status)
        with patch.object(relay, "api", return_value={"chat": {"id": 8}}), self.assertRaises(ValueError):
            fixtures.REAL_SEND({"owner_id": 7}, "incorrect")

    def test_crash_before_exec_separate_pickup_one_claim(self):
        self.accept("first\nsecond")
        key, = self.row("select id from jobs")
        with self.db:
            self.db.execute("update delivery set stage='sending',sent_at=unixepoch()")
        self.restart()
        relay.dispatch_pending(self.db)
        self.status.return_value = "offline"
        relay.dispatch_recovery(self.db)
        self.submit.assert_not_called()
        self.status.return_value = "working"
        relay.dispatch_recovery(self.db)
        self.restart()
        relay.dispatch_recovery(self.db)
        self.submit.assert_called_once()
        pane, control = self.submit.call_args.args
        self.assertEqual(pane, "t42")
        self.assertIn("recover-request " + key, control)
        self.assertNotIn("first", control)
        result = json.loads(self.command("recover-request", key)[1])
        self.assertEqual(result["message"], "first\nsecond")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "first ↵ second")
        with self.assertRaises(ValueError):
            self.command("recover-request", key)

    def test_slow_batch_warning_preempts_backlog(self):
        for n in range(24):
            self.accept("slow " + str(n))
        clock = [0]
        def slow(*args):
            clock[0] += 12
            with self.db:
                self.db.execute("update jobs set created=created-12")
            raise TimeoutError
        self.submit.side_effect = slow
        sent = []
        self.send.side_effect = lambda pair, body: sent.append((clock[0], body))
        with patch.object(relay.time, "monotonic", side_effect=lambda: clock[0]), patch.object(relay, "poll"):
            for _ in range(9):
                relay.cycle(self.db, {}, {})
        self.assertEqual(self.submit.call_count, 9)
        self.assertTrue(any(t <= 120 and "slow 23" in body for t, body in sent))
        self.assertTrue(any(t <= 120 and "slow 0" in body for t, body in sent))

    def test_status_scoped_even_when_pane_reused(self):
        self.accept("one")
        self.accept("two")
        relay.claim(self.db, "one")
        result = relay.report_status(self.db, dict(provider="gpt", pane="t42"))
        self.assertIn("Waiting 0", result)
        self.assertIn("claimed 0", result)

    def test_legacy_ready_only(self):
        self.accept("probe")
        with self.db:
            self.db.execute("update jobs set test=1")
        key = relay.claim(self.db, "probe")["id"]
        with self.assertRaises(ValueError):
            relay.reply(self.db, key, "anything")
        with self.assertRaises(ValueError):
            relay.reply(self.db, key, "READY", True)
        relay.reply(self.db, key, "READY")

    def test_recovery_commands_in_foreman_skill(self):
        skill = Path(__file__).with_name("SKILL.md").read_text()
        description = skill.split("---", 2)[1]
        self.assertIn("Relay interrupted", description)
        for command in ("recover-request KEY", "unfinished"):
            self.assertRegex(skill, r'python3 -IB .*foremen_telegram[.]py"? ' + command + r'\n')
        self.assertIn("`match`", skill)

    def test_offline_backlog_precedes_new_message(self):
        self.accept("earlier")
        self.status.return_value = "offline"
        relay.dispatch_pending(self.db)
        self.accept("later")
        self.status.return_value = "working"
        relay.dispatch_pending(self.db)
        self.assertEqual([c.args[1] for c in self.submit.call_args_list],
                         [relay.PREFIX + "earlier", relay.PREFIX + "later"])

    def test_recovery_missing_cli_then_restart(self):
        self.accept("original")
        with self.db:
            self.db.execute("update delivery set stage='sending',sent_at=unixepoch()")
        self.restart()
        self.submit.side_effect = FileNotFoundError
        relay.dispatch_recovery(self.db)
        self.restart()
        self.submit.side_effect = None
        relay.dispatch_recovery(self.db)
        relay.dispatch_recovery(self.db)
        self.assertEqual(self.submit.call_count, 2)
        for call in self.submit.call_args_list:
            self.assertIn("recover-request", call.args[1])
            self.assertNotIn(relay.PREFIX + "original", call.args[1])
        key, = self.row("select id from jobs")
        self.assertEqual(json.loads(self.command("recover-request", key)[1])["message"], "original")

    def test_full_cycle_33_due_alerts(self):
        self.status.return_value = "offline"
        for n in range(33):
            self.accept(f"pending-{n:02d} " + "x"*55)
        with self.db:
            self.db.execute("update jobs set created=created-92")
        elapsed = [92]
        def tick(seconds):
            elapsed[0] += seconds
        self.send.side_effect = lambda *_: tick(1)
        with patch.object(relay.time, "monotonic", side_effect=lambda: elapsed[0]), patch.object(
                relay, "poll", side_effect=lambda *_: tick(4)):
            relay.cycle(self.db, {}, {})
        bodies = " ".join(c.args[1] for c in self.send.call_args_list)
        for n in range(33):
            self.assertIn(f"pending-{n:02d}", bodies)
        self.assertLessEqual(elapsed[0], 120)
        self.assertFalse(self.row("select 1 from outbox where kind='delay'"))

    def test_stale_ack_after_replacement(self):
        inbox = self.home/"inbox-foreman.log"
        inbox.write_text("old\n"*3)
        self.command("monitor", "1-3", "CLAUDE")
        relay.dispatch_monitor(self.db)
        inbox.write_text("new\n"*3)
        self.command("inbox-reset")
        self.command("monitor", "1-3", "CLAUDE")
        relay.dispatch_monitor(self.db)
        with self.assertRaises(ValueError):
            self.command("handled", "3")
        token = self.submit.call_args.args[1].split()[-1]
        self.assertEqual(relay.acknowledged(), 0)
        self.command("handled", "3", token)
        self.assertEqual(relay.acknowledged(), 3)
        self.command("inbox-reset")
        with self.assertRaises(ValueError):
            self.command("handled", "3", token)

    def test_upgrade_after_profiles_replaced(self):
        import hashlib
        import routing as r
        old = dict(provider="claude", session="removed", pane="t42")
        r.SELECT.write_text(json.dumps(old))
        with self.db:
            self.db.execute("insert into used_prompts values(?)",
                            (hashlib.sha256(b"claude:removed\0older").digest(),))
        r.save(r.SELECT, r.profile("claude", "t77"))
        relay.upgrade(self.db)
        self.accept("older")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "older")

    def test_missing_profiles_import_from_backup(self):
        import hashlib
        backup = self.home/"pre-direct-backup"
        backup.mkdir()
        (backup/"enrolled-gemini.json").write_text(json.dumps(dict(provider="gemini", session="past")))
        with self.db:
            self.db.execute("insert into used_prompts values(?)",
                            (hashlib.sha256(b"gemini:past\0previous").digest(),))
        relay.upgrade(self.db)
        self.accept("previous")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "previous")
        self.assertEqual(relay.claim(self.db, json.loads(self.command("pending")[1]))["message"], "previous")

    def test_sql_failure_after_reservation_recovers_without_restart(self):
        self.accept("db fault")
        self.db.executescript("""
            create temp trigger fail_wait before update of stage on delivery
            when new.stage='waiting' begin select raise(abort,'temporary'); end;
        """)
        self.submit.side_effect = FileNotFoundError
        with self.assertRaises(sqlite3.IntegrityError):
            relay.dispatch_pending(self.db)
        self.db.execute("drop trigger fail_wait")
        self.submit.side_effect = None
        with patch.object(relay, "poll"):
            for _ in range(2):
                relay.cycle(self.db, {}, {})
        self.assertEqual(self.submit.call_count, 2)
        self.assertIn("recover-request", self.submit.call_args.args[1])
        self.assertEqual(self.row("select stage from delivery"), ("uncertain",))
        self.assertEqual(relay.claim(self.db, "db fault")["message"], "db fault")

    def test_expiry_withdraws_undelivered_receipt(self):
        self.status.return_value = "offline"
        self.accept("obsolete")
        relay.dispatch_pending(self.db)
        self.send.side_effect = relay.NotSent
        relay.deliver(self.db, {})
        self.send.reset_mock()
        self.send.side_effect = None
        with self.db:
            self.db.execute("update jobs set created=created-901")
        relay.reminders(self.db)
        relay.deliver(self.db, {})
        self.send.assert_called_once()
        self.assertIn("obsolete", self.send.call_args.args[1])

    def test_warning_with_all_slow_steps(self):
        self.accept("long wait")
        relay.dispatch_pending(self.db)
        with self.db:
            self.db.execute("update jobs set created=created-58")
        age = [58]
        received = []
        def advance(seconds):
            age[0] += seconds
            with self.db:
                self.db.execute("update jobs set created=created-?", (seconds,))
        def send(pair, body):
            advance(15)
            if "long wait" in body:
                received.append(age[0])
        self.send.side_effect = send
        with patch.object(relay.time, "monotonic", side_effect=lambda: age[0]), patch.object(
                relay, "poll", side_effect=lambda *_: advance(15)), patch.object(
                relay, "dispatch_monitor", side_effect=lambda *_: advance(15)), patch.object(
                relay, "dispatch_recovery", side_effect=lambda *_: advance(15)):
            for _ in range(2):
                relay.cycle(self.db, {}, {})
        self.assertEqual(len(received), 1)
        self.assertLessEqual(received[0], 120)

    def test_fast_claim_preserves_successful_ack(self):
        self.accept("fast")
        relay.dispatch_pending(self.db)
        key = relay.claim(self.db, "fast")["id"]
        self.assertEqual(self.row("select job from outbox where kind='receipt'"), (key,))
        relay.deliver(self.db, {})
        self.send.assert_called_once()

    def test_recovery_before_same_pane_dispatch(self):
        self.accept("first")
        with self.db:
            self.db.execute("update delivery set stage='sending',sent_at=unixepoch()")
        self.restart()
        self.accept("second")
        with patch.object(relay, "poll"):
            relay.cycle(self.db, {}, {})
        self.assertIn("recover-request", self.submit.call_args_list[0].args[1])
        self.assertEqual(self.submit.call_args_list[1].args[1], relay.PREFIX + "second")

    def test_bad_profiles_do_not_stall_polling(self):
        import routing as r
        for invalid in (None, [], {"pane": 42}, {"provider": [], "pane": "t1"},
                        {"provider": "claude", "pane": "t1"}):
            (self.home/"enrolled-gpt.json").write_text(json.dumps(invalid))
            self.accept("/route gpt")
            self.assertEqual(r.selection()["provider"], "claude")
            self.assertEqual(self.row("select id from cursor"), (self.uid,))
        self.assertEqual(self.row("select count(*) from outbox"), (5,))
        r.SELECT.write_text("null")
        self.accept("no route")
        self.assertEqual(self.row("select id from cursor"), (6,))
        self.assertEqual(self.row("select count(*) from outbox"), (6,))

    def test_poison_update_rolls_back_partial_job_and_continues(self):
        updates = [self.message("bad"), self.message("next")]
        original = relay.enqueue
        def fail_once(db, text, config):
            original(db, text, config)
            if text == "bad":
                raise relay.MalformedUpdate("invalid input")
        with patch.object(relay, "api", return_value=updates), patch.object(relay, "enqueue", side_effect=fail_once):
            for _ in range(2):
                relay.poll(self.db, {"owner_id": 7})
                self.assertEqual(self.row("select id from cursor"), (0,))
                self.restart()
            relay.poll(self.db, {"owner_id": 7})
        self.restart()
        self.assertIn("bad", self.row("select body from outbox")[0])
        self.assertEqual(self.row("select id from cursor"), (2,))
        self.assertEqual(self.db.execute("select question from jobs").fetchall(), [("next",)])
        self.assertEqual(self.row("select count(*) from outbox"), (1,))

    def test_one_warning_for_33_slow_sends(self):
        self.status.return_value = "offline"
        for n in range(33):
            self.accept(f"job-{n:02d} " + "🌐"*55)
        with self.db:
            self.db.execute("update jobs set created=created-75")
        age = [75]
        warnings = []
        def advance(seconds):
            age[0] += seconds
        def slow(pair, text):
            advance(14)
            if "job-" in text:
                warnings.append((age[0], text))
        self.send.side_effect = slow
        with patch.object(relay.time, "monotonic", side_effect=lambda: age[0]), patch.object(
                relay, "poll", side_effect=lambda *_: advance(4)):
            relay.cycle(self.db, {}, {})
        self.assertEqual(len(warnings), 1)
        elapsed, body = warnings[0]
        self.assertLessEqual(elapsed, 120)
        self.assertLessEqual(len(body.encode("utf-16-le")), 8192)
        for n in range(33):
            self.assertIn(f"job-{n:02d}", body)
        self.assertFalse(self.row("select 1 from outbox where kind='delay'"))

    def test_failed_recovery_blocks_only_its_pane(self):
        import routing as r
        self.accept("first")
        with self.db:
            self.db.execute("update delivery set stage='sending',sent_at=unixepoch()")
        self.restart()
        self.accept("second")
        r.save(r.SELECT, r.profile("gemini", "t55"))
        self.accept("other")
        self.submit.side_effect = [FileNotFoundError(), None]
        with patch.object(relay, "poll"):
            relay.cycle(self.db, {}, {})
        self.assertEqual(self.submit.call_count, 2)
        self.assertIn("recover-request", self.submit.call_args_list[0].args[1])
        self.assertEqual(self.submit.call_args_list[1].args, ("t55", relay.PREFIX + "other"))
        self.assertEqual(self.row("select count(*) from delivery where stage='waiting'"), (1,))

    def test_transient_sqlite_update_preserves_batch(self):
        updates = [self.message("first"), self.message("second")]
        with patch.object(relay, "api", return_value=updates):
            with patch.object(relay, "enqueue", side_effect=sqlite3.OperationalError("busy")):
                relay.poll(self.db, {"owner_id": 7})
            self.assertEqual(self.row("select id from cursor"), (0,))
            self.restart()
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.db.execute("select question from jobs order by rowid").fetchall(),
                         [("first",), ("second",)])
        self.assertEqual(self.row("select id from cursor"), (2,))

    def test_route_save_failure_retains_rest_of_batch(self):
        import routing as r
        r.save(self.home/"enrolled-gpt.json", r.profile("gpt", "t55"))
        updates = [self.message("/route gpt"), self.message("follow")]
        with patch.object(relay, "api", return_value=updates):
            with patch.object(r, "save", side_effect=OSError("temporary")):
                with self.assertRaises(OSError):
                    relay.poll(self.db, {"owner_id": 7})
            self.assertEqual(self.row("select id from cursor"), (0,))
            self.restart()
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.row("select provider,pane,question from delivery join jobs using(id)"),
                         ("gpt", "t55", "follow"))

    def test_deadlines_between_slow_status_updates(self):
        self.accept("late")
        relay.dispatch_pending(self.db)
        with self.db:
            self.db.execute("update jobs set created=created-74")
        age = [74]
        received = []
        def slow(pane):
            age[0] += 2.9
            self.db.execute("update jobs set created=created-3")
            return "working"
        self.status.side_effect = slow
        self.send.side_effect = lambda _, text: received.append(age[0]) if "late" in text else None
        with patch.object(relay, "api", return_value=[self.message("/status") for _ in range(21)]):
            failures = {}
            relay.cycle(self.db, {"owner_id": 7}, failures)
            self.assertFalse(failures)
        self.assertEqual(len(received), 1)
        self.assertLessEqual(received[0], 120)

    def test_combined_warnings_keep_separate_budgets(self):
        self.send.side_effect = TimeoutError
        for text, attempts in (("earlier", 2), ("later", 1)):
            self.accept(text)
            with self.db:
                self.db.execute("update jobs set created=created-90 where question=?", (text,))
            relay.reminders(self.db)
            for _ in range(attempts):
                relay.deliver(self.db, {})
        self.assertEqual(self.db.execute("select stage from outbox where kind='delay' order by seq").fetchall(),
                         [("uncertain",), ("ready",)])
        self.assertEqual(self.row("select attempts from outbox where kind='delay' and stage='ready'"), (1,))

    def test_storage_outage_never_consumes_or_repeats_notice(self):
        updates = [self.message("keep"), self.message("following")]
        with patch.object(relay, "api", return_value=updates):
            with patch.object(relay, "enqueue", side_effect=sqlite3.OperationalError("locked")):
                for _ in range(5):
                    relay.poll(self.db, {"owner_id": 7})
                    self.restart()
                self.assertEqual(self.row("select id from cursor"), (0,))
                self.assertEqual(self.row("select count(*) from outbox"), (1,))
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.row("select count(*) from jobs"), (2,))

    def test_route_read_outage_never_uses_old_selection(self):
        import routing as r
        r.save(self.home/"enrolled-gpt.json", r.profile("gpt", "t55"))
        updates = [self.message("/route gpt"), self.message("follow")]
        original = r.selection
        def unavailable(provider=None):
            if provider:
                raise OSError("temporary")
            return original()
        with patch.object(relay, "api", return_value=updates):
            with patch.object(r, "selection", side_effect=unavailable):
                for _ in range(5):
                    relay.poll(self.db, {"owner_id": 7})
            self.assertEqual(self.row("select id from cursor"), (0,))
            self.assertEqual(self.row("select count(*) from outbox"), (1,))
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.row("select provider from delivery"), ("gpt",))

    def test_claim_during_timeout_supersedes_failure_receipt(self):
        self.accept("received")
        def claimed(*args):
            relay.claim(self.db, "received")
            raise TimeoutError()
        self.submit.side_effect = claimed
        relay.dispatch_pending(self.db)
        self.assertFalse(self.row("select 1 from outbox"))
        self.assertEqual(self.row("select stage from delivery"), ("submitted",))

    def test_deadline_checked_between_outgoing_calls(self):
        self.accept("due first")
        self.accept("due next")
        with self.db:
            self.db.execute("update jobs set created=created-74")
            self.db.execute("update jobs set created=created-1 where question='due first'")
            relay.queue(self.db, "routine")
        def slow(pair, body):
            with self.db:
                self.db.execute("update jobs set created=created-11")
        self.send.side_effect = slow
        relay.reminders(self.db)
        relay.deliver(self.db, {})
        self.assertIn("due next", self.send.call_args_list[1].args[1])

    def test_route_write_outage_keeps_cursor_and_alerts_once(self):
        import routing as r
        r.save(self.home/"enrolled-gpt.json", r.profile("gpt", "t55"))
        updates = [self.message("/route gpt"), self.message("after")]
        failures = {}
        with patch.object(relay, "api", return_value=updates), patch.object(relay.time, "sleep"), patch("builtins.print"):
            with patch.object(r, "save", side_effect=OSError("temporary")):
                for _ in range(5):
                    relay.cycle(self.db, {"owner_id": 7}, failures)
            self.assertEqual(self.row("select id from cursor"), (0,))
            self.assertFalse(self.row("select 1 from jobs"))
            self.send.assert_called_once()
            relay.cycle(self.db, {"owner_id": 7}, failures)
            self.assertEqual(self.row("select id from cursor"), (2,))
            self.assertEqual(self.row("select provider from delivery"), ("gpt",))

    def test_malformed_text_retried_then_skipped_once(self):
        updates = [self.message({"invalid": True}), self.message("next")]
        with patch.object(relay, "api", return_value=updates):
            for _ in range(2):
                relay.poll(self.db, {"owner_id": 7})
                self.assertEqual(self.row("select id from cursor"), (0,))
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.row("select id from cursor"), (2,))
        self.assertEqual(self.row("select count(*) from outbox"), (1,))
        self.assertEqual(self.row("select question from jobs"), ("next",))

    def test_unexpected_error_releases_following_updates_after_three(self):
        updates = [self.message("broken request"), self.message("good request")]
        original = relay.enqueue
        def broken(db, text, config):
            if text == "broken request":
                raise TypeError("unexpected shape")
            return original(db, text, config)
        with patch.object(relay, "api", return_value=updates), patch.object(relay, "enqueue", side_effect=broken):
            for _ in range(2):
                relay.poll(self.db, {"owner_id": 7})
                self.assertEqual(self.row("select id from cursor"), (0,))
            relay.poll(self.db, {"owner_id": 7})
        self.assertEqual(self.row("select id from cursor"), (2,))
        self.assertIn("broken request", self.row("select body from outbox")[0])
        self.assertEqual(self.row("select question from jobs"), ("good request",))

    def test_monitor_includes_filtered_gap_after_scan_and_retarget(self):
        import routing as r
        (self.home/relay.HANDLED).write_text("1739")
        (self.home/"inbox-foreman.log").write_text("ignored\n"*1759)
        self.command("monitor", "1757-1757", "CLAUDE")
        relay.dispatch_monitor(self.db)
        self.assertIn("1740-1757", self.submit.call_args.args[1])
        self.restart()
        r.save(r.SELECT, r.profile("gemini", "t98"))
        self.command("monitor", "1759-1759", "GEMINI")
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_args.args[0], "t98")
        self.assertIn("1740-1759", self.submit.call_args.args[1])
        self.command("handled", "1759")
        self.assertEqual(relay.acknowledged(), 1759)
        self.assertEqual(self.command("monitor", "1757-1757", "GEMINI")[0], 0)
        self.assertFalse(self.row("select 1 from monitor"))

    def test_dispatch_repairs_preexisting_gap_and_keeps_alert_age(self):
        (self.home/relay.HANDLED).write_text("3")
        self.command("monitor","4-7","CLAUDE")
        with self.db:
            self.db.execute("update monitor set span='7-7',stage='submitted',retry_at=unixepoch()+300")
        age = self.row("select created from monitor")
        relay.dispatch_monitor(self.db)
        self.assertIn("4-7", self.submit.call_args.args[1])
        self.assertEqual(self.row("select created from monitor"), age)

    def test_time_only_report_uses_previous_day_over_midnight(self):
        import datetime
        inbox = self.home/"inbox-foreman.log"
        inbox.write_text("23:55 WIB | worker | DONE | example\n")
        now = datetime.datetime(2026,1,1,17,5,tzinfo=datetime.timezone.utc).timestamp()
        with patch.object(relay.time, "time", return_value=now):
            self.assertEqual(relay.report_time(1), now - 600)
