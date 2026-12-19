# Security and privacy

## Trust model

Run the relay on a trusted, single-user Linux account. Processes running as that user can read state or modify the relay. Process ancestry, pane identity, session IDs, locks and heartbeats help prevent accidental cross-session delivery. They do not isolate mutually untrusted programs or protect a compromised Telegram account.

The relay accepts direct text from the paired private user. Forwarded messages, groups and bots are excluded. The agent is responsible for verifying the full displayed request with the helper and applying its own approval rules. The relay cannot enforce an agent's behavior. Do not grant broad permissions solely to avoid prompts.

## Data exposure

- Telegram bot messages travel through Telegram's servers. Keep sensitive content out of chat.
- Normal prompts may appear in local process arguments, terminal history and agent transcripts. Some inputs use a request ID instead. The complete message still reaches the selected agent when claimed.
- The directory `~/.config/foreman-telegram-relay` contains private state. It includes the bot token in `pair.json`, user and session identifiers, a SQLite database, pending messages, replies and local worker mail. Failed or unfinished deliveries can remain on disk. Owner-only permissions are not encryption.
- Never include state, credentials, pairing codes, raw logs, transcripts or database exports in commits, issues or screenshots. Keep the installation separate from this checkout.

## If access is compromised

Stop both services, revoke the token through BotFather, secure the paired account and inspect the agent's actual activity. Stopping the relay does not undo a command. Re-establish trust and pair a new bot before restoring service. For a vulnerability report, use a private reporting channel with the maintainer and supply a minimal reproduction using synthetic data.
