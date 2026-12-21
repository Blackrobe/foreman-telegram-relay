"""Offline first-run checks with a disposable home and a fake Telegram endpoint."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pair
import routing
import select_foreman


class Install(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.home / ".config/foreman-telegram-relay"
        self.app = self.home / ".local/share/foreman-telegram-relay"
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.enterContext(patch("builtins.print"))
        self.addCleanup(os.umask, os.umask(0o077))
        self.installer = ["/usr/bin/bash", str(Path(__file__).with_name("install.sh"))]

    def test_first_install_is_inert(self):
        subprocess.run(self.installer, capture_output=True, check=True)
        self.assertFalse((self.state / "pair.json").exists())
        self.assertFalse((self.state / "relay.sqlite").exists())
        self.assertFalse((self.home / ".config/systemd/user/default.target.wants").exists())
        self.assertTrue((self.state / "mail/workers.txt").is_file())
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        self.assertNotEqual(subprocess.run(self.installer, capture_output=True).returncode, 0)
        self.assertTrue((self.app / "SKILL.md").is_file())
        with patch.multiple(routing, BASE=self.state, SELECT=self.state / "foreman.json"):
            select_foreman.main(["select", "claude", "t9"])
            self.assertEqual(routing.selection(), {"provider": "claude", "pane": "t9"})

    def test_watcher_inbox_formats_and_filters(self):
        subprocess.run(self.installer, capture_output=True, check=True)
        mail = self.state / "mail"
        (mail / "workers.txt").write_text("worker-1\n")
        inbox = mail / "inbox-foreman.log"
        reports = (
            "2026-01-01 10:00 UTC | worker-1 | CHECKPOINT | private\n"
            "2026-01-01 17:01 WIB | other | DONE | private\n"
            "2026-01-01 17:02 WIB | worker-1 | DONE | private\n"
            "2026-01-01 10:03 UTC | worker-1 | DONE | private\n"
            "2026-01-01 17:04 WIB | worker-1 | WORKER_PROGRESS | private\n"
            "2026-01-01 17:05 WIB | worker-1 | ACK | private\n"
        )
        # End the installed watcher after its first poll.
        (self.app / "foremen_telegram.py").write_text(
            "import sys\nfrom pathlib import Path\n"
            "if sys.argv[1] == 'provider': print('GEMINI')\n"
            "elif sys.argv[1] == 'inbox-reset': Path('reset').touch()\n"
            "else: Path('delivery').write_text(' '.join(sys.argv[1:]))\n"
        )
        sleep = self.home / "sleep"
        sleep.write_text("#!/bin/sh\nexit 42\n")
        sleep.chmod(0o700)
        cursor = mail / ".foreman-watch-pos"
        messages = (
            "2026-01-01 17:06 WIB | worker-1 | PROGRESS | private\n"
            "2026-01-01 17:07 WIB | GPT_FOREMAN | TO_GEMINI_FOREMAN | private\n"
            "2026-01-01 17:08 WIB | GPT_FOREMAN | TO_CLAUDE_FOREMAN | private\n"
        )
        for mode, lines, expected in [
            ("default", reports, "1-5"),
            ("detailed", reports, "3-4"),
            ("default", messages, "2-3"),
            ("detailed", messages, "1-3"),
        ]:
            with self.subTest(mode=mode, expected=expected):
                inbox.write_text(lines)
                if expected != "1-3":
                    cursor.write_text("0\n")
                else:
                    (self.home/"reset").unlink(missing_ok=True)
                    inbox.write_text(lines.replace("17:06", "18:06"))
                delivery = self.home / "delivery"
                delivery.unlink(missing_ok=True)
                result = subprocess.run(
                    ["/usr/bin/bash", self.app / "watch.sh"],
                    cwd=self.home,
                    env=dict(
                        os.environ,
                        PATH=f"{self.home}:/usr/bin:/bin",
                        FOREMAN_WORKER_FILTER=mode,
                    ),
                    timeout=5,
                )
                self.assertEqual(result.returncode, 42)
                self.assertEqual(delivery.read_text(), f"monitor {expected} GEMINI")
                self.assertEqual(cursor.read_text(), f"{len(lines.splitlines())}\n")

        self.assertTrue((self.home/"reset").exists())
        # An earlier scan is not an acknowledgement. A newly eligible
        # report and a direct handoff must both be picked up.
        (mail/".foreman-handled").write_text("2\n")
        cursor.write_text("3\n")
        with inbox.open("a") as stream:
            stream.write("11:00 UTC worker-2 → Claude Foreman | private\n")
        result = subprocess.run(["/usr/bin/bash", self.app/"watch.sh"], cwd=self.home,
                                env=dict(os.environ, PATH=f"{self.home}:/usr/bin:/bin"), timeout=5)
        self.assertEqual(result.returncode, 42)
        self.assertEqual(delivery.read_text(), "monitor 3-4 GEMINI")

    def test_pair_owner_only_and_no_overwrite(self):
        def message(user):
            return dict(
                text="/pair sample",
                chat=dict(type="private", id=user),
                **{"from": dict(id=user, is_bot=False)},
            )

        def fake_api(_, method, **params):
            if method == "getMe":
                return dict(username="example")
            if method == "getWebhookInfo":
                return dict(url="")
            if params["offset"] == 0:
                return [dict(update_id=1, message=dict(message(7), forward_origin={}))]
            self.assertEqual(params["offset"], 2)
            return [dict(update_id=2, message=message(9))]

        with (
            patch.object(pair, "api", fake_api),
            patch.object(pair.getpass, "getpass", return_value="1:" + ("x" * 20)),
            patch.object(pair.secrets, "token_hex", return_value="sample"),
        ):
            pair.pair()
            target = self.state / "pair.json"
            self.assertEqual(json.loads(target.read_text())["owner_id"], 9)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(SystemExit):
                pair.pair()


if __name__ == "__main__":
    unittest.main()
