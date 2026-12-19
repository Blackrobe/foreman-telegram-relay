#!/usr/bin/env bash
# No Enter fallback. The relay verifies the full display against the stored question.
set -eu
[[ $# == 2 && $1 =~ ^w[[:alnum:]]+:p[[:alnum:]]+$ ]] || exit 2
prefix='[Telegram] Q: '
monitor='^Inbox monitor: review lines [0-9]+-[0-9]+$'
if [[ $2 != "$prefix"?* ]]; then
  [[ $2 =~ $monitor ]] || exit 2
fi
exec "$HOME/.local/bin/herdr" agent prompt "$1" "$2"
