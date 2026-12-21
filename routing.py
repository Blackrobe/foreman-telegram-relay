"""A local route contains only a provider and a terminal address."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

HOME = Path.home()
BASE = HOME / ".config/foreman-telegram-relay"
HERDR = HOME / ".local/bin/herdr"
HC = HOME / ".local/bin/hc"
SELECT = BASE / "foreman.json"
PROVIDERS = {"claude": "Claude", "gemini": "Gemini", "gpt": "GPT"}
ENV = {"HOME": str(HOME), "PATH": "/usr/bin:/bin"}


def desktop(pane):
    return bool(re.fullmatch(r"t[0-9a-z]+", pane))


def profile(provider, pane):
    if (not isinstance(provider, str) or provider not in PROVIDERS or not isinstance(pane, str)
            or not (desktop(pane) or re.fullmatch(r"w\w+:p\w+", pane))):
        raise ValueError("Invalid route")
    return {"provider": provider, "pane": pane}


def selection(provider=None):
    path = SELECT if provider is None else BASE / f"enrolled-{provider}.json"
    if provider is not None:
        try:
            path.stat()
        except FileNotFoundError as exc:
            raise ValueError("Provider not enrolled") from exc
    obj = json.loads(path.read_bytes())
    if not isinstance(obj, dict) or (provider and obj.get("provider") != provider):
        raise ValueError("Invalid profile")
    return profile(obj.get("provider"), obj.get("pane"))


def save(path, config):
    with tempfile.NamedTemporaryFile(mode="w", dir=BASE, delete=False) as stream:
        json.dump(config, stream)
        stream.flush()
        os.fsync(stream.fileno())
    # Preserve just the legacy deduplication scope before replacing a
    # profile, even when selection precedes the first database migration.
    if path.is_file():
        try:
            old = json.loads(path.read_bytes())
        except ValueError:
            old = {}
        if (isinstance(old, dict) and isinstance(old.get("session"), str)
                and isinstance(old.get("provider"), str) and old["provider"] in PROVIDERS):
            with (BASE / "legacy-scopes.jsonl").open("a") as history:
                history.write(json.dumps([old["provider"], old["session"]]) + "\n")
                history.flush()
                os.fsync(history.fileno())
    os.replace(stream.name, path)


def status(pane):
    # This is a delivery hint only. Never inspect a terminal screen.
    if desktop(pane):
        info = json.loads(subprocess.check_output(
            [HC, "get", "--json", pane], env=ENV, stderr=subprocess.DEVNULL, timeout=3))
        if info.get("state") in ("finished", "lost", "parked"):
            return "offline"
        return (info.get("status") or {}).get("state", "unknown")
    info = json.loads(subprocess.check_output(
        [HERDR, "pane", "get", pane], env=ENV, stderr=subprocess.DEVNULL, timeout=3))
    return info.get("result", {}).get("pane", {}).get("agent_status", "unknown")


class DesktopSend:
    """A slow client can be waiting for a draft or confirming a paste."""

    def __init__(self, cmd):
        self.process = subprocess.Popen(cmd, env=ENV, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def finish(self, timeout):
        try:
            output, _ = self.process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Killing the client drops an unpasted draft wait. Starting a
            # second client risks a duplicate if it already pasted.
            return self
        if self.process.returncode:
            raise subprocess.CalledProcessError(self.process.returncode, [HC, "send"])
        return submitted(output)

    def cancel(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.communicate()


def submitted(output):
    info = json.loads(output)
    if not isinstance(info, dict) or info.get("started") is not True:
        raise ValueError("Start unconfirmed")
    return info.get("status")


def submit(pane, text, *, control=False):
    if desktop(pane):
        cmd = [HC, "send", "--json", "--force", pane, "--", text]
        if not control:
            return DesktopSend(cmd).finish(12)
    else:
        cmd = [HERDR, "pane", "run", pane, text]
    result = subprocess.run(cmd, env=ENV, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=True, timeout=12)
    if desktop(pane):
        return submitted(result.stdout)
