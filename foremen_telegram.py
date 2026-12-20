"""Private Foreman Telegram relay. Run with python3 -IB."""

import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time
import unicodedata
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routing
from routing import (
    CODEX,
    HERDR,
    PROVIDERS,
    caller_key,
    footer_digest,
    herdr,
    pinned,
    require,
    route,
    selection,
    session_key,
)
from select_foreman import save

HOME = Path.home()
BASE = HOME / ".config/foreman-telegram-relay"
SKILL = Path(__file__).with_name("SKILL.md")
PREFIX = "[Telegram] Q: "
TEST_QUESTION = "Connectivity test"
HELP = "Message GPT Foreman as you would in herdr. Follow your local authorization rules. /status checks availability. Keep secrets out of chat."
TEST = "GPT Foreman is connected. The test request was verified."


class RelayError(ValueError):
    """Only fixed, non-sensitive reasons may be shown to the caller."""


def diagnostic(exc):
    if isinstance(exc, RelayError):
        return str(exc)
    # Never log exception messages, tool arguments, Telegram content or tokens.
    tb = exc.__traceback__
    location = "relay"
    while tb:
        code = tb.tb_frame.f_code
        if code.co_name != "require" and Path(code.co_filename).name in (
            "routing.py",
            "foremen_telegram.py",
        ):
            location = f"{code.co_name}:{tb.tb_lineno}"
        tb = tb.tb_next
    return f"{type(exc).__name__} at {location}"


def verified_read(fn, *args, **kwargs):
    # A pane may be transitioning between states. Retry observations only.
    for attempt in range(2):
        try:
            return fn(*args, **kwargs)
        except (ValueError, KeyError, OSError, subprocess.SubprocessError):
            if attempt:
                raise
            time.sleep(0.15)


def label():
    return PROVIDERS[selection()["provider"]][2] + " Foreman"


