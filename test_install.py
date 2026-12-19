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
        with (
            patch.multiple(routing, BASE=self.state, SELECT=self.state / "foreman.json"),
            patch.object(routing, "run", return_value="inactive"),
        ):
            select_foreman.require_drained()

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
