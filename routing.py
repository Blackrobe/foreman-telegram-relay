"""Local identity checks. No transcript, credential or process environment reads."""

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

HOME = Path.home()
BASE = HOME / ".config/foreman-telegram-relay"
HERDR = HOME / ".local/bin/herdr"
CODEX = HOME / ".local/bin/codex"
WATCH = "foreman-telegram-watch"
RELAY = "foreman-telegram-relay"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def require(ok):
    if not ok:
        raise ValueError("Unavailable")


def run(*args):
    return subprocess.check_output(args, stderr=subprocess.DEVNULL, text=True, timeout=5)


def owned(path, kind):
    st = path.lstat()
    require(kind(st.st_mode) and st.st_uid == os.getuid())
    return st


def lock_owner(path):
    st = owned(path, stat.S_ISREG)
    device = (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)
    owners = []
    for line in Path("/proc/locks").read_text().splitlines():
        fields = line.split()
        if fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        major, minor, inode = fields[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == device:
            owners.append(int(fields[4]))
    (pid,) = owners
    require(pid > 0)
    return pid


def services(*units):
    data = run(
        "/usr/bin/systemctl",
        "--user",
        "show",
        "-p",
        "Id,ActiveState,MainPID,InvocationID,FragmentPath",
        *units,
    )
    result = {}
    for block in data.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines())
        unit = fields["Id"].removesuffix(".service")
        require(fields["ActiveState"] == "active" and unit not in result)
        fragment = HOME / ".config/systemd/user" / fields["Id"]
        require(Path(fields["FragmentPath"]) == fragment)
        pid = int(fields["MainPID"])
        require(pid > 1 and owned(Path("/proc") / str(pid), stat.S_ISDIR))
        require(re.fullmatch("[0-9a-f]{32}", fields["InvocationID"]))
        result[unit] = (pid, fields["InvocationID"])
    require(set(result) == set(units))
    if RELAY in result:
        require(lock_owner(BASE / "relay.lock") == result[RELAY][0])
    return result


