import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_providers as fixtures
import foremen_telegram as relay
import routing as r

STATUS, SUBMIT = r.status, r.submit


class Transport(fixtures.Fixture):
    def test_actual_transport_argv_no_screen_or_identity_gate(self):
        # Public-safe excerpts of observed layout. No transcript or identity.
        screens = ("❯\u00a0\n" + "─"*216 + "\n  Opus 5.5 | effort medium | ctx 0% | 7d 10%\n"
                   "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage",
                   "  ⏵⏵ bypass permissions on · 1 shell · esc to interrupt · ↓ to manage",
                   "› Different placeholder", "❯ unfinished draft", "Allow? 1. yes 2. no", "")
        with patch.object(r, "status", STATUS), patch.object(r, "submit", SUBMIT), patch.object(
            subprocess, "check_output") as get, patch.object(subprocess, "run") as run, patch.object(
                subprocess, "Popen") as start:
            for provider in r.PROVIDERS:
                for pane in ("t42", "w2:p9"):
                    r.save(r.SELECT, r.profile(provider, pane))
                    for i, screen in enumerate(screens):
                        state = ("idle", "working", "working", "working", "blocked", "done")[i]
                        get.return_value = json.dumps(dict(
                            status=dict(state=state, app="changed"), pid=i, screen=screen,
                            result=dict(pane=dict(agent_status=state)))).encode()
                        start.return_value.returncode = 0
                        start.return_value.communicate.return_value = (json.dumps({"started": True, "status": state}), None)
                        text = f"Question {self.uid}"
                        self.accept(text)
                        relay.dispatch_pending(self.db)
                        get.assert_called_once()
                        self.assertIn("get", get.call_args.args[0])
                        transport = start if pane == "t42" else run
                        transport.assert_called_once()
                        cmd = transport.call_args.args[0]
                        self.assertEqual(cmd[-1], relay.PREFIX + text)
                        self.assertIn(pane, cmd)
                        if pane == "t42":
                            self.assertIn("--force", cmd)
                        self.assertEqual(self.row("select stage from delivery order by rowid desc")[0], "submitted")
                        self.assertIn("send" if pane == "t42" else "run", cmd)
                        run.reset_mock()
                        start.reset_mock()
                        get.reset_mock()

    def test_failed_status_waits_and_negative_start_is_uncertain(self):
        self.status.side_effect = OSError
        self.accept("force")
        with patch.object(r, "submit", SUBMIT), patch.object(subprocess, "Popen") as run:
            relay.dispatch_pending(self.db)
            run.assert_not_called()
            self.status.side_effect = None
            run.return_value.returncode = 0
            run.return_value.communicate.return_value = (b'{"started":false}', None)
            relay.dispatch_pending(self.db)
            relay.dispatch_pending(self.db)
            run.assert_called_once()
        self.assertEqual(self.row("select stage from delivery"), ("uncertain",))
        self.assertEqual(relay.claim(self.db, "force")["message"], "force")

    def test_malformed_status_waits_on_both_backends(self):
        with patch.object(r, "status", STATUS), patch.object(subprocess, "check_output") as get:
            for pane in ("t42", "w2:p9"):
                r.save(r.SELECT, r.profile("claude", pane))
                for body in (b"null", b"[]", b'{"status":42,"result":{"pane":null}}'):
                    get.return_value = body
                    self.assertEqual(relay.pane_status(pane), "offline")
                    self.accept(str(self.uid))
                    relay.dispatch_pending(self.db)
            self.submit.assert_not_called()
            get.return_value = b'{"status":{"state":"done"},"result":{"pane":{"agent_status":"working"}}}'
            relay.dispatch_pending(self.db)
            self.assertEqual(self.submit.call_count, 6)

    def test_installed_cli_nonzero_until_backend_ready(self):
        stub = self.home/"hc"
        stub.write_text("""#!/bin/bash
if [[ $1 == get ]]; then
    [[ -f $HOME/ready ]] || exit 5
    echo '{"status":{"state":"working"}}'
else
    echo "$6" >> "$HOME/sends"
    [[ -f $HOME/ready ]] || exit 5
    echo '{"started":true,"status":"working"}'
fi
""")
        stub.chmod(0o700)
        subprocess.run(["/usr/bin/bash", "-n", stub], check=True)
        with patch.multiple(r, HC=stub, ENV={"HOME": str(self.home)}, status=STATUS, submit=SUBMIT):
            self.accept("after reboot")
            relay.dispatch_pending(self.db)
            self.assertFalse((self.home/"sends").exists())
            self.assertEqual(self.row("select stage from delivery"), ("waiting",))
            (self.home/"ready").touch()
            relay.recover(self.db)
            relay.dispatch_pending(self.db)
            relay.dispatch_pending(self.db)
        self.assertEqual((self.home/"sends").read_text().splitlines(), [relay.PREFIX + "after reboot"])

    def test_backend_disappears_between_probe_and_submit(self):
        self.accept("recover first")
        self.accept("later")
        self.submit.side_effect = subprocess.CalledProcessError(5, "hc")
        relay.dispatch_pending(self.db)
        self.submit.assert_called_once()
        key, = self.row("select id from delivery where recovery=1")
        self.submit.side_effect = None
        relay.dispatch_recovery(self.db)
        relay.dispatch_pending(self.db)
        self.assertIn("recover-request " + key, self.submit.call_args_list[1].args[1])
        self.assertEqual(self.submit.call_args_list[2].args[1], relay.PREFIX + "later")
        self.assertEqual(json.loads(self.command("recover-request", key)[1])["message"], "recover first")
        with self.assertRaises(ValueError):
            relay.claim(self.db, "recover first")

    def test_missing_selection_reports_and_advances(self):
        r.SELECT.unlink()
        self.accept("unconfigured")
        self.assertIn("No selected pane", self.row("select body from outbox")[0])
        self.assertEqual(self.row("select id from cursor"), (1,))

    def test_draft_timeout_finishes_same_client_once(self):
        self.accept("draft test")
        self.accept("next")
        with patch.object(r, "submit", SUBMIT), patch.object(subprocess, "Popen") as start, patch.dict(
                relay.ACTIVE_SENDS, {}, clear=True):
            process = start.return_value
            process.returncode = 0
            success = (b'{"started":true,"status":"working"}', None)
            process.communicate.side_effect = [subprocess.TimeoutExpired("hc", 12), success, success]
            relay.dispatch_pending(self.db)
            start.assert_called_once()
            process.kill.assert_not_called()
            self.assertEqual(self.row("select count(*) from delivery where stage='waiting'"), (2,))
            self.assertIn("draft", self.row("select body from outbox order by seq")[0])
            relay.dispatch_pending(self.db)
            relay.dispatch_pending(self.db)
            self.assertFalse(relay.ACTIVE_SENDS)
            self.assertEqual([call.args[0][-1] for call in start.call_args_list],
                             [relay.PREFIX + "draft test", relay.PREFIX + "next"])
            self.assertEqual(self.row("select count(*) from delivery where stage='submitted'"), (2,))

    def test_monitor_draft_timeout_retries_silently_until_handled(self):
        (self.home/"inbox-foreman.log").write_text("x\n"*3)
        self.command("monitor", "1-3", "CLAUDE")
        self.submit.side_effect = [subprocess.TimeoutExpired("hc", 12), "working", "working"]
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.row("select stage from monitor"), ("waiting",))
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.row("select stage from monitor"), ("submitted",))
        with self.db:
            self.db.execute("update monitor set retry_at=0")
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_count, 3)
        self.command("handled", "3")
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_count, 3)
        self.assertFalse(self.row("select 1 from outbox"))

    def test_one_alert_from_oldest_report_across_extension_and_restart(self):
        import datetime
        (self.home/"inbox-foreman.log").write_text("2026-01-01 07:00 WIB | AS9 | DONE | sample\n"*4)
        start = datetime.datetime(2026,1,1,tzinfo=datetime.timezone.utc).timestamp()
        r.save(r.SELECT, r.profile("gemini","t42"))
        with patch.object(relay.time, "time", return_value=start+1799) as clock:
            self.command("monitor","1-2","GEMINI")
            self.submit.side_effect = OSError
            relay.dispatch_monitor(self.db)
            with self.db:
                self.db.execute("update monitor set stage='sending'")
            relay.recover(self.db)
            self.command("monitor","1-3","GEMINI")
            relay.dispatch_monitor(self.db)
            self.assertFalse(self.row("select 1 from outbox"))
            clock.return_value = start+1800
            relay.dispatch_monitor(self.db)
            self.command("monitor","1-4","GEMINI")
            relay.dispatch_monitor(self.db)
            relay.recover(self.db)
            relay.dispatch_monitor(self.db)
            self.assertEqual(self.db.execute("select body from outbox").fetchall(),
                             [("Gemini Foreman hasn't read worker reports for 30 min. Check the Foreman pane.",)])
            self.command("handled", "4")
            self.assertFalse(self.row("select 1 from outbox"))

    def test_draft_restart_uses_atomic_pickup_without_retyping(self):
        self.accept("waiting on a draft")
        with patch.object(r, "submit", SUBMIT), patch.object(subprocess, "Popen") as start, patch.dict(
                relay.ACTIVE_SENDS, {}, clear=True):
            start.return_value.communicate.side_effect = subprocess.TimeoutExpired("hc", 12)
            relay.dispatch_pending(self.db)
            relay.recover(self.db, startup=False)
            self.assertEqual(self.row("select stage,client_wait from delivery"), ("waiting",1))
        relay.recover(self.db)
        relay.dispatch_pending(self.db)
        relay.dispatch_recovery(self.db)
        self.submit.assert_called_once()
        self.assertIn("recover-request", self.submit.call_args.args[1])
        self.assertNotIn("waiting on a draft", self.submit.call_args.args[1])

    def test_monitor_alert_delivery_error_never_generates_plumbing(self):
        self.command("monitor", "1-2", "CLAUDE")
        with self.db:
            self.db.execute("update monitor set created=created-1801")
        self.status.return_value = "offline"
        relay.dispatch_monitor(self.db)
        self.send.side_effect = TimeoutError()
        relay.deliver(self.db, {})
        relay.recover(self.db)
        relay.dispatch_monitor(self.db)
        relay.deliver(self.db, {})
        self.send.assert_called_once()
        self.assertEqual(self.row("select count(*) from outbox where kind!='monitor'"), (0,))

    def test_monitor_retargets_extension_and_dispatch_preserving_clock(self):
        self.command("monitor", "1-2", "CLAUDE")
        relay.dispatch_monitor(self.db)
        with self.db:
            self.db.execute("update monitor set created=created-1801")
        created, = self.row("select created from monitor")
        r.save(self.home/"enrolled-gemini.json", r.profile("gemini","t98"))
        self.accept("/route gemini")
        self.command("monitor", "3-4", "GEMINI")
        self.assertEqual(self.row("select span,provider,pane,created from monitor"),
                         ("1-4", "gemini", "t98", created))
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_args.args[0], "t98")
        self.assertIn("Gemini", self.row("select body from outbox where kind='monitor'")[0])
        r.save(r.SELECT, r.profile("gpt","t77"))
        relay.dispatch_monitor(self.db)
        self.assertEqual(self.submit.call_args.args[0], "t77")
        self.assertIn("1-4", self.submit.call_args.args[1])
        self.assertEqual(self.row("select count(*) from outbox where kind='monitor'"), (1,))
        self.assertIn("GPT", self.row("select body from outbox where kind='monitor'")[0])

    def test_draft_client_cancelled_before_expiry(self):
        self.accept("expires")
        key, = self.row("select id from jobs")
        with patch.object(r, "submit", SUBMIT), patch.object(subprocess, "Popen") as start, patch.dict(
                relay.ACTIVE_SENDS, {}, clear=True):
            proc = start.return_value
            proc.communicate.side_effect = [subprocess.TimeoutExpired("hc",12), (b"",None)]
            proc.poll.return_value = None
            proc.kill.side_effect = lambda: self.assertEqual(self.row("select question from jobs"), ("expires",))
            relay.dispatch_pending(self.db)
            self.assertIn(key, relay.ACTIVE_SENDS)
            with self.db:
                self.db.execute("update jobs set created=created-901")
            relay.reminders(self.db)
            proc.kill.assert_called_once()
            self.assertFalse(relay.ACTIVE_SENDS)
            self.assertFalse(self.row("select 1 from jobs"))
            self.assertTrue(self.row("select 1 from outbox where kind='expiry'"))
