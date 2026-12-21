"""Single-owner Telegram relay. Use python3 -IB."""
from contextlib import closing
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent))
import routing as r

BASE = r.BASE
MAIL = BASE / "mail"
WATCH = Path(__file__).with_name("watch.sh")
HANDLED = ".foreman-handled"
PREFIX = "[Telegram] Q: "
EXPIRE = 900
WARNING = 75
CLAIM_WINDOW = 7200
MAX_SEND_ATTEMPTS = 3
MAX_UPDATE_FAILURES = 3
# All three callers (pending, claim, reminders) use this single deadline.
DEADLINE = f"""case when stage='waiting' then created+{EXPIRE}
                   else coalesce(sent_at,created)+{CLAIM_WINDOW} end"""
HELP = "Send a message or caption. /status checks delivery. /route selects claude, gemini or gpt."


def label(provider=None):
    return r.PROVIDERS[provider or r.selection()["provider"]] + " Foreman"


class MalformedUpdate(ValueError):
    pass


class ServerFailure(Exception):
    pass


class NotSent(Exception):
    pass


class Rejected(Exception):
    pass


def api(pair, method, **data):
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=15)
    try:
        try:
            conn.connect()
        except OSError as exc:
            raise NotSent() from exc
        conn.request("POST", "/bot" + pair["token"] + "/" + method,
                     json.dumps(data), {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status == 429:
            raise NotSent()
        if response.status == 400 and method == "sendMessage":
            raise Rejected()
        if 500 <= response.status < 600:
            raise ServerFailure()
        if response.status != 200:
            raise RuntimeError()
        return json.load(response)["result"]
    finally:
        conn.close()


def send(pair, text):
    result = api(pair, "sendMessage", chat_id=pair["owner_id"], text=text,
                 protect_content=True, link_preview_options={"is_disabled": True})
    if result["chat"]["id"] != pair["owner_id"]:
        raise ValueError()


def question(update, owner):
    message = update.get("message") or {}
    if not isinstance(message, dict):
        return None
    chat, user = message.get("chat", {}), message.get("from", {})
    if not isinstance(chat, dict) or not isinstance(user, dict):
        return None
    if not (chat.get("type") == "private" and chat.get("id") == user.get("id") == owner
            and user.get("is_bot") is False):
        return None
    text = message.get("text") or message.get("caption")
    if text is not None and not isinstance(text, str):
        raise MalformedUpdate("Invalid Telegram text")
    if text and text.strip():
        return text.strip()
    kind = next((k for k in ("photo", "voice", "video", "audio", "document", "sticker",
                             "animation", "location", "contact", "poll") if k in message), "media")
    return f"[Telegram {kind} received without text. Contents are in the private chat.]"


def setup(db):
    db.executescript("""
        create table if not exists cursor(id integer);
        create table if not exists update_failure(uid integer primary key, failures integer);
        create table if not exists route_change(provider text,pane text);
        create table if not exists route_offset(uid integer);
        create table if not exists inbox_epoch(token text);
        create table if not exists legacy_scope(scope text primary key);
        create table if not exists identity(bot integer,owner integer);
        create table if not exists jobs(id text primary key,created integer,question text,answer text,test integer);
        create table if not exists requests(id text primary key,display text,claimed integer);
        create table if not exists used_prompts(digest blob primary key);
        create table if not exists delivery(
            id text primary key,provider text,pane text,stage text,reason text default '',
            warned integer default 0,receipt integer default 0);
        create table if not exists outbox(
            seq integer primary key autoincrement,job text,kind text,body text,stage text default 'ready');
        create table if not exists monitor(
            singleton integer primary key,span text,provider text,pane text,stage text);
        create table if not exists alert_cursor(singleton integer primary key,inode integer,position integer);
    """)


    with db:
        db.execute("begin immediate")
        for table, field, spec in (("delivery", "sent_at", "integer"),
                                   ("delivery", "recovery", "integer default 0"),
                                   ("delivery", "checked", "integer default 0"),
                                   ("outbox", "attempts", "integer default 0"),
                                   ("monitor", "created", "integer default 0"),
                                   ("monitor", "warned", "integer default 0")):
            if field not in {col[1] for col in db.execute(f"pragma table_info({table})")}:
                db.execute(f"alter table {table} add column {field} {spec}")


def import_scopes(db, directory):
    # Only for historical used_prompts lookups. No runtime identity check.
    def remember(provider, session):
        prefix = "" if provider == "gpt" else provider + ":"
        db.execute("insert or ignore into legacy_scope values(?)", (prefix + session,))

    history = directory / "legacy-scopes.jsonl"
    if history.is_file():
        for line in history.read_text().splitlines():
            try:
                provider, session = json.loads(line)
            except (TypeError, ValueError):
                continue
            if isinstance(provider, str) and provider in r.PROVIDERS and isinstance(session, str):
                remember(provider, session)
    for path in [directory / "foreman.json", *directory.glob("enrolled-*.json"),
                 *directory.glob("candidate-*.json")]:
        if path.is_file():
            try:
                old = json.loads(path.read_bytes())
            except ValueError:
                continue
            if (isinstance(old, dict) and isinstance(old.get("session"), str)
                    and isinstance(old.get("provider"), str) and old["provider"] in r.PROVIDERS):
                remember(old["provider"], old["session"])


def upgrade(db):
    # Old schemas used a lease and a separate queue. Migrate only once,
    # under the poller lock. Do not replay a previously attempted message.
    with db:
        db.execute("begin immediate")
        tables = {name for name, in db.execute("select name from sqlite_master where type='table'")}
        import_scopes(db, BASE)
        for backup in BASE.glob("pre-direct-*"):
            import_scopes(db, backup)
        if "job_threads" in tables:
            for thread, in db.execute("select distinct thread from job_threads"):
                db.execute("insert or ignore into legacy_scope values(?)", (thread.rsplit(":", 1)[0],))
        if "live_route" not in tables:
            return
        config = r.selection()
        dest = (config["provider"], config["pane"])
        db.execute("""insert or ignore into delivery(id, provider, pane, stage)
            select j.id, ?, ?, case when d.sent=0 then 'waiting' else 'submitted' end
            from jobs j left join deferred d on j.id=d.id where j.answer is null""", dest)
        db.execute("""insert into outbox(job,kind,body,stage)
            select id,'legacy',body,case when id in (select id from rejected)
            then 'rejected' else 'ready' end from outgoing order by seq""")
        db.execute("""insert or ignore into monitor(singleton,span,provider,pane,stage,created) select 1,span,?,?,
            case when sent>0 then 'submitted' else 'waiting' end,unixepoch() from monitor_queue""", dest)
        for name in ("live_route", "job_threads", "deferred", "outgoing", "rejected",
                     "monitor_queue", "activation"):
            db.execute(f"drop table if exists {name}")


def authenticate(db, pair):
    bot = api(pair, "getMe")
    if bot["username"] != pair["bot"] or api(pair, "getWebhookInfo")["url"]:
        raise ValueError()
    identity = (bot["id"], pair["owner_id"])
    with db:
        db.execute("begin immediate")
        db.execute("insert into identity select ?,? where not exists(select 1 from identity)", identity)
        if db.execute("select * from identity").fetchall() != [identity]:
            raise ValueError()
        db.execute("insert into cursor select ? where not exists(select 1 from cursor)",
                   (pair["last_update_id"],))


def queue(db, body, job=None, kind="notice"):
    for i in range(0, len(body), 2000):
        chunk = body[i:i+2000]
        db.execute("insert into outbox(job,kind,body) values(?,?,?)", (job, kind, chunk))


def queue_notice(db, body):
    queue(db, label() + "\n" + body)


def quoted_json(value):
    return json.dumps(value, ensure_ascii=True).replace("$", r"\u0024")


def preview(text):
    return " ".join(text.split())[:60]


def reserve_display(db, text, key):
    # Render line breaks without sending extra Enter keys. Reserve the actual
    # visible string across providers so a stale prompt cannot claim a repeat.
    visible = text.replace("\n", " ↵ ").replace("\t", " ⇥ ")
    visible = "".join(c if unicodedata.category(c) not in ("Cc", "Cf", "Zl", "Zp")
                      else " " for c in visible).strip()
    tag = f"[request {key}]"
    if not visible or visible.startswith("[request "):
        return tag + " " + visible if visible else tag
    for scope, in db.execute("select scope from legacy_scope"):
        previous = hashlib.sha256((scope + "\0" + visible).encode()).digest()
        if db.execute("select 1 from used_prompts where digest=?", (previous,)).fetchone():
            return tag + " " + visible
    digest = hashlib.sha256(visible.encode()).digest()
    if db.execute("insert or ignore into used_prompts values(?)", (digest,)).rowcount:
        return visible
    return tag + " " + visible


def enqueue(db, text, config):
    key = secrets.token_hex(8)
    display = reserve_display(db, text, key)
    db.execute("insert into jobs values(?,unixepoch(),?,null,0)", (key, text))
    db.execute("insert into requests values(?,?,null)", (key, display))
    db.execute("insert into delivery(id,provider,pane,stage) values(?,?,?,'waiting')",
               (key, config["provider"], config["pane"]))
    return key


def pane_status(pane):
    try:
        state = r.status(pane)
        return state if isinstance(state, str) and state.strip().lower() not in ("", "unknown") else "offline"
    except (AttributeError, TypeError, KeyError, ValueError, OSError, subprocess.SubprocessError):
        return "offline"


def report_status(db, config):
    name, pane = label(config["provider"]), config["pane"]
    state = pane_status(pane)
    counts = dict(db.execute("""select stage,count(*) from delivery join jobs using(id)
        join requests using(id) where provider=? and pane=? and answer is null and claimed is null group by stage""",
        (config["provider"], pane,)))
    claimed, = db.execute("""select count(*) from jobs join requests using(id)
        join delivery using(id) where claimed is not null and answer is null and provider=? and pane=?""",
        (config["provider"], pane)).fetchone()
    ready, failed = db.execute("""select count(*) filter(where stage='ready'),
        count(*) filter(where stage!='ready') from outbox""").fetchone()
    return (f"{name} on {pane}: {state}. Waiting {counts.get('waiting', 0)}, "
            f"unconfirmed {counts.get('sending', 0) + counts.get('uncertain', 0)}, "
            f"awaiting claim {counts.get('submitted', 0)}, claimed {claimed}. "
            f"Telegram output waiting {ready}, unresolved {failed}.")


def apply_route(db):
    # Replay only the idempotent selection write. Confirmation and intent
    # removal commit together, after the selection file was installed.
    with db:
        db.execute("begin immediate")
        change = db.execute("select provider,pane from route_change").fetchone()
        if change:
            provider, pane = change
            r.save(r.SELECT, r.profile(provider, pane))
            db.execute("update cursor set id=(select uid from route_offset) where id<(select uid from route_offset)")
            db.execute("delete from route_offset")
            db.execute("delete from route_change")
            queue(db, "Selected " + label(provider) + ".")


def incoming(db, update, owner):
    apply_route(db)
    store_update(db, update, owner)
    apply_route(db)


def store_update(db, update, owner):
    # A failed insert rolls back the offset too. No submission occurs until commit.
    with db:
        db.execute("begin immediate")
        uid = update["update_id"]
        previous, = db.execute("select id from cursor").fetchone()
        if not db.execute("update cursor set id=? where id<?", (uid, uid)).rowcount:
            return
        db.execute("delete from update_failure")
        text = question(update, owner)
        if text is None:
            return
        if text in ("/start", "/help"):
            return queue(db, HELP)
        parts = text.split(maxsplit=1)
        if parts[0] == "/route" and len(parts) == 2:
            provider = parts[1]
            if provider not in r.PROVIDERS:
                return queue(db, HELP)
            try:
                target = r.selection(provider)
            except (ValueError, KeyError):
                return queue(db, "Route unchanged. No usable pane configured for " + provider + ".")
            db.execute("insert into route_change values(?,?)", (provider, target["pane"]))
            # Keep the old offset until the route file has been installed.
            db.execute("insert into route_offset values(?)", (uid,))
            db.execute("update cursor set id=?", (previous,))
            return
        try:
            config = r.selection()
        except (FileNotFoundError, ValueError, KeyError):
            return queue(db, "No selected pane. Could not deliver: " + preview(text))
        if text in ("/status", "/route"):
            return queue(db, report_status(db, config))
        command, rest = parts[0], parts[1] if len(parts) > 1 else ""
        if command.startswith("/") and command[1:] in r.PROVIDERS:
            if command[1:] != config["provider"] or not rest:
                return queue(db, "Active route is " + label(config["provider"]) + ". Use /route.")
            text = rest
        enqueue(db, text, config)


def poll(db, pair):
    apply_route(db)
    offset = db.execute("select id from cursor").fetchone()[0] + 1
    for update in api(pair, "getUpdates", offset=offset, timeout=4, allowed_updates=["message"]):
        uid = update.get("update_id") if isinstance(update, dict) else None
        if type(uid) is not int or not 0 <= uid < 2**63:
            continue
        check_deadlines(db, pair)
        try:
            incoming(db, update, pair["owner_id"])
        except Exception as exc:
            # Leave the entire remaining batch in Telegram until this exact
            # update succeeds or receives its own durable failure notice.
            db.rollback()
            # A committed route intent must be installed before polling
            # again. Never spend another update's retries on that write.
            if db.execute("select 1 from route_change").fetchone():
                raise
            with db:
                db.execute("begin immediate")
                db.execute("delete from update_failure where uid!=?", (uid,))
                db.execute("""insert into update_failure values(?,1)
                    on conflict(uid) do update set failures=failures+1""", (uid,))
                failures, = db.execute("select failures from update_failure where uid=?", (uid,)).fetchone()
                if isinstance(exc, (sqlite3.DatabaseError, OSError)):
                    if failures == MAX_UPDATE_FAILURES:
                        queue(db, f"Telegram update {uid} is delayed. Retrying automatically. No resend needed.")
                    return False
                if failures < MAX_UPDATE_FAILURES:
                    return False
                if db.execute("update cursor set id=? where id<?", (uid, uid)).rowcount:
                    try:
                        excerpt = preview(question(update, pair["owner_id"]) or "")
                    except Exception:
                        excerpt = ""
                    queue(db, f"Telegram update {uid} failed {failures} times. Please resend: {excerpt}")
                db.execute("delete from update_failure")


def pending_recoveries(db):
    return {pane: rowid for pane, rowid in db.execute(f"""
        select pane,min(jobs.rowid) from delivery join jobs using(id) join requests using(id)
        where recovery>0 and claimed is null and answer is null and unixepoch()<{DEADLINE}
        group by pane""")}


def dispatch_pending(db):
    rows = db.execute("""select d.id,provider,pane,display,receipt,jobs.rowid from delivery d
        join jobs using(id) join requests using(id) where stage='waiting' and claimed is null
        and answer is null and created>unixepoch()-? order by first_value(checked) over
        (partition by pane order by jobs.rowid),jobs.rowid""", (EXPIRE,)).fetchall()
    unavailable = set()
    deadline = time.monotonic() + 12
    blocked = pending_recoveries(db)
    for key, provider, pane, display, receipt, rowid in rows:
        if time.monotonic() >= deadline:
            break
        held = pane in blocked and rowid > blocked[pane]
        state = "offline" if held or pane in unavailable else pane_status(pane)
        with db:
            db.execute("begin immediate")
            if not db.execute("""select 1 from delivery join jobs using(id) join requests using(id)
                    where id=? and stage='waiting' and claimed is null and answer is null
                    and created>unixepoch()-?""", (key, EXPIRE)).fetchone():
                continue
            if state == "offline":
                unavailable.add(pane)
                if not receipt:
                    queue(db, "Queued for " + label(provider) + ".", key, "receipt")
                why = "earlier recovery pending" if held else "pane unavailable"
                db.execute("update delivery set receipt=1,checked=unixepoch(),reason=? where id=?", (why, key))
                continue
            if db.execute("delete from outbox where job=? and kind='receipt' and stage='ready'", (key,)).rowcount:
                receipt = 0
                db.execute("update delivery set receipt=0 where id=?", (key,))
            db.execute("update delivery set stage='sending',sent_at=unixepoch() where id=?", (key,))
        # Never retype an uncertain submission. A late claim remains valid.
        try:
            observation = r.submit(pane, PREFIX + display)
            if isinstance(observation, str):
                state = observation
        except FileNotFoundError:
            # exec failed before the CLI could write anything.
            unavailable.add(pane)
            with db:
                db.execute("begin immediate")
                if db.execute("select 1 from requests where id=? and claimed is not null", (key,)).fetchone():
                    db.execute("update delivery set stage='submitted',reason='' where id=?", (key,))
                    continue
                db.execute("update delivery set stage='waiting',checked=unixepoch(),reason='transport missing',receipt=1 where id=?", (key,))
                if not receipt:
                    queue(db, "Queued for " + label(provider) + ".", key, "receipt")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            reason = "transport timeout" if isinstance(exc, TimeoutError | subprocess.TimeoutExpired) else "transport failure"
            with db:
                db.execute("begin immediate")
                if db.execute("select 1 from requests where id=? and claimed is not null", (key,)).fetchone():
                    db.execute("update delivery set stage='submitted',reason='' where id=?", (key,))
                    continue
                pickup = int(isinstance(exc, (subprocess.CalledProcessError, OSError)) and not isinstance(exc, TimeoutError))
                if pickup:
                    blocked[pane] = rowid
                db.execute("update delivery set stage='uncertain',reason=?,recovery=? where id=?",
                           (reason, pickup, key))
                queue(db, f"{label(provider)}: {reason}. Delivery unconfirmed. Check before resending.", key, "receipt")
        else:
            with db:
                db.execute("update delivery set stage='submitted',reason='' where id=?", (key,))
                if not receipt:
                    lead = "Steering request submitted to " if state == "working" else "Sent to "
                    queue(db, lead + label(provider) + ".", key, "receipt")


def reminders(db):
    with db:
        db.execute("begin immediate")
        rows = db.execute(f"""select d.id,provider,question,stage,reason,warned,unixepoch()>={DEADLINE}
            from delivery d join jobs using(id) join requests using(id)
            where answer is null and claimed is null and created<=unixepoch()-?""", (WARNING,)).fetchall()
        for key, provider, text, stage, reason, warned, expired in rows:
            if warned and not expired:
                continue
            why = {"waiting": "not delivered, " + (reason or "waiting for dispatch"),
                   "submitted": "submitted but not claimed",
                   "sending": "delivery unconfirmed", "uncertain": reason + ", delivery unconfirmed"}[stage]
            event = "Request expired" if expired else "Request still pending"
            queue(db, f"{label(provider)}\n{event} ({why}): {preview(text)}", key, "expiry" if expired else "delay")
            if expired:
                db.execute("delete from outbox where job=? and kind in ('delay','receipt') and stage='ready'", (key,))
                db.execute("update jobs set question='',answer='' where id=?", (key,))
                db.execute("update requests set display='' where id=?", (key,))
            else:
                db.execute("update delivery set warned=1 where id=?", (key,))
        db.execute("delete from jobs where created<unixepoch()-? and answer=''", (EXPIRE,))
        for table in ("requests", "delivery"):
            db.execute(f"delete from {table} where id not in (select id from jobs)")


def claim(db, display):
    with db:
        db.execute("begin immediate")
        row = db.execute(f"""select id,question,test from requests join jobs using(id) join delivery using(id)
            where display=? and claimed is null and answer is null and unixepoch()<{DEADLINE}""",
            (display,)).fetchall()
        if len(row) != 1:
            raise ValueError()
        key, text, test = row[0]
        db.execute("update requests set claimed=unixepoch(),display='' where id=?", (key,))
        db.execute("""delete from outbox where job=? and stage='ready' and
                   (kind='delay' or (kind='receipt' and exists
                   (select 1 from delivery where id=job and stage!='submitted')))""", (key,))
    return {"id": key, "test": bool(test), "message": text}


def reply(db, key, answer, progress=False):
    if not answer.strip():
        raise ValueError()
    with db:
        db.execute("begin immediate")
        provider, test = db.execute("""select provider,test from delivery join jobs using(id) join requests using(id)
            where id=? and answer is null and claimed is not null""", (key,)).fetchone()
        if test and (progress or answer != "READY"):
            raise ValueError()
        queue(db, label(provider) + "\n" + answer, key, "progress" if progress else "reply")
        if not progress:
            db.execute("update jobs set question='',answer='' where id=?", (key,))


def recover(db, startup=True):
    # Only the single poller reserves external calls. Between iterations
    # no call is active, so any sending row has lost its completion write.
    with db:
        db.execute("begin immediate")
        if startup:
            db.execute("update delivery set checked=0 where recovery=2")
        if db.execute("update delivery set stage='uncertain',reason='relay restart',recovery=1 where stage='sending'").rowcount:
            queue(db, "Relay interrupted during submission. Check pending requests before resending.")
        if db.execute("update outbox set stage='uncertain' where stage='sending'").rowcount:
            queue(db, "Relay interrupted during Telegram delivery. Check unresolved output locally.", kind="fallback")
        if db.execute("update monitor set stage='uncertain' where stage='sending'").rowcount:
            queue(db, "Inbox prompt interrupted. Review the inbox locally.")
        if startup and db.execute("""select 1 from jobs join requests using(id)
                         where claimed is not null and answer is null""").fetchone():
            queue(db, "Relay restarted with unfinished claims. Foreman can recover them with unfinished.")


def dispatch_recovery(db):
    # A reservation may survive even if exec never ran. Ask for an atomic
    # pickup, never repeat a possibly delivered instruction.
    with db:
        db.execute("begin immediate")
        row = db.execute(f"""select id,pane from (
            select id,pane,recovery,checked,jobs.rowid as position,
                   row_number() over(partition by pane order by jobs.rowid) as rank
            from delivery join jobs using(id) join requests using(id)
            where recovery>0 and claimed is null and answer is null and unixepoch()<{DEADLINE})
            where rank=1 and (recovery=1 or checked<=unixepoch()-60)
            order by checked,position limit 1""").fetchone()
        if not row:
            return
        key, pane = row
        db.execute("update delivery set checked=unixepoch() where id=?", (key,))
    if pane_status(pane) == "offline":
        return
    try:
        r.submit(pane, f"Relay interrupted. Use python3 -IB {Path(__file__).resolve()} recover-request {key} "
                 "to claim the original Telegram message. Act only on a successful claim. "
                 "Check for work already done before proceeding.")
    except (OSError, subprocess.SubprocessError, ValueError):
        with db:
            if db.execute("update delivery set recovery=2 where id=? and recovery=1", (key,)).rowcount:
                queue(db, f"Recovery prompt unconfirmed. Check pending request {key} locally.")
    else:
        with db:
            db.execute("update delivery set recovery=0 where id=?", (key,))


def combined_warning(rows):
    # Preserve the reason once per group. Shorten only previews when a
    # burst would otherwise exceed one Telegram message (UTF-16 units).
    groups = {}
    for seq, kind, body, attempts in rows:
        title, _, text = body.partition("): ")
        groups.setdefault(title + ")", []).append(text)
    for width in (60, 48, 36, 24, 16, 12, 8):
        result = "\n".join(title + "\n" + "\n".join("- " + text[:width] for text in texts)
                           for title, texts in groups.items())
        if len(result.encode("utf-16-le")) <= 8000:
            return result
    # Extreme bursts still report every group and exact count. Individual
    # named expiry notices remain independent.
    return "\n".join(f"{title} × {len(texts)}" for title, texts in groups.items())


def reserve_output(db):
    # Build warning batches only at send time so a claim can still remove
    # its own warning up to the point of reservation.
    with db:
        db.execute("begin immediate")
        rows = db.execute("""select seq,kind,body,attempts from outbox where stage='ready'
            order by kind='delay' desc,kind='expiry' desc,seq limit 64""").fetchall()
        if not rows:
            return None
        seq, kind, body, attempts = rows[0]
        ids = [(seq,)]
        if kind == "delay":
            alerts = db.execute("""select seq,kind,body,attempts from outbox
                where stage='ready' and kind='delay' order by seq""").fetchall()
            ids = [(item[0],) for item in alerts]
            if len(alerts) > 1:
                body = combined_warning(alerts)
        elif kind == "expiry":
            for other, flavor, text, tries in rows[1:]:
                if flavor != kind or tries != attempts or len(body) + len(text) >= 2000:
                    break
                ids.append((other,))
                body += "\n" + text
        db.executemany("update outbox set stage='sending' where seq=?", ids)
        return ids, kind, body, attempts


def deliver(db, pair):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if due(db):
            reminders(db)
        batch = reserve_output(db)
        if not batch:
            break
        ids, kind, body, attempts = batch
        try:
            send(pair, body)
        except NotSent:
            # Connection failed before submission, or Telegram explicitly
            # declined due to rate limiting. Keep the same durable chunk.
            with db:
                db.executemany("update outbox set stage='ready' where seq=?", ids)
            break
        except Exception as exc:
            # The owner prefers a possible duplicate reply to a lost one on
            # transient Telegram failures. This never retries terminal input.
            if isinstance(exc, (ServerFailure, OSError, http.client.HTTPException)):
                # A combined warning can contain both new and retried jobs.
                # Spend one attempt per row and report only exhausted rows.
                with db:
                    exhausted = []
                    for seq, in ids:
                        row = db.execute("""update outbox set attempts=attempts+1,
                            stage=case when attempts+1>=? then 'uncertain' else 'ready' end
                            where seq=? returning seq,kind,body,attempts""",
                            (MAX_SEND_ATTEMPTS, seq)).fetchone()
                        if row[3] >= MAX_SEND_ATTEMPTS:
                            exhausted.append(row)
                    if exhausted and kind != "fallback":
                        notice = f"Telegram delivery uncertain for {kind}. Review output {exhausted[0][0]} locally."
                        if kind == "delay":
                            notice += "\n" + combined_warning(exhausted)
                        elif kind == "expiry":
                            notice += "\n" + body
                        queue(db, notice, kind="fallback")
                break
            stage = "rejected" if isinstance(exc, Rejected) else "uncertain"
            with db:
                db.executemany("update outbox set stage=? where seq=?", [(stage, seq) for seq, in ids])
                if kind != "fallback":
                    notice = f"Telegram delivery {stage} for one {kind} chunk. Review output {ids[0][0]} locally."
                    if kind in ("delay", "expiry"):
                        notice += "\n" + body
                    queue(db, notice, kind="fallback")
            print("Delivery", stage, flush=True)
        else:
            with db:
                db.executemany("delete from outbox where seq=?", ids)


def acknowledged():
    try:
        return int((MAIL / HANDLED).read_text().strip())
    except FileNotFoundError:
        return 0


def inbox_epoch(db):
    row = db.execute("select token from inbox_epoch").fetchone()
    return row[0] if row else None


def handled(db, line, token=None):
    if not re.fullmatch("[1-9][0-9]*", line):
        raise ValueError()
    with db:
        db.execute("begin immediate")
        if token != inbox_epoch(db):
            raise ValueError("Inbox changed")
        row = db.execute("select span from monitor").fetchone()
        if row and int(line) < int(row[0].split("-")[1]):
            raise ValueError()
        if int(line) > acknowledged():
            subprocess.run(["/usr/bin/bash", WATCH, "--handled", line, MAIL], check=True, timeout=5)
        db.execute("delete from monitor")


def monitor(db, span, provider):
    if not re.fullmatch("[1-9][0-9]*-[1-9][0-9]*", span):
        raise ValueError()
    with db:
        db.execute("begin immediate")
        done = acknowledged()
        old = db.execute("select span,stage from monitor").fetchone()
        if old and int(old[0].split("-")[1]) <= done:
            db.execute("delete from monitor")
        if int(span.split("-")[1]) <= done:
            return 0
        config = r.selection()
        if config["provider"].upper() != provider:
            return 1
        if old and int(old[0].split("-")[1]) > done:
            prior_end = int(old[0].split("-")[1])
            end = int(span.split("-")[1])
            if end > prior_end:
                # A lost acknowledgement must not suppress new inbox lines.
                # Review every outstanding line, even after uncertain delivery.
                db.execute("delete from monitor")
                start = min(int(old[0].split("-")[0]), int(span.split("-")[0]))
                span = f"{start}-{end}"
        db.execute("""insert or ignore into monitor(singleton,span,provider,pane,stage,created)
            values(1,?,?,?,'waiting',unixepoch())""", (span, config["provider"], config["pane"]))
        stage, = db.execute("select stage from monitor").fetchone()
        return 1 if stage == "uncertain" else 3


def dispatch_monitor(db):
    with db:
        db.execute("begin immediate")
        row = db.execute("select span,pane,stage,created,warned from monitor").fetchone()
        if not row:
            return
        span, pane, stage, created, warned = row
        if acknowledged() >= int(span.split("-")[1]):
            db.execute("delete from monitor")
            return
        if stage != "waiting" or pane_status(pane) == "offline":
            if not warned and time.time() - created >= WARNING:
                queue(db, "Inbox review still pending. Review lines " + span + " and use handled.")
                db.execute("update monitor set warned=1")
            return
        token = inbox_epoch(db)
        suffix = f" and acknowledge with handled {span.split('-')[1]} {token}" if token else ""
        db.execute("update monitor set stage='sending'")
    try:
        r.submit(pane, "Inbox monitor: review lines " + span + suffix)
    except (OSError, subprocess.SubprocessError, ValueError):
        with db:
            db.execute("update monitor set stage='uncertain' where stage='sending'")
            queue(db, "Inbox submission unconfirmed. Review lines " + span + " locally.")
    else:
        with db:
            db.execute("update monitor set stage='submitted' where stage='sending'")


def due(db):
    return db.execute(f"""select 1 from delivery join jobs using(id) join requests using(id)
            where claimed is null and answer is null and
            ((warned=0 and created<=unixepoch()-?) or unixepoch()>={DEADLINE})
            limit 1""", (WARNING,)).fetchone()


def check_deadlines(db, pair):
    # A slow operation must not defer the first warning through an entire
    # iteration. Only enter the sender on a newly due warning or expiry.
    if due(db):
        reminders(db)
        deliver(db, pair)


def cycle(db, pair, failures):
    for name, fn, args in (
        ("repair", recover, (db, False)),
        ("before_poll", check_deadlines, (db, pair)), ("poll", poll, (db, pair)),
        ("before_recovery", check_deadlines, (db, pair)), ("recovery", dispatch_recovery, (db,)),
        ("before_dispatch", check_deadlines, (db, pair)), ("dispatch", dispatch_pending, (db,)),
        ("reminders", reminders, (db,)), ("deliver", deliver, (db, pair)),
        ("before_monitor", check_deadlines, (db, pair)), ("monitor", dispatch_monitor, (db,)),
    ):
        try:
            result = fn(*args)
            if name == "poll" and result is False:
                time.sleep(2)
        except Exception as exc:
            print("Relay step failed", name, type(exc).__name__, flush=True)
            failures[name] = failures.get(name, 0) + 1
            try:
                db.rollback()
                with db:
                    if failures[name] == 3:
                        queue(db, f"Repeated relay failures in {name}. Check the service locally.")
            except sqlite3.Error:
                # Even the notice may need to wait for a storage outage.
                failures[name] = min(2, failures[name])
            if name == "poll":
                time.sleep(2)
        else:
            failures.pop(name, None)


def serve(db):
    with (BASE / "relay.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        pair = json.loads((BASE / "pair.json").read_bytes())
        authenticate(db, pair)
        upgrade(db)
        recover(db)
        print("Polling", flush=True)
        failures = {}
        while True:
            cycle(db, pair, failures)


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args == ["provider"]:
        print(r.selection()["provider"].upper())
        return
    with closing(sqlite3.connect(BASE / "relay.sqlite", timeout=8)) as db, db:
        setup(db)
        if args == ["serve"]:
            return serve(db)
        if args == ["check"]:
            print(report_status(db, r.selection()))
        elif args == ["pending"]:
            active = r.selection()
            row = db.execute(f"""select display from requests join jobs using(id) join delivery using(id)
                where claimed is null and answer is null and unixepoch()<{DEADLINE}
                and provider=? and pane=? order by jobs.rowid limit 1""",
                (active["provider"], active["pane"])).fetchone()
            print(quoted_json(row[0]) if row else "null")
        elif args == ["unfinished"]:
            print(quoted_json([dict(id=k, message=q) for k, q in db.execute("""
                select id,question from jobs join requests using(id)
                where claimed is not null and answer is null""")]))
        elif len(args) == 2 and args[0] == "recover-request":
            display, = db.execute("""select display from requests join delivery using(id)
                where id=? and stage='uncertain' and claimed is null""", (args[1],)).fetchone() or ()
            print(quoted_json(claim(db, display)))
        elif args == ["match"]:
            print(quoted_json(claim(db, json.load(sys.stdin))))
        elif args == ["notify"]:
            body = sys.stdin.read().strip()
            if not body:
                raise ValueError()
            queue_notice(db, body)
        elif len(args) == 2 and args[0] in ("reply", "progress"):
            reply(db, args[1], sys.stdin.read().strip(), args[0] == "progress")
        elif len(args) in (2, 3) and args[0] == "handled":
            handled(db, *args[1:])
        elif len(args) == 3 and args[0] == "monitor":
            result = monitor(db, args[1], args[2])
            db.commit()
            return result
        elif args == ["inbox-reset"]:
            db.execute("begin immediate")
            db.execute("delete from inbox_epoch")
            db.execute("insert into inbox_epoch values(?)", (secrets.token_hex(8),))
            (MAIL / HANDLED).unlink(missing_ok=True)
            db.execute("delete from monitor")
            queue(db, "Inbox was replaced or shortened. Reviewing the new file from line one.")
        else:
            raise ValueError()
if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print("Relay failed", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
