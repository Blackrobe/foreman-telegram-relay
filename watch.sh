#!/usr/bin/env bash
# Run as the single foreman-telegram-watch user unit. Optional directory for isolated tests.
set -euo pipefail
umask 077
if [[ ${1:-} == --handled ]]; then
    # Explicitly acknowledge a contiguous range already reviewed during a turn.
    mail=${3:-"$HOME/.config/foreman-telegram-relay/mail"}
    [[ ${2:-} =~ ^[1-9][0-9]*$ ]] && (( $2 <= $(wc -l < "$mail/inbox-foreman.log") )) || exit 2
    printf '%s\n' "$2" > "$mail/.foreman-handled.next"
    mv -f -- "$mail/.foreman-handled.next" "$mail/.foreman-handled"
    exit 0
fi
helper="$(dirname -- "$0")/foremen_telegram.py"
mail=${2:-"$HOME/.config/foreman-telegram-relay/mail"}
inbox="$mail/inbox-foreman.log"
workers="$mail/workers.txt"
case ${FOREMAN_WORKER_FILTER:-default} in
    default) ignored='^(ACK|PROGRESS|INFO)$' ;;
    detailed) ignored='^(EXECUTED|EXECUTING|ACK|CHECKPOINT|ORG_RESTORED|WORKER_PROGRESS|START|ORG|ORG_WAIT|INFO|RESUMED|GATE_REFRESH|STATUS|SWEEP_STARTED|GATES_HOLD|DRAINING|POST_CHECK|WRAPPED|AS[0-9]+)$' ;;
    *) printf '%s\n' 'Unknown FOREMAN_WORKER_FILTER' >&2; exit 2 ;;
esac
cursor="$mail/.foreman-watch-pos"
errors="$mail/foreman-telegram-watch.err"
[[ -r $inbox && -r $workers ]]
save_position() {
    printf '%s\n' "$1" > "$cursor.next"
    mv -f -- "$cursor.next" "$cursor"
}
if [[ ! -e $cursor ]]; then
    save_position "$(wc -l < "$inbox")"
fi
read -r n < "$cursor"
[[ $n =~ ^[0-9]+$ ]]
failures=0
readonly poll_seconds=360
wait_for_inbox_poll() {
    sleep "$poll_seconds"
}
while :; do
    provider=$(/usr/bin/python3 -IB "$helper" provider)
    t=$(wc -l < "$inbox")
    if (( t < n )); then
        printf '%s | Inbox shorter than cursor. Check rotation.\n' "$(TZ=UTC date '+%F %R UTC')" >> "$errors"
        exit 1
    fi
    if (( t > n )); then
        start=$n
        if [[ -s $mail/.foreman-handled ]]; then
            read -r handled < "$mail/.foreman-handled"
            if [[ $handled =~ ^[1-9][0-9]*$ ]] && (( handled > n && handled <= t )); then
                start=$handled
            fi
        fi
        # Match headers only. Never send message bodies to the agent or the journal.
        range=$(awk -v ignored="$ignored" -v provider="$provider" -F '[[:space:]]*[|][[:space:]]*' -v start="$start" -v end="$t" '
            FILENAME == ARGV[1] {
                if ($0 ~ /^[A-Za-z0-9_-]+$/) owned[$0]=1
                next
            }
            FNR <= start || FNR > end || NF < 4 || $1 !~ /^[0-9: -]*(UTC|WIB)$/ { next }
            ($2 ~ /^(CLAUDE|GEMINI|GPT)_FOREMAN$/ && $3 == ("TO_" provider "_FOREMAN")) ||
            (($2 in owned) && $3 !~ ignored) {
                if (!first) first=FNR
                last=FNR
            }
            END { if (first) print first "-" last }
        ' "$workers" "$inbox")
        result=0
        if [[ -n $range ]]; then
            timeout 30s /usr/bin/python3 -IB "$helper" monitor "$range" "$provider" >/dev/null 2>&1 || result=$?
        fi
        if (( result == 3 )); then
            wait_for_inbox_poll
            continue
        fi
        if (( result == 0 )); then
            save_position "$t"
            n=$t
            failures=0
        else
            failures=$((failures+1))
            if (( failures >= 5 )); then
                printf '%s | Five queue failures for lines %s. Cursor held at %s.\n' "$(TZ=UTC date '+%F %R UTC')" "$range" "$n" >> "$errors"
                exit 1
            fi
        fi
    fi
    wait_for_inbox_poll
done
