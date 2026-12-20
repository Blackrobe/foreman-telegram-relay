# Foreman Telegram Relay

Control one selected terminal agent from a paired private Telegram chat. The relay runs on Linux under your user account and connects to [herdr](https://herdr.dev/). You can switch between locally enrolled Codex, Gemini and Claude Code sessions without changing bots.

```text
Telegram DM → relay → local SQLite queue → selected herdr pane
                   ← verified claim and reply ← agent helper
```

An idle agent sees messages such as `[Telegram] Q: How far did the tests get?`. A queue receipt confirms local storage. The agent must claim the exact request before acting. Repeated messages include a unique ID. On both herdr Desktop and TUI, Claude Code also receives ordinary text during a working turn when its verified composer is empty. Desktop uses `hc send --if working` and TUI uses `herdr agent prompt`. Neither forces input. Inbox monitors wait for idle. Native prompts show each line break as ` ↵ ` to avoid sending an extra Enter. Match the exact display to retrieve the original lines. Special terminal input, long messages and other busy providers can receive an ID alone.

**Security boundary.** A paired account can send instructions to an agent that has your local permissions. Use a dedicated bot and an account with the least access needed. Review [the agent instructions](SKILL.md) and [security notes](SECURITY.md) before connecting a session. Start with a harmless request. Avoid sending secrets or sensitive data.

## Requirements

- Linux with a running systemd user manager, Bash, GNU coreutils, awk, Python 3.11+ at `/usr/bin/python3` and SQLite 3.38+ through Python. No Python packages are required.
- A local herdr instance with its Unix socket at `~/.config/herdr/herdr.sock`. The relay uses herdr's JSON agent and pane commands and requires access to its own user's process information and locks.
- Put the actual herdr executable and the chosen CLI in `~/.local/bin`. A symlink to the executable works. A wrapper that launches a different binary can fail identity checks.
- A dedicated Telegram bot created through BotFather, without a webhook or another poller.

| Profile | CLI in its own herdr pane | Required session environment |
| --- | --- | --- |
| `gemini` | `agy --no-server` | `ANTIGRAVITY_CONVERSATION_ID` and matching herdr session |
| `claude` | `claude` | `CLAUDE_CODE_SESSION_ID` |
| `gpt` | `codex --no-daemon` | `CODEX_THREAD_ID`, local writer lock and `codex queue` |

These integrations depend on CLI versions, terminal layout and herdr's detection rules. The relay refuses an unverified session. For Gemini and Claude the helper must run as a descendant of the selected CLI on the same host.

## Setup

### 1. Install and pair

From the repository root, as your regular user, run

```bash
bash install.sh
systemctl --user daemon-reload
app="$HOME/.local/share/foreman-telegram-relay"
python3 -IB "$app/pair.py"
```

The installer copies files and user units. It refuses to overwrite existing files or state. Enter the bot token at the hidden prompt. Send the one-time pairing code directly to your bot within three minutes. The local pairing file contains the token. Keep it private.

### 2. Verify the agent

Start the desired CLI in a dedicated herdr pane. Tell **the agent in that pane** to read the installed `SKILL.md`, follow it for every Telegram request and run the following probe from its own tools. Use the matching profile name.

```bash
python3 -IB "$HOME/.local/share/foreman-telegram-relay/select_foreman.py" probe gemini
```

Ensure the agent reloads these instructions in future sessions. The probe records a candidate only. Running it from a separate shell will fail the session checks.

### 3. Select an idle session

Return to the setup shell. For Gemini or Claude, inspect the empty input area in the target pane. Count from a stable nonempty row at or above the input through the bottom of its footer, including the full composer. Choose 2–8 lines. For example, if the input has an upper border, a prompt, a lower border and a status line, use 4.

```bash
python3 -IB "$app/select_foreman.py" preview gemini 4
```

Confirm the printed digest changes with an unsent draft and returns after clearing it. Never enroll a draft, settings page or permission dialog. If the digest is unstable, stop. Paste the verified empty digest when prompted.

```bash
read -r -p 'Empty composer digest: ' digest
python3 -IB "$app/select_foreman.py" select gemini 4 "$digest"
```

For Codex skip footer capture and run `python3 -IB "$app/select_foreman.py" select gpt`. Selection requires both services to be stopped and previous requests and replies to be resolved.

### 4. Start and verify

```bash
systemctl --user start foreman-telegram-watch foreman-telegram-relay
```

Allow a few seconds for the initial heartbeat, then check the route.

```bash
python3 -IB "$app/foremen_telegram.py" check
```

In your paired chat, send `/status` and then a harmless message such as “Reply with READY only.” Check the pane and the reply. If you want startup at login, enable both units with `systemctl --user enable foreman-telegram-watch foreman-telegram-relay`. An enabled service cannot recreate an agent process.

## Using the bot

| Message | Result |
| --- | --- |
| `/help` | Show command help |
| `/status` | Check the active route |
| `/route` | Show the selected provider and switch syntax |
| `/route gemini`, `/route claude`, `/route gpt` | Select a previously enrolled idle session |
| Plain text | Queue a request for the active session |

To add another profile, run its probe and preview, then use `enroll` in place of `select`. Send a switch command alone. Wait for confirmation and check `/status` before sending more work. The relay rejects stale switch commands and holds the current route if it cannot verify both sessions or work is outstanding. It can discard follow-ups in the same Telegram batch to prevent misdelivery.

The watcher is required even if you do not use worker reports. Its roster starts empty. For optional local coordination, put one alphanumeric worker name per line in `~/.config/foreman-telegram-relay/mail/workers.txt`. Append reports to `inbox-foreman.log` in the same directory using the form `YYYY-MM-DD HH:MM UTC | worker1 | DONE | summary`. Both UTC and WIB timestamp suffixes are accepted. The watcher checks every six minutes and sends line ranges to the agent. It does not automatically forward worker reports to Telegram. See [acknowledgments](SKILL.md).

By default the watcher skips `ACK`, `PROGRESS` and `INFO`. For workers that use `WORKER_PROGRESS`, `CHECKPOINT` and other detailed status events, set `Environment=FOREMAN_WORKER_FILTER=detailed` in the watcher unit’s `[Service]` section. This replaces the default list with the detailed list in [watch.sh](watch.sh). In this mode a plain `PROGRESS` event triggers review. Both filters leave messages addressed to the selected Foreman eligible for review.

## Recovery and upgrades

- If a draft, resized terminal or permission dialog blocks delivery, inspect the pane. For a changed session or footer, repeat the probe and local selection. Do not weaken identity checks.
- Unclaimed requests expire after 15 minutes. On lost identity they can be canceled. Before resending, check whether the agent has already acted. A missing reply does not imply failure.
- Stop both units before local recovery or upgrades. Check outstanding work first. With services stopped, `python3 -IB "$app/select_foreman.py" reconciled` prints unresolved IDs. Only after verifying the disposition of **every** request locally, pass the complete ID list after `reconciled` to close those records without executing or answering them.
- To upgrade, keep the private state directory intact. Back up the installed program and units outside the checkout. Copy the reviewed program files and units listed in `install.sh` over their installed counterparts, reload the user manager, then repeat verification. Restore the previous program and units for rollback.
- To stop and disable both units, run `systemctl --user disable --now foreman-telegram-relay foreman-telegram-watch`. This stops delivery. Work already started by an agent can continue.

## Tests

From the checkout, run the offline tests. The tests use fake Telegram endpoints, local fixtures and simulated sessions.

```bash
for file in *.sh; do bash -n "$file" || exit 1; done
python3 -IB -m unittest discover -s . -p 'test_*.py'
systemd-analyze --user verify systemd/*.service
```

[Apache License 2.0](LICENSE)


## After a reboot

Enable both user units for login startup. They can start before herdr. The relay retries until the selected session returns. It never launches a replacement agent. A resumed session may have a new pane ID. The original enrollment still identifies its jobs, while a fresh process check and heartbeat authorize delivery.

Claude Code must report the same session through herdr and its current PID record in the default Claude sessions directory. A replacement Gemini process must run with `--no-server` and an explicit conversation ID via `--conversation`, `--resume` or `-r`. Codex still needs the selected thread writer. Missing or duplicate registrations prevent native delivery. Check the route and empty composer after recovery. Local selection is required for a different conversation or a changed footer.

## Desktop and TUI

Use the same probe, preview and selection steps from the actual agent terminal. For Desktop, install the Linux core CLI at ~/.local/bin/hc on the same host as the services. The probe uses HC_TERMINAL_ID. The TUI uses HERDR_PANE_ID. Changing between Desktop and TUI requires a new probe and selection. Restarting the same backend allows a changed terminal address.

Desktop uses local live terminals only. Both named tabs and direct hc run processes are eligible. An hc attach viewer can mirror status but cannot serve as the agent. The relay checks Linux foreground process groups, controlling terminal and session evidence twice. It never uses tab names as identity. A private Claude session directory must remain owner-only if the shell creates group-writable records.

Desktop needs a reported agent status and verifiable local process data. Codex must expose the thread writer and rollout to the service account. Gemini must report as agy and explicitly resume the selected conversation. Missing evidence blocks delivery. The relay does not start or restore agents. Keep the composer empty for enrollment and delivery. A timed-out submission may still arrive, so verify before resending.


### Telegram acknowledgements

“Steering request submitted” confirms a working-turn submission. “Sent” confirms idle or done submission, including acceptance by the Codex queue. “Queued” means the relay held that specific request for later dispatch. A working Gemini session waits for idle. These receipts do not confirm a claim or completion.
