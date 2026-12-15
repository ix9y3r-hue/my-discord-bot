#!/bin/sh
set -u

BOT_PID=0
(
    cd /root/bgutil-ytdlp-pot-provider/server/node_modules || { echo "PO Token provider directory missing"; exit 1; }
    while :; do
        deno run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts --host 127.0.0.1 || true
        echo "PO Token provider exited; restarting in 2 seconds"
        sleep 2
    done
) &
POT_PID=$!

cleanup() {
    if [ "$BOT_PID" -gt 0 ]; then
        kill "$BOT_PID" 2>/dev/null || true
    fi
    kill "$POT_PID" 2>/dev/null || true
}

on_signal() {
    cleanup
    exit 143
}

trap cleanup EXIT
trap on_signal TERM INT

# Give the local token provider a short startup window before the bot starts.
for _ in $(seq 1 20); do
    if python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1).read()' >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

# Discord can temporarily reject logins with a global 429. Avoid rapid
# container restarts and repeated login attempts: retry with capped backoff.
BACKOFF=60
while :; do
    python /app/main.py &
    BOT_PID=$!
    wait "$BOT_PID"
    STATUS=$?
    BOT_PID=0

    if [ "$STATUS" -eq 0 ]; then
        echo "Bot process exited normally."
        break
    fi

    echo "Bot process exited with status $STATUS; retrying in $BACKOFF seconds."
    sleep "$BACKOFF"

    if [ "$BACKOFF" -lt 900 ]; then
        BACKOFF=$((BACKOFF * 2))
        if [ "$BACKOFF" -gt 900 ]; then
            BACKOFF=900
        fi
    fi
done

exit "$STATUS"
