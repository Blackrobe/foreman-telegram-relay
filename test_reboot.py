import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_providers as fixtures
import foremen_telegram as relay
import routing as r


class Reboot(fixtures.Fixture):
    def test_units_and_fresh_interpreter_after_unavailable_backend(self):
        here = Path(__file__).resolve().parent
        units = list(here.glob("*.service")) + list((here/"systemd").glob("*.service"))
        self.assertEqual(len(units), 2)
        for unit in units:
            for setting in ("Restart=always", "WantedBy=default.target", "ExecStart="):
                self.assertIn(setting, unit.read_text())
        self.status.return_value = "offline"
        self.accept("after restart")
        relay.dispatch_pending(self.db)
        self.submit.assert_not_called()
        # A fresh process uses a temporary home and a disposable hc executable.
        import shutil
        folder = self.home / ".config" / ORIGINAL_BASE.name
        folder.parent.mkdir()
        shutil.copytree(self.home, folder, ignore=shutil.ignore_patterns(".config"))
        bin_dir = self.home/".local/bin"
        bin_dir.mkdir(parents=True)
        stub = bin_dir/"hc"
        stub.write_text("""#!/bin/bash
if [[ $1 == get ]]; then echo '{"status":{"state":"idle"}}'
elif [[ $1 == send && $3 == --force && $4 == t42 ]]; then
  echo sent >> "$HOME/count"
  echo '{"started":true}'
else exit 1
fi
""")
        stub.chmod(0o700)
        subprocess.run(["/usr/bin/bash", "-n", stub], check=True)
        code = ("import runpy,sqlite3; d=runpy.run_path('foremen_telegram.py');"
                "db=sqlite3.connect(d['BASE']/'relay.sqlite');"
                "d['setup'](db);d['recover'](db);d['dispatch_pending'](db);db.close()")
        for _ in range(2):
            subprocess.run([sys.executable, "-IB", "-c", code], cwd=here, env={"HOME": str(self.home)}, check=True)
        self.assertEqual((self.home/"count").read_text().splitlines(), ["sent"])


ORIGINAL_BASE = r.BASE
