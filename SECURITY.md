# Security and privacy

## Trust model

Only the paired Telegram owner in a private chat may submit requests. The relay checks the bot identity and webhook. The paired user can forward content, including old messages and captions. Keep the account and bot credentials private.

The entire Linux user account is trusted. Local callers can claim, reply and notify. Terminal addresses are used as configured, even if the foreground program changes. Forced terminal input may accept a dialog or run a command. Use dedicated panes, maintain them across restarts and minimize the agent account's privileges. The receiving agent remains responsible for normal authorization and approval rules.

## Data exposure

- Telegram bot messages travel through Telegram's servers. Keep sensitive content out of chat.
- Normal prompts may appear in local process arguments, terminal history and agent transcripts. Some inputs use a request ID instead. The complete message still reaches the selected agent when claimed.
- The directory `~/.config/foreman-telegram-relay` contains private state. It includes the bot token in `pair.json`, the paired owner identifier, a SQLite database, pending messages, replies and local worker mail. Failed or unfinished deliveries can remain on disk. Owner-only permissions are not encryption.
- Never include state, credentials, pairing codes, raw logs, transcripts or database exports in commits, issues or screenshots. Keep the installation separate from this checkout.

## If access is compromised

Stop both services, revoke the token through BotFather, secure the paired account and inspect the agent's actual activity. Stopping the relay does not undo a command. Re-establish trust and pair a new bot before restoring service. For a vulnerability report, use a private reporting channel with the maintainer and supply a minimal reproduction using synthetic data.
