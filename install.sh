#!/usr/bin/env bash
# Install inert files only. Pairing, enrollment and service startup are explicit.
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
app="$HOME/.local/share/foreman-telegram-relay"
state="$HOME/.config/foreman-telegram-relay"
units="$HOME/.config/systemd/user"
if [[ -e $app || -L $app || -e $state || -L $state ]]; then
    echo 'Existing installation or state found. See README for upgrades.' >&2
    exit 1
fi
for unit in systemd/*.service; do
    target=$units/${unit##*/}
    if [[ -e $target || -L $target ]]; then
        echo 'A user unit already exists. Installation stopped.' >&2
        exit 1
    fi
done
install -d -m 700 "$app" "$state" "$state/mail"
mkdir -p "$units"
install -m 600 foremen_telegram.py routing.py select_foreman.py pair.py SKILL.md "$app/"
install -m 700 watch.sh relay_once.sh "$app/"
install -m 600 systemd/*.service "$units/"
touch "$state/mail/inbox-foreman.log" "$state/mail/workers.txt"
echo 'Installed. Services have not been started. Continue with pairing in README.md.'
