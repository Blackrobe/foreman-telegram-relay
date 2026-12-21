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
            subprocess, "check_output") as get, patch.object(subprocess, "run") as run:
            for provider in r.PROVIDERS:
                for pane in ("t42", "w2:p9"):
                    r.save(r.SELECT, r.profile(provider, pane))
                    for i, screen in enumerate(screens):
                        state = ("idle", "working", "working", "working", "blocked", "done")[i]
                        get.return_value = json.dumps(dict(
                            status=dict(state=state, app="changed"), pid=i, screen=screen,
                            result=dict(pane=dict(agent_status=state)))).encode()
                        run.return_value.stdout = json.dumps({"started": True, "status": state})
                        text = f"Question {self.uid}"
                        self.accept(text)
                        relay.dispatch_pending(self.db)
                        get.assert_called_once()
                        self.assertIn("get", get.call_args.args[0])
                        run.assert_called_once()
                        cmd = run.call_args.args[0]
                        self.assertEqual(cmd[-1], relay.PREFIX + text)
                        self.assertIn(pane, cmd)
                        if pane == "t42":
                            self.assertIn("--force", cmd)
                        self.assertEqual(self.row("select stage from delivery order by rowid desc")[0], "submitted")
                        self.assertIn("send" if pane == "t42" else "run", cmd)
                        run.reset_mock()
                        get.reset_mock()

    def test_failed_status_waits_and_negative_start_is_uncertain(self):
        self.status.side_effect = OSError
        self.accept("force")
        with patch.object(r, "submit", SUBMIT), patch.object(subprocess, "run") as run:
            relay.dispatch_pending(self.db)
            run.assert_not_called()
            self.status.side_effect = None
            run.return_value.stdout = b'{"started":false}'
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
