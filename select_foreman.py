"""probe, preview, enroll or select PROVIDER [PANE]."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routing as r


def main(args):
    os.umask(0o077)
    op, *rest = args
    if op == "reconciled":
        with closing(sqlite3.connect(r.BASE / "relay.sqlite")) as db, db:
            db.execute("begin immediate")
            ids = {key for key, in db.execute("select id from jobs where answer is null")}
            if not rest:
                print("Unfinished IDs", *sorted(ids))
                return
            if set(rest) != ids:
                raise ValueError()
            db.execute("update jobs set question='',answer='' where answer is null")
            db.execute("update requests set display='' where id in (select id from jobs where answer='')")
        return
    provider, *address = rest
    if provider not in r.PROVIDERS or len(address) > 1:
        raise ValueError()
    candidate = r.BASE / f"candidate-{provider}.json"
    if op == "probe":
        pane = address[0] if address else os.getenv("HC_TERMINAL_ID") or os.environ["HERDR_PANE_ID"]
        config = r.profile(provider, pane)
        r.save(candidate, config)
    elif op in ("preview", "enroll", "select"):
        pane = address[0] if address else json.loads(candidate.read_bytes())["pane"]
        config = r.profile(provider, pane)
        if op != "preview":
            r.save(r.BASE / f"enrolled-{provider}.json", config)
        if op == "select":
            r.save(r.SELECT, config)
    else:
        raise ValueError()
    print(op, provider, pane)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:
        sys.exit("Selection failed. Check provider and terminal address. " + type(exc).__name__)