def ready(config, state):
    pane = config["pane"]
    kind = PROVIDERS[config["provider"]][0]
    if routing.desktop(pane):
        require(state in ("idle", "done"))
        current, _, _, observed = routing.desktop_binding(config)
        require((current, observed) == (pane, state))
        return
    agent = herdr("agent", "get", pane)["agent"]
    require(agent["pane_id"] == pane and agent["agent"] == kind and agent["agent_status"] == state)
    if config["provider"] == "gemini" or agent.get("agent_session"):
        session = agent.get("agent_session") or {}
        require(session.get("agent") == kind and session.get("value") == config["session"])
    if "interactive_ready" in agent:
        require(agent["interactive_ready"] is True)
    else:
        flags = json.loads(
            subprocess.check_output(
                [HERDR, "agent", "explain", pane, "--json"],
                env={"HOME": str(HOME), "PATH": "/usr/bin:/bin"},
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        )
        require(
            flags["visible_idle"] is (state != "working")
            and flags["visible_working"] is (state == "working")
            and flags["visible_blocker"] is False
            and flags["screen_detection_skipped"] is False
            and flags["skip_state_update"] is False
        )


def verified_pane(thread, stamp):
    config = selection()
    require(config["provider"] != "gpt" and session_key(config) == thread)
    target, pane, current, state = route()
    require((target, current) == (thread, stamp) and state in ("idle", "done"))
    ready(dict(config, pane=pane), state)
    require(footer_digest(pane, config["lines"]) == config["footer"])
    return pane


def desktop_submit(thread, pane, stamp, text):
    require(routing.desktop(pane))
    require(text.startswith(PREFIX) or re.fullmatch(r"Inbox monitor: review lines \d+-\d+", text))
    # Check the original lease including process, terminal creation and boot
    # after reading the footer. An address and idle status alone are reusable.
    current, target, fresh, state = route()
    require((current, target, fresh) == (thread, pane, stamp))
    require(state in ("idle", "done"))
    # hc 0.1.23 supports --if idle and working only. Never force a dialog.
    guard = ["--if", "idle"] if state == "idle" else []
    routing.hc("send", *guard, pane, "--", text, timeout=8)


def native_submit(pane, text):
    subprocess.run(
        ["/usr/bin/bash", Path(__file__).with_name("relay_once.sh"), pane, text],
        env={"HOME": str(HOME), "PATH": "/usr/bin:/bin"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=5,
    )


def verify_steer(thread, pane, stamp):
    config = selection()
    require(config["provider"] == "claude" and session_key(config) == thread)
    if not routing.desktop(pane):
        ready(dict(config, pane=pane), "working")
    require(route() == (thread, pane, stamp, "working"))
    require(footer_digest(pane, config["lines"], claude_working=True) == config["footer"])


def dispatch_pending(db, stamp, *, expected_id=None):
    # Only one unaccepted prompt at a time. Mark before submission, never retry
    # an ambiguous timeout. A matching claim is the only acceptance signal.
    if selection()["provider"] == "gpt":
        return
    thread, live_pane, current, status = verified_read(route, notifying=True)
    steering = status == "working" and selection()["provider"] == "claude"
    if current != stamp or (not steering and status not in ("idle", "done")):
        return
    with db:
        db.execute("begin immediate")
        live(db, stamp)
        pending = db.execute(
            """select j.id,d.sent,r.display,j.question from jobs j join requests r using(id)
            join job_threads t using(id) join deferred d using(id)
            where t.thread=? and j.answer is null and r.claimed is null
            and j.created>unixepoch()-900 order by j.rowid limit 1""",
            (thread,),
        ).fetchone()
        monitor = db.execute(
            "select span,sent from monitor_queue where thread=? and stamp=?", (thread, stamp)
        ).fetchone()
        # An immediate receipt must refer only to the newly stored job.
        # Older work and monitor prompts stay with the regular poll loop.
        if expected_id is not None and (not pending or pending[0] != expected_id):
            return
        # An unacknowledged inbox prompt is never resubmitted. Only hold
        # later Telegram traffic briefly while herdr observes the turn.
        if pending and (pending[1] or (monitor and monitor[1] > time.time() - 30)):
            return
        if not pending and (steering or not monitor or monitor[1]):
            return
        key = pending[0] if pending else None
        config = selection()
        try:
            if steering:
                pane = live_pane
                verify_steer(thread, pane, stamp)
            else:
                if footer_digest(live_pane, config["lines"]) != config["footer"]:
                    return
                pane = verified_pane(thread, stamp)
            live(db, stamp)
        except (ValueError, KeyError, subprocess.SubprocessError, OSError):
            # Settings, permission dialogs and partial redraws are transient.
            # Keep the request pending until the empty composer is verified.
            return
        if pending:
            # Send exactly the display that match() will consume. A queued
            # tag from an earlier version must keep that original identity.
            display, question = pending[2:]
            tag = f"[request {key}]"
            rendered = terminal_display(question)
            if display != tag and (not rendered or display not in (rendered, tag + " " + rendered)):
                return
            db.execute("update deferred set sent=1 where id=?", (key,))
        else:
            db.execute("update monitor_queue set sent=unixepoch() where thread=?", (thread,))
    try:
        text = PREFIX + display if pending else "Inbox monitor: review lines " + monitor[0]
        if steering:
            # Recheck after commit. Only a failure BEFORE invoking the transport can
            # release the reservation. A timeout may mean Enter was sent.
            try:
                live(db, stamp)
                verify_steer(thread, pane, stamp)
            except (ValueError, KeyError, subprocess.SubprocessError, OSError):
                with db:
                    db.execute("update deferred set sent=0 where id=?", (key,))
                return
            if routing.desktop(pane):
                routing.hc("send", "--if", "working", pane, "--", text, timeout=8)
            else:
                native_submit(pane, text)
        elif routing.desktop(pane):
            require(verified_pane(thread, stamp) == pane)
            live(db, stamp)
            desktop_submit(thread, pane, stamp, text)
        else:
            native_submit(pane, text)
        return status
    except Exception:
        if not pending:
            with db:
                queue_notice(db, "Check the Foreman inbox. Monitor submission was not confirmed.")
            return
        with db:
            changed = db.execute(
                """update jobs set question='',answer='' where id=?
                and answer is null and id in (select id from requests where claimed is null)""",
                (key,),
            )
            if changed.rowcount:
                queue_notice(
                    db, "Could not confirm submission. Check the Foreman pane before resending."
                )
                return "notice"
            # A manual pickup can race a failed transport. Never report
            # successful submission based on a claim alone.
            if db.execute("select 1 from requests where id=? and claimed is not null", (key,)).fetchone():
                return "claimed"
            return "uncertain"


def caller(thread, notifying=False):
    current, pane, stamp, _ = verified_read(route, notifying=notifying)
    require(thread == current and routing.caller_pane() == pane)
    return stamp


def disconnect(db):
    with db:
        db.execute("begin immediate")
        db.execute("delete from live_route")
        canceled = db.execute("""update jobs set question='',answer='' where answer is null
            and id in (select id from requests where claimed is null)
            returning test""").fetchall()
        if any(test == 0 for (test,) in canceled):
            queue_notice(
                db,
                "Reconnection canceled one or more unaccepted requests. "
                "Check current status before resending.",
            )


def live(db, stamp):
    row = db.execute("select stamp,heartbeat from live_route where singleton=1").fetchone()
    if not row:
        raise RelayError("Relay is reconnecting. No active heartbeat.")
    saved, when = row
    if saved != stamp:
        raise RelayError("Foreman route changed.")
    if not 0 <= time.clock_gettime(time.CLOCK_BOOTTIME) - when < 25:
        raise RelayError("Relay heartbeat expired.")


def heartbeat(db, stamp):
    with db:
        db.execute(
            "insert or replace into live_route values(1,?,?)",
            (stamp, time.clock_gettime(time.CLOCK_BOOTTIME)),
        )


def local_queue(thread, message):
    subprocess.run(
        [CODEX, "queue", "--thread", thread, "--message", message],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=12,
    )


def empty_composer(screen):
    lines = [s.strip() for s in screen.splitlines()[-12:]]
    prompts = [n for n, line in enumerate(lines) if line.startswith("›")]
    if not prompts:
        return False
    i = prompts[-1]
    footer = lines[i + 1 :]
    return (
        lines[i] == "› Ask Codex to do anything"
        and 2 <= len(footer) <= 4
        and footer[0] == ""
        and footer[1].lower().startswith("gpt-")
        and all(not line or line.endswith("? for shortcuts") for line in footer[2:])
        and any("esc to interrupt" in line.lower() for line in lines[:i])
    )


def steer(thread, pane, stamp, key):
    if routing.desktop(pane):
        require(empty_composer(routing.desktop_screen(pane)))
        require(route() == (thread, pane, stamp, "working"))
        routing.hc("send", "--if", "working", pane, "--", PREFIX + f"[request {key}]", timeout=8)
        return
    (agent,) = [a for a in herdr("agent", "list")["agents"] if a["pane_id"] == pane]
    require(
        agent["agent"] == "codex"
        and agent["interactive_ready"] is True
        and agent["agent_status"] == "working"
    )
    env = {"HOME": str(HOME), "PATH": "/usr/bin:/bin"}
    require(route() == (thread, pane, stamp, "working"))
    screen = subprocess.check_output(
        [HERDR, "pane", "read", pane, "--source", "visible", "--format", "text"],
        text=True,
        env=env,
        stderr=subprocess.DEVNULL,
        timeout=2,
    )
    require(empty_composer(screen))
    subprocess.run(
        [
            "/usr/bin/bash",
            Path(__file__).with_name("relay_once.sh"),
            pane,
            PREFIX + f"[request {key}]",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=4,
    )


def api(pair, method, **data):
    c = http.client.HTTPSConnection("api.telegram.org", timeout=15)
    try:
        c.request(
            "POST",
            "/bot" + pair["token"] + "/" + method,
            json.dumps(data),
            {"Content-Type": "application/json"},
        )
        r = c.getresponse()
        if r.status == 400 and method == "sendMessage":
            raise ValueError("Telegram rejected message")
        if r.status != 200:
            raise RuntimeError(f"HTTP {r.status}")
        result = json.load(r)["result"]
        if method == "getWebhookInfo":
            result["server_time"] = int(parsedate_to_datetime(r.getheader("Date")).timestamp())
        return result
    finally:
        c.close()


def send(pair, text):
    result = api(
        pair,
        "sendMessage",
        chat_id=pair["owner_id"],
        text=text,
        protect_content=True,
        link_preview_options={"is_disabled": True},
    )
    if result["chat"]["id"] != pair["owner_id"]:
        raise ValueError()


def question(update, owner):
    m = update.get("message", {})
    chat = m.get("chat", {})
    user = m.get("from", {})
    if not (
        chat.get("type") == "private"
        and chat.get("id") == user.get("id") == owner
        and user.get("is_bot") is False
    ):
        return "", "unauthorized"
    if (
        any(
            k in m
            for k in (
                "forward_origin",
                "via_bot",
                "sender_business_bot",
                "sender_chat",
                "business_connection_id",
            )
        )
        or not m.get("text", "").strip()
    ):
        return "", "unsupported"
    # Telegram timestamps use whole seconds and its clock can lead the laptop.
    if not -30 <= time.time() - m.get("date", 0) <= 600:
        return "", "timestamp"
    return m["text"].strip(), "accepted"


def quoted_json(text):
    # Keep one JSON string. Escape invisible formatting and skill mentions.
    return "".join(
        json.dumps(ch)[1:-1] if unicodedata.category(ch) in ("Cf", "Zl", "Zp", "Cc") else ch
        for ch in json.dumps(text, ensure_ascii=False)
    ).replace("$", r"\u0024")


def setup(db):
    db.execute(
        "create table if not exists monitor_queue(thread text primary key,span text,stamp text,sent integer)"
    )
    db.execute(
        "create table if not exists deferred(id text primary key,sent integer not null default 0)"
    )
    db.execute(
        "create table if not exists live_route(singleton integer primary key, stamp text, heartbeat real)"
    )
    db.execute(
        "create table if not exists jobs(id text primary key,created integer,question text,answer text,test integer)"
    )
    db.execute("create table if not exists job_threads(id text primary key,thread text not null)")
    db.execute(
        "create table if not exists requests(id text primary key,display text,claimed integer)"
    )
    db.execute("create table if not exists used_prompts(digest blob primary key)")
    db.execute("create table if not exists outgoing(seq integer primary key,id text,body text)")
    db.execute("create table if not exists rejected(id text primary key)")


def queue_notice(db, body):
    key = "notice-" + secrets.token_hex(8)
    body = label() + "\n" + body
    for i in range(0, len(body), 2000):
        if body[i : i + 2000].strip():
            db.execute("insert into outgoing(id,body) values(?,?)", (key, body[i : i + 2000]))


def notify(db, thread, body):
    if not body:
        raise RelayError("Notification body is empty.")
    with db:
        db.execute("begin immediate")
        live(db, caller(thread, notifying=True))
        queue_notice(db, body)
    print("Notification queued")


def visible_question(text):
    return bool(text) and not (
        len(text) > 900
        or "$" in text
        or "[telegram]" in text.lower()
        or text.startswith("[request ")
        or any(
            c not in "\n\t" and unicodedata.category(c) in ("Cf", "Cc", "Zl", "Zp") for c in text
        )
    )


def terminal_display(text):
    # Neither CLI guarantees bracketed paste. Keep the entire message in a
    # single submission and hash the rendered display to prevent collisions.
    if not visible_question(text) or re.search(r"\t|(?:^|\s)@\S", text):
        return ""
    return text.replace("\n", " ↵ ")


def reserve_display(db, thread, text, key):
    # A queued prompt must never match a future repetition of the same instruction.
    digest = hashlib.sha256((thread + "\0" + text).encode()).digest()
    if not visible_question(text):
        return f"[request {key}]"
    if db.execute("insert or ignore into used_prompts values(?)", (digest,)).rowcount:
        return text
    return f"[request {key}] " + text


def enqueue(db, q, stamp, test=False, *, immediate=False):
    if not SKILL.is_file():
        raise ValueError()
    thread, pane, current, status = route()
    require(current == stamp)
    native = selection()["provider"] != "gpt"
    key = secrets.token_hex(8)
    q = TEST_QUESTION if test else q
    with db:
        db.execute("begin immediate")
        live(db, stamp)
        # Use the stable conversation for duplicate detection across native
        # process restarts. Claim authorization still uses the full binding.
        scope = thread.rsplit(":", 1)[0] if native else thread
        # Native prompts are submitted through a terminal. Keep control
        # keystrokes and client file mentions out of the input editor.
        rendered = terminal_display(q) if native else q
        show = status in ("idle", "done") or selection()["provider"] == "claude"
        display = (
            reserve_display(db, scope, rendered, key)
            if show and rendered
            else f"[request {key}]"
        )
        db.execute("insert into jobs values(?,unixepoch(),?,null,?)", (key, q, int(test)))
        db.execute("insert into job_threads values(?,?)", (key, thread))
        db.execute("insert into requests values(?,?,null)", (key, display))
        if native:
            db.execute("insert into deferred(id) values(?)", (key,))
    if native:
        if immediate:
            try:
                outcome = dispatch_pending(db, stamp, expected_id=key)
            except (ValueError, KeyError, subprocess.SubprocessError, OSError):
                outcome = None
            if outcome:
                return outcome
            # A manual pickup may win between commit and dispatch. Only a
            # durable, unclaimed, unsent job earns a queue receipt.
            claimed, sent, finished = db.execute("""
                select claimed, sent, answer is not null from deferred
                join jobs using(id) join requests using(id) where id=?
            """, (key,)).fetchone()
            if claimed is not None:
                return "claimed"
            if sent or finished:
                return "uncertain"
        return "pending"
    try:
        target, current_pane, checked, state = route()
        require(target == thread and checked == stamp and current_pane == pane)
        live(db, stamp)
        if state == "working":
            if status != "working":
                with db:
                    db.execute(
                        "update requests set display=? where id=?", (f"[request {key}]", key)
                    )
            steer(thread, pane, stamp, key)
        else:
            require(state in ("idle", "done"))
            local_queue(thread, PREFIX + display)
    except Exception:
        with db:
            db.execute(
                """update jobs set question='',answer='' where id=? and answer is null
                          and id in (select id from requests where claimed is null)""",
                (key,),
            )
        raise
    print("Steer submitted" if state == "working" else "Queued question", flush=True)
    return state


def claim(db, thread, display):
    with db:
        db.execute("begin immediate")
        live(db, caller(thread))
        rows = db.execute(
            """select j.id,j.question,j.test from jobs j
            join job_threads t on t.id=j.id join requests r on r.id=j.id
            where t.thread=? and r.display=? and r.claimed is null and j.answer is null
            and j.created>unixepoch()-900""",
            (thread, display),
        ).fetchall()
        if len(rows) != 1:
            raise RelayError(
                "No unique pending match. Request expired, canceled, already claimed or incorrect."
            )
        ((key, q, test),) = rows
        if (
            db.execute(
                "update requests set claimed=unixepoch(),display='' where id=? and claimed is null",
                (key,),
            ).rowcount
            != 1
        ):
            raise ValueError()
    return {"id": key, "test": bool(test), "message": q}


def reply(db, thread, key, answer, progress=False):
    if not thread or not answer or not re.fullmatch("[0-9a-f]{16}", key):
        raise ValueError()
    with db:
        db.execute("begin immediate")
        ((test,),) = db.execute(
            """select test from jobs where id=? and answer is null
            and id in (select t.id from job_threads t join requests r on t.id=r.id
            where thread=? and r.claimed is not null)""",
            (key, thread),
        ).fetchall()
        if test and (progress or answer != "READY"):
            raise ValueError()
        body = TEST.replace("GPT Foreman", label()) if test else label() + "\n" + answer
        for i in range(0, len(body), 2000):
            chunk = body[i : i + 2000]
            if chunk.strip():
                db.execute("insert into outgoing(id,body) values(?,?)", (key, chunk))
        if not progress:
            db.execute("update jobs set question='',answer='' where id=?", (key,))


ROUTE_USAGE = "Send /route to see the current Foreman. Switch with /route gemini, /route gpt or /route claude."


def target_profile(provider):
    config = selection(provider)
    identity, state = routing.selected_foreground(config)
    require(state in ("done", "idle"))
    if provider != "gpt":
        config = dict(config, pane=identity[1])
        ready(config, state)
        require(footer_digest(config["pane"], config["lines"]) == config["footer"])
    return config


def switch_route(db, provider, batch_end=None):
    # Called only inside the paired owner's poll loop. No Telegram input is
    # interpreted as an executable, pane, prompt, file path or session ID.
    old = selection()
    try:
        target = target_profile(provider)
    except Exception:
        return False, PROVIDERS[provider][2] + " Foreman is unavailable or busy. Route unchanged."
    if session_key(old) == session_key(target):
        return False, label() + " is already selected."
    with db:
        db.execute("begin immediate")
        if (
            db.execute("select 1 from jobs where answer is null limit 1").fetchone()
            or db.execute(
                "select 1 from outgoing where id not in (select id from rejected) limit 1"
            ).fetchone()
            or db.execute(
                "select 1 from monitor_queue where thread=? limit 1", (session_key(old),)
            ).fetchone()
        ):
            return (
                False,
                "Finish pending requests, inbox reviews and replies first. Route unchanged.",
            )
        try:
            _, state = routing.selected_foreground(old)
        except (ValueError, OSError, subprocess.SubprocessError):
            return False, "Cannot verify the current session. Use local recovery. Route unchanged."
        if state in ("working", "blocked"):
            return False, "Current Foreman is busy. Route unchanged."
        try:
            require(selection() == old and target_profile(provider) == target)
        except Exception:
            return False, "The target changed. Route unchanged."
        db.execute("delete from live_route")
        if batch_end is not None:
            db.execute("update cursor set id=? where id<?", (batch_end, batch_end))
        save(routing.SELECT, dict(target, generation=secrets.token_hex(16)))
    return True, "Selected " + PROVIDERS[provider][
        2
    ] + " Foreman. Check /status before sending work."


def handle(db, pair, text, stamp):
    if text in ("/start", "/help"):
        return send(pair, HELP.replace("GPT Foreman", label()) + " " + ROUTE_USAGE)
    if text in ("/status", "/route"):
        usage = " " + ROUTE_USAGE if text == "/route" else ""
        try:
            require(stamp and route()[2] == stamp)
        except Exception:
            return send(pair, label() + " unavailable." + usage)
        return send(pair, label() + " available." + usage)
    prefix, _, rest = text.partition(" ")
    if text.startswith("/"):
        if prefix[1:] != selection()["provider"] or not rest.strip():
            return send(pair, "Active route is " + label() + ". Check /status before resending.")
        text = rest.strip()
    try:
        require(stamp)
        recipient = label()
        state = enqueue(db, text, stamp, immediate=True)
    except Exception:
        return send(
            pair,
            "Could not confirm submission. Check for a draft or dialog before repeating an action.",
        )
    if state == "claimed":
        return send(pair, "Already claimed by " + recipient + ".")
    if state == "uncertain":
        return send(pair, "Could not confirm submission. Check the Foreman pane before resending.")
    if state == "notice":
        return  # The durable outbox already holds the one uncertainty notice.
    if state == "pending":
        return send(pair, "Queued for " + recipient + ".")
    if state == "working":
        return send(pair, "Steering request submitted to " + recipient + ".")
    return send(pair, "Sent to " + recipient + ".")


def deliver(db, pair):
    for seq, key, chunk in db.execute("""select seq,id,body from outgoing
            where id not in (select id from rejected) order by seq limit 4""").fetchall():
        try:
            send(pair, chunk)
        except ValueError:
            # Quarantine a malformed reply without blocking later requests.
            with db:
                db.execute("insert or ignore into rejected values(?)", (key,))
            print("Reply rejected", flush=True)
            break
        except Exception as e:
            print("Reply deferred", type(e).__name__, flush=True)
            break
        with db:
            db.execute("delete from outgoing where seq=?", (seq,))
        print(
            "Notification delivered" if key.startswith("notice-") else "Answer delivered",
            flush=True,
        )
    with db:
        expired = db.execute("""update jobs set question='',answer='' where answer is null
            and created<=unixepoch()-900 and id in (select id from requests where claimed is null)
            returning test""").fetchall()
        db.execute("delete from jobs where created<unixepoch()-900 and answer=''")
        db.execute("delete from deferred where id not in (select id from jobs)")
        db.execute("delete from job_threads where id not in (select id from jobs)")
        db.execute("delete from requests where id not in (select id from jobs)")
    for (is_test,) in expired:
        if not is_test:
            send(pair, "The request expired before Foreman accepted it.")


def snapshot():
    try:
        return verified_read(route)[2]
    except Exception:
        return None


def poll(db, pair, previous):
    stamp = snapshot()
    if previous and stamp and stamp == previous[0]:
        try:
            live(db, stamp)
        except ValueError:
            previous = None
    if not previous or stamp != previous[0]:
        disconnect(db)
        previous = None
    if not previous or previous[1] is None:
        info = api(pair, "getWebhookInfo")
        require(not info["url"] and snapshot() == stamp)
        cutover = info["server_time"]
        require(type(cutover) is int and cutover > 0)
    else:
        cutover = previous[1]
    if stamp:
        if previous:
            live(db, stamp)
        heartbeat(db, stamp)
    offset = db.execute("select id from cursor").fetchone()[0] + 1
    updates = api(pair, "getUpdates", offset=offset, timeout=4, allowed_updates=["message"])
    if snapshot() != stamp:
        disconnect(db)
        return None  # Leave cursor for the next poll under a fresh cutoff.
    if stamp:
        live(db, stamp)
    route_attempt = False
    for u in updates:
        with db:
            if not db.execute(
                "update cursor set id=? where id<?", (u["update_id"], u["update_id"])
            ).rowcount:
                continue
        q, reason = question(u, pair["owner_id"])
        print("Inbound", reason, flush=True)
        if route_attempt and q and q not in ("/route", "/status", "/help", "/start"):
            send(pair, "Check /route and send that instruction again.")
            continue
        if q and q.startswith("/route") and q != "/route":
            route_attempt = True
            match = re.fullmatch(r"/route (gemini|gpt|claude)", q)
            if not match:
                send(pair, ROUTE_USAGE)
            elif u["message"]["date"] <= cutover or time.time() - u["message"]["date"] > 60:
                send(pair, "Route command expired or predates reconnection. Send it again.")
            else:
                batch_end = max(item["update_id"] for item in updates)
                changed, answer = switch_route(db, match[1], batch_end)
                if changed and batch_end > u["update_id"]:
                    answer += " Resend any follow-up sent with the switch."
                send(pair, answer)
                if changed:
                    return None
            # Refused changes must not send a follow-up to the wrong Foreman.
            # Reset the cutoff without disconnecting or canceling existing work.
            info = api(pair, "getWebhookInfo")
            require(not info["url"] and type(info["server_time"]) is int)
            cutover = max(cutover, info["server_time"])
            continue
        if (
            q
            and q not in ("/status", "/route", "/help", "/start")
            and (not stamp or u["message"]["date"] <= cutover)
        ):
            send(pair, "Foreman was offline or reconnecting. Please send a new instruction.")
        elif q:
            handle(db, pair, q, stamp)
        elif reason == "unsupported":
            send(pair, "Please type a direct message from your own account.")
        elif reason == "timestamp":
            send(pair, "Message timestamp outside the allowed window. Please send again.")
    if stamp:
        dispatch_pending(db, stamp)
    return stamp, cutover


def recover(db, previous):
    # Network or UI failures are not by themselves evidence of a new owner.
    # Never extend the lease here. Recheck the same live generation and keep
    # the original delivery flags. Refresh the server cutoff on the next poll.
    row = db.execute("select stamp from live_route where singleton=1").fetchone()
    if row and (not previous or previous[0] == row[0]) and snapshot() == row[0]:
        try:
            live(db, row[0])
        except RelayError:
            pass
        else:
            return row[0], None
    disconnect(db)
    return None


def serve(db):
    lock = (BASE / "relay.lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path = BASE / "pair.json"
    check(path, stat.S_ISREG)
    pair = json.loads(path.read_text())
    if (
        not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]{20,}", pair["token"])
        or type(pair["owner_id"]) is not int
        or pair["owner_id"] <= 0
    ):
        raise ValueError()
    bot = api(pair, "getMe")
    webhook = api(pair, "getWebhookInfo")
    if bot["username"] != pair["bot"] or webhook["url"]:
        raise ValueError()
    with db:
        db.execute("create table if not exists identity(bot integer,owner integer)")
        identity = (bot["id"], pair["owner_id"])
        db.execute(
            "insert into identity select ?,? where not exists(select 1 from identity)", identity
        )
        if db.execute("select * from identity").fetchall() != [identity]:
            raise ValueError()
        db.execute("create table if not exists cursor(id integer)")
        db.execute(
            "insert into cursor select ? where not exists(select 1 from cursor)",
            (pair["last_update_id"],),
        )
    disconnect(db)
    previous = None
    print("Polling", flush=True)
    while True:
        try:
            deliver(db, pair)
            previous = poll(db, pair, previous)
        except Exception as e:
            print("Relay retry", diagnostic(e), flush=True)
            previous = recover(db, previous)
            time.sleep(2 if previous else 10)


def check(path, kind):
    st = path.lstat()
    if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError()


MAIL = BASE / "mail"


def acknowledged():
    try:
        return int((MAIL / ".foreman-handled").read_text().strip())
    except FileNotFoundError:
        return 0


def handled(db, thread, line):
    if not re.fullmatch("[1-9][0-9]*", line):
        raise RelayError("Expected a positive inbox line number.")
    with db:
        db.execute("begin immediate")
        stamp = caller(thread, notifying=True)
        live(db, stamp)
        row = db.execute(
            "select span,stamp from monitor_queue where thread=?", (thread,)
        ).fetchone()
        if row and row[1] != stamp:
            raise RelayError("Inbox monitor belongs to a different relay generation.")
        if row and int(line) < int(row[0].split("-")[1]):
            raise RelayError("Review the complete inbox range before acknowledging it.")
        if int(line) > acknowledged():
            # The existing watcher helper checks the actual inbox upper bound.
            subprocess.run(
                ["/usr/bin/bash", Path(__file__).with_name("watch.sh"), "--handled", line, MAIL],
                check=True,
                timeout=5,
            )
        if row:
            db.execute("delete from monitor_queue where thread=? and stamp=?", (thread, stamp))


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args == ["provider"]:
        print(selection()["provider"].upper())
        return
    if args == ["check"]:
        stamp = route()[2]
        with sqlite3.connect((BASE / "relay.sqlite").as_uri() + "?mode=ro", uri=True) as status_db:
            live(status_db, stamp)
        print(label(), "route verified")
        return
    if len(args) == 3 and args[0] == "monitor":
        require(re.fullmatch("[0-9]+-[0-9]+", args[1]))
        check(BASE, stat.S_ISDIR)
        try:
            with sqlite3.connect(BASE / "relay.sqlite") as db:
                db.execute("begin immediate")
                thread, _, stamp, status = route(notifying=True)
                live(db, stamp)
                provider = selection()["provider"]
                require(provider.upper() == args[2])
                # An early acknowledgment may have raced the watcher scan.
                if int(args[1].split("-")[1]) <= acknowledged():
                    sys.exit(0)
                if provider == "gpt":
                    require(status in ("idle", "done"))
                changed = db.execute(
                    """insert into monitor_queue values(?,?,?,0)
                    on conflict(thread) do update set span=excluded.span,stamp=excluded.stamp,sent=0
                    where monitor_queue.stamp!=excluded.stamp""",
                    (thread, args[1], stamp),
                )
                if provider == "gpt" and changed.rowcount:
                    db.execute(
                        "update monitor_queue set sent=unixepoch() where thread=?", (thread,)
                    )
                    try:
                        local_queue(
                            thread,
                            f"Inbox monitor: review lines {args[1]}. Use the telegram-reply skill handled command after review.",
                        )
                    except Exception:
                        queue_notice(
                            db, "Inbox submission uncertain. Review the pending lines locally."
                        )
        except Exception:
            sys.exit(3)
        sys.exit(3)  # Keep the cursor until the selected Foreman acknowledges.
    check(BASE, stat.S_ISDIR)
    db = sqlite3.connect(BASE / "relay.sqlite")
    setup(db)
    if args == ["serve"]:
        return serve(db)
    thread = verified_read(caller_key)
    if args == ["notify"]:
        return notify(db, thread, sys.stdin.read().strip())
    if len(args) == 2 and args[0] == "handled":
        return handled(db, thread, args[1])
    if args == ["pending"]:
        live(db, caller(thread))
        row = db.execute(
            """select r.display from requests r join job_threads t using(id)
            join jobs j using(id) join deferred d using(id) where t.thread=?
            and r.claimed is null and j.answer is null and j.created>unixepoch()-900
            order by j.rowid limit 1""",
            (thread,),
        ).fetchone()
        print(quoted_json(row[0]) if row else "null")
        return
    if args == ["match"]:
        job = claim(db, thread, json.load(sys.stdin))
        print(quoted_json(job))
    elif len(args) == 2 and args[0] in ("reply", "progress"):
        require(thread == pinned())
        caller(thread, notifying=True)
        reply(db, thread, args[1], sys.stdin.read().strip(), progress=args[0] == "progress")
    else:
        raise ValueError()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Relay failed", diagnostic(exc), file=sys.stderr)
        sys.exit(1)
