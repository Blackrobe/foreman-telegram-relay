# Foreman Telegram Relay

Send instructions from one paired private Telegram chat to a local herdr terminal running Claude Code, Codex or Gemini. The Linux relay uses Python 3.11 or newer, SQLite, Bash, systemd user services and either the Desktop core CLI at `~/.local/bin/hc` or the TUI CLI at `~/.local/bin/herdr`.

**Trust the entire local account.** The selected destination consists of a provider and a pane address. A reused address can send messages to the wrong program, including a shell. Desktop uses `hc send --force`. TUI uses `herdr pane run`. Enter can submit an existing draft, answer a dialog or run a shell command. Use dedicated terminals and check their addresses after a restart. Every local process with access to the helper can claim jobs and send replies. Read [SECURITY.md](SECURITY.md) before installation.

## Install

Run `bash install.sh` once from this checkout. It installs inert files and refuses to overwrite existing state. Create a dedicated bot with BotFather. From a local shell run

```bash
app="$HOME/.local/share/foreman-telegram-relay"
python3 -IB "$app/pair.py"
```

Enter the bot token at the hidden prompt. Send the one-time pairing code to the bot privately within three minutes. The poller verifies the bot, webhook and paired owner. It only accepts incoming messages from that private owner. Forwarded messages, old messages and captions are accepted. Media without text produces a description of the attachment type. The relay does not download attachments.

## Select a pane

Use actual terminal addresses from your installation. Replace these examples.

```bash
python3 -IB "$app/select_foreman.py" select claude t7
python3 -IB "$app/select_foreman.py" enroll gpt w1:p2
python3 -IB "$app/select_foreman.py" enroll gemini t8
systemctl --user daemon-reload
systemctl --user enable --now foreman-telegram-relay foreman-telegram-watch
python3 -IB "$app/foremen_telegram.py" check
```

Alternatively, run `probe PROVIDER` in the destination terminal to save its address, then `preview PROVIDER` and `select PROVIDER` from a shell. `enroll` saves a route without switching. Each command accepts an explicit final pane argument. Follow [SKILL.md](SKILL.md) in the receiving agents.

For upgrades stop both units, back up the app and private state, finish outstanding work and replace the Python files, watch.sh and SKILL.md. Remove obsolete relay_once.sh. Keep a copy of the old foreman and enrollment JSON profiles under a private pre-direct-backup subdirectory in the state directory before reselecting. Startup reads scopes from those profiles and from legacy-scopes.jsonl, which retains prior session scopes on selection. A deleted session cannot be reconstructed from a digest alone. Re-select or enroll each current pane. Existing profiles with a pane remain readable. On startup the poller migrates old queues and removes obsolete lease tables. A legacy pending job inherits the selected route. Restart both units. The services resume at user login after a reboot. They cannot launch or restore agents. Re-select changed addresses explicitly.

## Telegram and local commands

- `/start` and `/help` show help. `/status` and `/route` show the configured pane, its reported state and outstanding deliveries.
- `/route claude`, `/route gpt` and `/route gemini` switch subsequent requests. Already stored requests retain their destinations. Optional `/claude TEXT`, `/gpt TEXT` and `/gemini TEXT` address the active provider.
- The Desktop relay keeps the original send client alive across a 12-second draft wait. It checks the same client again without retyping the instruction. A working turn gets a steer. Idle and other states get the same one-time terminal submission. No screen text or process identity is inspected. The backend may still wait or refuse. An unavailable backend or unknown status keeps the request queued until the backend reports a state. A nonzero command exit during submission schedules an atomic pickup without retyping the instruction. A missing selection file returns a no-pane notice. A queued receipt identifies a known offline destination or a missing transport. A submission receipt does not guarantee a claim.
- Messages appear as `[Telegram] Q: ...`. Line breaks display as ↵ and tabs as ⇥. Repeated displays include a unique tag. Match the whole displayed string to get the original message.
- `foremen_telegram.py serve` runs one poller. `provider` and `check` show configuration and status. `pending` shows the oldest unclaimed display for the active route. `match` consumes one JSON string from stdin. `progress ID`, `reply ID` and `notify` take plain text on stdin. `unfinished` lists previously claimed requests without executing them again. Treat this output as private.
- `monitor FIRST-LAST PROVIDER` records a range. Exit 3 means waiting for acknowledgement, 0 means already handled, and 1 indicates failure. `handled LAST` advances the reviewed cursor. The watcher polls every six minutes. The internal inbox-reset command clears the old acknowledgement silently after rotation. Failed prompts retry on the next poll. Submitted prompts repeat every six minutes until acknowledged. The sole automatic Telegram alert comes once after the oldest unread report reaches 30 minutes. From then on, use the exact `handled LAST TOKEN` from the current prompt. Earlier acknowledgements cannot advance the new file. Write worker names to `~/.config/foreman-telegram-relay/mail/workers.txt`, one per line. Inbox records in `inbox-foreman.log` use `YYYY-MM-DD HH:MM UTC | worker | event | body` or WIB. Only line ranges are sent. The active Foreman reviews all outstanding handoffs between Foremen because the cursor is shared. A matching header triggers review from the line after the last acknowledgement through the newest matching line. A scan never counts as an acknowledgement. Explicit worker handoffs using `TIME WORKER → Claude Foreman | body` also trigger review. Set `FOREMAN_WORKER_FILTER=detailed` on the watcher to suppress routine lifecycle events.
- `select_foreman.py reconciled` lists unfinished IDs. Supply the complete list only after manually reconciling those requests. It closes jobs without sending or replaying them.

## Failure and recovery

The relay stores each incoming job and Telegram update offset in one transaction. A malformed route produces a notice and leaves the selection unchanged. A failed update rolls back partial work and holds the offset for retry on the next poll. An update with a non-infrastructure error is skipped after three consecutive failures, with a resend notice and a preview when available. Other storage and route I/O failures hold the offset indefinitely. The relay issues one notice after three failures when storage and Telegram are available. A failed route write holds later updates until the selection is installed. An earlier interrupted pickup takes priority over newer instructions on its pane. Warnings become due at 75 seconds. The poller checks between blocking operations and batches notices to target delivery within three minutes. Network delays can extend that time. The relay checks deadlines between updates and outgoing sends. A combined warning groups requests by destination and reason while retaining independent retry counts. Very large bursts use shorter previews or counts to fit one message. Expiry still names each request and withdraws its unsent receipt. Unsubmitted jobs expire after 15 minutes. Submitted and uncertain attempts remain claimable for two hours from the attempt. The paired owner receives a reason and up to 60 characters of the original text. Offline jobs wait for the same address. A timed-out prompt stays matchable. The relay records attempts before calling external transports. It never automatically retypes a terminal prompt. For a Telegram server error or response timeout, the relay tries up to three times in total. An ambiguous timeout can produce a duplicate reply. A crash between reservation and delivery can leave a job unsubmitted. End-to-end exactly-once delivery cannot be guaranteed by the external APIs.

If submission was interrupted, the relay sends a separate pickup instruction and retries failed pickup delivery at the original address. Use `recover-request ID` as directed to claim the original message once. It shares the atomic claim with `match`. If both attempts are interrupted, review pending work manually. After restart check `unfinished` and reconcile work before acting. A failed Telegram chunk does not suppress a later answer. Definite connection failures before sending are retried. A repeated failure of an individual poller step produces one warning after three consecutive failures. Uncertain or rejected output stays in the private SQLite outbox for local review and generates a separate notice. Keep sensitive content out of logs.

Run offline tests with `python3 -IB -m unittest discover -s . -p 'test_*.py'`.
