"""Pair a new, dedicated Telegram bot interactively."""

import getpass
import http.client
import json
import os
import pathlib
import re
import secrets
import stat
import time
import warnings


def api(token, method, **params):
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=16)
    try:
        body = json.dumps(params).encode("utf-8")
        conn.request(
            "POST", "/bot" + token + "/" + method, body, {"Content-Type": "application/json"}
        )
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"Telegram rejected {method} (HTTP {response.status}).")
        return json.load(response)["result"]
    finally:
        conn.close()


def pair():
    os.umask(0o077)
    folder = pathlib.Path.home() / ".config/foreman-telegram-relay"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SystemExit("Expected an owner-only config directory.")
    target = folder / "pair.json"
    if target.exists():
        raise SystemExit("Pairing file already exists. No changes made.")
    warnings.simplefilter("error", getpass.GetPassWarning)
    token = getpass.getpass("Paste BotFather token (hidden), then press Enter: ").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", token):
        raise SystemExit("Invalid token format.")
    name = api(token, "getMe")["username"]
    if api(token, "getWebhookInfo")["url"]:
        raise SystemExit("Bot has an existing webhook. Pairing stopped.")
    code = "/pair " + secrets.token_hex(16)
    print(
        f"In Telegram, open @{name} privately and tap Start. Send this within 3 minutes:\n{code}",
        flush=True,
    )
    end = time.monotonic() + 180
    offset = 0
    while time.monotonic() < end:
        for update in api(token, "getUpdates", timeout=8, offset=offset):
            offset = update["update_id"] + 1
            msg = update.get("message", {})
            chat, sender = msg.get("chat", {}), msg.get("from", {})
            if (
                msg.get("text") == code
                and chat.get("type") == "private"
                and not any(
                    k in msg
                    for k in (
                        "forward_origin",
                        "via_bot",
                        "sender_chat",
                        "sender_business_bot",
                        "business_connection_id",
                    )
                )
                and sender.get("is_bot") is False
                and sender["id"] == chat["id"]
                and time.monotonic() < end
            ):
                with target.open("x") as out:
                    json.dump(
                        dict(
                            token=token,
                            owner_id=sender["id"],
                            bot=name,
                            last_update_id=update["update_id"],
                        ),
                        out,
                    )
                print("Paired. Foremen are not connected yet.")
                return
        time.sleep(1)
    raise SystemExit("Pairing expired. Run again.")


if __name__ == "__main__":
    try:
        pair()
    except (Exception, KeyboardInterrupt):
        raise SystemExit("Pairing interrupted or failed. Check terminal access and connectivity.")
