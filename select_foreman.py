"""Local operations only. Never called by the Telegram command parser."""

import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routing as r


def candidate(provider):
    session = os.environ[r.PROVIDERS[provider][1]]
    r.require(r.re.fullmatch(r.UUID, session))
    pane = r.caller_pane()
    config = dict(provider=provider, session=session)
    if r.desktop(pane):
        config["pane"] = pane
        actual, identity, pid, _ = r.desktop_binding(config)
        r.require(actual == pane and r.ancestor(pid))
    else:
        r.require(r.re.fullmatch(r"w\w+:p\w+", pane))
        if provider == "gpt":
            r.require(r.foreground(session)[0][1] == pane)
            return config
        identity, pid, _ = r.native_identity(provider, pane)
        r.require(r.ancestor(pid))
    if provider == "gemini":
        r.require(os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID", session) == session)
    config.update(identity=identity, pane=pane)
    return config


def save(path, config):
    with tempfile.NamedTemporaryFile(mode="w", dir=r.BASE, delete=False) as f:
        json.dump(config, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def stopped():
    for unit in (r.WATCH, r.RELAY):
        r.require(
            r.run(
                "/usr/bin/systemctl", "--user", "show", unit, "-p", "ActiveState", "--value"
            ).strip()
            == "inactive"
        )


def require_drained():
    stopped()
    if not (r.BASE / "relay.sqlite").exists():
        r.require(not r.SELECT.exists())
        return
    with closing(sqlite3.connect((r.BASE / "relay.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        r.require(not db.execute("select 1 from jobs where answer is null limit 1").fetchone())
        r.require(
            not db.execute(
                "select 1 from outgoing where id not in (select id from rejected) limit 1"
            ).fetchone()
        )


def reconcile(ids):
    # Explicit operator reconciliation only. Preserve claimed records for audit.
    # Never resend a reply, execute a request or change worker state.
    stopped()
    with (
        closing(sqlite3.connect((r.BASE / "relay.sqlite").as_uri() + "?mode=rw", uri=True)) as db,
        db,
    ):
        db.execute("begin immediate")
        pending = {key for (key,) in db.execute("select id from jobs where answer is null")}
        if not ids:
            print("Unfinished IDs", *sorted(pending))
            return
        r.require(set(ids) == pending and all(r.re.fullmatch("[0-9a-f]{16}", i) for i in ids))
        stopped()
        db.execute("create table if not exists reconciled(id text primary key,closed integer)")
        db.execute("insert into reconciled select id,unixepoch() from jobs where answer is null")
        db.execute(
            "update requests set display='' where id in (select id from jobs where answer is null)"
        )
        db.execute("update jobs set question='',answer='' where answer is null")
        print("Closed reconciled IDs without replay")


def main(args):
    os.umask(0o077)
    r.require(not r.owned(r.BASE, r.stat.S_ISDIR).st_mode & 0o077)
    if args[:1] == ["reconciled"]:
        return reconcile(args[1:])
    op, provider, *extra = args
    r.require(provider in r.PROVIDERS)
    path = r.BASE / ("candidate-" + provider + ".json")
    if op == "probe" and not extra:
        config = candidate(provider)
        save(path, config)
        print(provider, "candidate verified. Active selection unchanged.")
        return
    r.require(op in ("preview", "select", "enroll"))
    r.require(not r.owned(path, r.stat.S_ISREG).st_mode & 0o077)
    config = json.loads(path.read_text())
    r.require(config["provider"] == provider and r.re.fullmatch(r.UUID, config["session"]))
    if provider != "gpt":
        lines = int(extra[0])
        digest = r.footer_digest(config["pane"], lines)
        config.update(lines=lines, footer=digest)
    identity, status = r.selected_foreground(config)
    r.require(status in ("idle", "done"))
    if provider != "gpt" or r.desktop(config.get("pane", "")):
        r.require(identity[1:3] == (config["pane"], config["identity"]))
    print(provider, identity[1], status, config.get("footer", ""))
    if op in ("select", "enroll"):
        r.require(extra == ([] if provider == "gpt" else [str(lines), digest]))
        if op == "select":
            require_drained()
        r.require(r.selected_foreground(config) == (identity, status))
        save(r.BASE / ("enrolled-" + provider + ".json"), config)
        if op == "enroll":
            print("Enrolled. Active selection unchanged.")
            return
        save(r.SELECT, config)
        print("Selection saved. Services remain stopped.")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:
        sys.exit(
            "No selection made. Check session, idle pane, footer and drained services. "
            + type(exc).__name__
        )