def herdr(*args):
    return json.loads(
        subprocess.check_output(
            [HERDR, *args],
            env={"HOME": str(HOME), "PATH": "/usr/bin:/bin"},
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    )["result"]


def writer(thread):
    require(re.fullmatch(UUID, thread))
    pid = lock_owner(HOME / ".codex/thread-writer-locks" / (thread + ".lock"))
    proc = Path("/proc") / str(pid)
    require(owned(proc, stat.S_ISDIR) and (proc / "exe").samefile(CODEX))
    require(b"--no-daemon" in (proc / "cmdline").read_bytes().split(b"\0"))
    # Match the selected thread even when a process owns several threads.
    files = []
    for fd in (proc / "fd").iterdir():
        try:
            files.append(Path(os.readlink(fd)))
        except FileNotFoundError:
            continue  # An unrelated file descriptor closed during enumeration.
    require(
        any(
            p.is_relative_to(HOME / ".codex/sessions")
            and p.name.startswith("rollout-")
            and p.name.endswith("-" + thread + ".jsonl")
            for p in files
        )
    )
    return pid, (proc / "stat").read_text().rsplit(")", 1)[1].split()[19], os.getpgid(pid)


def foreground(thread):
    sock = HOME / ".config/herdr/herdr.sock"
    inode = owned(sock, stat.S_ISSOCK).st_ino
    identity = writer(thread)
    pid, _, group = identity
    matches = []
    for pane in herdr("pane", "list")["panes"]:
        if pane["agent"] != "codex":
            continue
        key = pane["pane_id"]
        info = herdr("pane", "process-info", "--pane", key)["process_info"]
        require(info["pane_id"] == key)
        if any(p["pid"] == pid for p in info["foreground_processes"]):
            require(info["foreground_process_group_id"] == group)
            matches.append((key, pane["terminal_id"], pane["agent_status"]))
    ((key, terminal, status),) = matches
    require(writer(thread) == identity and owned(sock, stat.S_ISSOCK).st_ino == inode)
    require(status in ("idle", "done", "working", "blocked"))
    return (thread, key, terminal, inode, identity), status


def route(notifying=False, monitor=False):
    units = (WATCH,) if monitor else (WATCH, RELAY)
    before = services(*units)
    config = selection()
    identity, status = selected_foreground(config)
    require(before == services(*units) and config == selection())
    require(notifying or status != "blocked" or config["provider"] != "gpt")
    stamp = hashlib.sha256(
        json.dumps([identity, sorted(before.items()), config.get("generation")]).encode()
    ).hexdigest()
    return identity[0], identity[1], stamp, status


# A live switch accepts only an explicitly enrolled local profile.
# Missing selections fail closed. Never infer from tab titles.
SELECT = BASE / "foreman.json"
PROVIDERS = {
    "gpt": ("codex", "CODEX_THREAD_ID", "GPT"),
    "gemini": ("agy", "ANTIGRAVITY_CONVERSATION_ID", "Gemini"),
    "claude": ("claude", "CLAUDE_CODE_SESSION_ID", "Claude"),
}


HC = HOME / ".local/bin/hc"
DESKTOP_APPS = {"claude": "claude-code", "gemini": "agy", "gpt": "codex"}


def desktop(pane):
    return isinstance(pane, str) and bool(re.fullmatch(r"t[1-9][0-9a-z]*", pane))


def caller_pane():
    if os.environ.get("HERDR_ENV") == "1":
        return os.environ.get("HERDR_PANE_ID")
    pane = os.environ.get("HC_TERMINAL_ID", "")
    require(desktop(pane))
    return pane


def hc(*args, timeout=3):
    # A service call never borrows the caller's HC scope, peer or sender tag.
    return json.loads(subprocess.check_output(
        [HC, args[0], "--json", *args[1:]],
        env={"HOME": str(HOME), "PATH": "/usr/bin:/bin"},
        timeout=timeout, stderr=subprocess.DEVNULL,
    ))


def terminal_process(term):
    # hc attach viewers mirror agent status. Resolve the actual controlling
    # terminal, even for a shell child or a directly launched hc run agent.
    leader = term["pid"]
    require(type(leader) is int and leader > 1)
    def fields(pid):
        path = Path("/proc") / str(pid)
        owned(path, stat.S_ISDIR)
        return (path / "stat").read_text().rsplit(")", 1)[1].split()

    root = fields(leader)
    group = int(root[5])
    require(int(root[3]) == leader and int(root[4]) != 0 and group > 1)
    front = term.get("foreground") or {}
    pid = front.get("pid", group)
    require(type(pid) is int and pid > 1)
    fg = fields(pid)
    require(fg[2] == root[5] and fg[3:6] == root[3:6])
    return pid, root[19]


def desktop_observation(config):
    provider = config["provider"]
    app = DESKTOP_APPS[provider]
    kind = PROVIDERS[provider][0]
    found = []
    for entry in hc("ls")["terminals"]:
        pane = entry["address"]
        if entry["state"] != "live" or entry["agent"] != app or not desktop(pane):
            continue
        term = hc("get", pane)
        require(term["address"] == pane and term["state"] == "live")
        front = term.get("foreground") or {}
        if front.get("name") in ("hc", "herdr-core") or "attach" in term["argv"]:
            continue
        status = term.get("status") or {}
        require(status.get("app") == app and term["reported"] is True)
        pid, start = terminal_process(term)
        if provider == "gpt":
            if pid != lock_owner(HOME / ".codex/thread-writer-locks" / (config["session"] + ".lock")):
                continue
            proc = writer(config["session"])
            require(proc[0] == pid)
        else:
            if provider == "gemini":
                try:
                    resumed = resumed_conversation(pid)
                except (IndexError, ValueError):
                    continue
                if resumed != config["session"].encode():
                    continue
            proc = process_identity(pid, kind)
            if provider == "claude":
                path = HOME / ".claude/sessions" / f"{pid}.json"
                owned(path, stat.S_ISREG)
                if json.loads(path.read_text())["sessionId"] != config["session"]:
                    continue
            # Desktop has no Gemini session registration. Always require
            # explicit --resume evidence, even for the original process.
            process_session(dict(config, identity=""), None, pid)
        require(status["state"] in ("idle", "done", "working", "blocked"))
        data = ["hc", pane, term["created_ms"], term["pid"], start, proc,
                Path("/proc/sys/kernel/random/boot_id").read_text().strip()]
        digest = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        found.append((pane, digest, pid, status["state"]))
    (match,) = found
    return match


def desktop_binding(config):
    result = desktop_observation(config)
    require(desktop_observation(config) == result)
    return result


def desktop_screen(pane):
    require(desktop(pane))
    screen = hc("read", pane, "--lines", "0")
    require(screen["complete"] is True and screen["how"] == "screen")
    return screen["text"]


def selection(provider=None):
    require(provider is None or provider in PROVIDERS)
    path = SELECT if provider is None else BASE / ("enrolled-" + provider + ".json")
    require(not owned(BASE, stat.S_ISDIR).st_mode & 0o077)
    st = owned(path, stat.S_ISREG)
    require(not st.st_mode & 0o077)
    config = json.loads(path.read_text())
    require(provider is None or config["provider"] == provider)
    provider = config["provider"]
    require(provider in PROVIDERS and re.fullmatch(UUID, config["session"]))
    if provider == "gpt" and "pane" in config:
        require(desktop(config["pane"]))
    if provider != "gpt":
        require(desktop(config["pane"]) or re.fullmatch(r"w\w+:p\w+", config["pane"]))
        require(re.fullmatch("[0-9a-f]{64}", config["footer"]))
        require(re.fullmatch("[0-9a-f]{64}", config["identity"]))
    return config


def session_key(config):
    if config["provider"] == "gpt":
        return config["session"]
    return config["provider"] + ":" + config["session"] + ":" + config["identity"]


def pinned():
    return session_key(selection())


def ancestor(pid):
    parent = os.getppid()
    while parent > 1:
        if parent == pid:
            return True
        parent = int(
            (Path("/proc") / str(parent) / "stat").read_text().rsplit(")", 1)[1].split()[1]
        )
    return False


def process_identity(pid, kind):
    proc = Path("/proc") / str(pid)
    owned(proc, stat.S_ISDIR)
    require((proc / "exe").samefile(HOME / ".local/bin" / kind))
    if kind == "agy":
        args = (proc / "cmdline").read_bytes().split(b"\0")
        require([a for a in args if a.startswith(b"--no-server")] == [b"--no-server"])
    start = (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]
    return [
        pid,
        start,
        os.getpgid(pid),
        Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    ]


def native_identity(provider, pane):
    kind = PROVIDERS[provider][0]
    socket = HOME / ".config/herdr/herdr.sock"
    inode = owned(socket, stat.S_ISSOCK).st_ino
    (agent,) = [a for a in herdr("agent", "list")["agents"] if a["pane_id"] == pane]
    require(
        agent["agent"] == kind and agent["agent_status"] in ("idle", "done", "working", "blocked")
    )
    info = herdr("pane", "process-info", "--pane", pane)["process_info"]
    require(info["pane_id"] == pane)
    (pid,) = [p["pid"] for p in info["foreground_processes"] if p["name"] == kind]
    proc = process_identity(pid, kind)
    require(proc[2] == info["foreground_process_group_id"])
    require(owned(socket, stat.S_ISSOCK).st_ino == inode)
    data = [provider, pane, agent["terminal_id"], inode, proc]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest(), pid, agent["agent_status"]


def registered_pane(config):
    kind = PROVIDERS[config["provider"]][0]
    matches = []
    for agent in herdr("agent", "list")["agents"]:
        session = agent.get("agent_session") or {}
        if agent["agent"] == kind and session.get("value") == config["session"]:
            require(session.get("agent") == kind)
            matches.append(agent["pane_id"])
    (pane,) = matches
    require(re.fullmatch(r"w\w+:p\w+", pane))
    return pane


def process_started(start_ticks):
    with Path("/proc/stat").open() as stats:
        (boot,) = [int(line.split()[1]) for line in stats if line.startswith("btime ")]
    return boot + int(start_ticks) / os.sysconf("SC_CLK_TCK")


def process_session(config, identity, pid):
    # A restored registration can survive the process it used to describe.
    if config["provider"] == "claude":
        path = HOME / ".claude/sessions" / f"{pid}.json"
        record = owned(path, stat.S_ISREG)
        require(not record.st_mode & 0o002)
        if record.st_mode & 0o020:
            # Desktop shells can use umask 002. A group bit on a private
            # single-link record grants no access through an owner-only directory.
            require(record.st_nlink == 1)
            require(not owned(path.parent, stat.S_ISDIR).st_mode & 0o077)
            for directory in (HOME, path.parent.parent):
                require(not owned(directory, stat.S_ISDIR).st_mode & 0o022)
        current = json.loads(path.read_text())
        start = process_identity(pid, "claude")[1]
        require(current["pid"] == pid and str(current["procStart"]) == start)
        # A PID and its start ticks can both recur across boots.
        require(record.st_mtime >= process_started(start))
        require(current["sessionId"] == config["session"])
    elif identity != config["identity"]:
        # Require an explicit resume of this conversation, never --continue.
        require(resumed_conversation(pid) == config["session"].encode())


def resumed_conversation(pid):
    args = (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")[1:]
    flags = (b"--conversation", b"--resume", b"-r")
    values = []
    for index, arg in enumerate(args):
        flag, sep, value = arg.partition(b"=")
        require(flag not in (b"--continue", b"-c", b"--"))
        if flag in flags:
            values.append(value if sep else args[index + 1])
    (session,) = values
    return session


def binding(config):
    if desktop(config["pane"]):
        return desktop_binding(config)
    pane = registered_pane(config)
    identity, pid, state = native_identity(config["provider"], pane)
    process_session(config, identity, pid)
    require(registered_pane(config) == pane)
    require(native_identity(config["provider"], pane) == (identity, pid, state))
    return pane, identity, pid, state


def selected_foreground(config):
    if config["provider"] == "gpt":
        if desktop(config.get("pane", "")):
            pane, identity, _, state = desktop_binding(config)
            return (session_key(config), pane, identity), state
        return foreground(config["session"])
    # The enrollment digest namespaces existing jobs. Only the current
    # verified process and pane belong in the live lease.
    pane, identity, _, state = binding(config)
    return (session_key(config), pane, identity, config["footer"]), state


def caller_key():
    config = selection()
    provider = config["provider"]
    require(os.environ.get(PROVIDERS[provider][1]) == config["session"])
    if provider == "gpt":
        require(ancestor(writer(config["session"])[0]))
    else:
        pane, _, pid, _ = binding(config)
        require(caller_pane() == pane and ancestor(pid))
        if provider == "gemini":
            require(
                os.environ.get("ANTIGRAVITY_ROOT_CONVERSATION_ID", config["session"])
                == config["session"]
            )
    return session_key(config)


def footer_digest(pane, lines, *, claude_working=False):
    # Enroll only a reviewed empty input and stable footer. Never persist screen text.
    require(type(lines) is int and 2 <= lines <= 8)
    if desktop(pane):
        view = desktop_screen(pane)
    else:
        view = subprocess.check_output(
            [HERDR, "pane", "read", pane, "--source", "visible", "--format", "text"],
            text=True,
            env={"HOME": str(HOME), "PATH": "/usr/bin:/bin"},
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    tail = view.rstrip("\n").splitlines()[-lines:]
    require(len(tail) == lines and tail[0].strip() and any(s.strip() for s in tail[1:]))
    # Ignore changing Claude usage counters, preserving the input and layout.
    tail = [
        re.sub(r"(\| ctx )\d+%( \| 5h )\d+%( \| 7d )\d+%", r"\1<PCT>\2<PCT>\3<PCT>", s)
        for s in tail
    ]
    if claude_working:
        # Only normalize the live Claude interrupt hint. All other rows,
        # including the empty composer, must match the enrollment.
        suffix = " · esc to interrupt"
        require(tail[-1].endswith(suffix))
        tail[-1] = tail[-1][:-len(suffix)]
    if desktop(pane):
        # A resized window only changes the length of horizontal rules.
        tail = ["─" * 10 if re.fullmatch("─{10,}", row) else row for row in tail]
    return hashlib.sha256(json.dumps(tail).encode()).hexdigest()
