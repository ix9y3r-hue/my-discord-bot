#!/bin/sh
set -u

BOT_PID=0
HEALTH_PID=0
POT_PID=0

cleanup() {
    if [ "$BOT_PID" -gt 0 ]; then
        kill "$BOT_PID" 2>/dev/null || true
    fi
    if [ "$HEALTH_PID" -gt 0 ]; then
        kill "$HEALTH_PID" 2>/dev/null || true
    fi
    if [ "$POT_PID" -gt 0 ]; then
        kill -TERM "-$POT_PID" 2>/dev/null || kill "$POT_PID" 2>/dev/null || true
    fi
}

on_signal() {
    cleanup
    exit 143
}

trap cleanup EXIT
trap on_signal TERM INT

# Keep Render's required public HTTP port open independently of Discord.
export EXTERNAL_HEALTH_SERVER=1
python -u -c 'import os; from flask import Flask; app=Flask("render_health"); app.add_url_rule("/", "home", lambda: "I am alive"); app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")), use_reloader=False)' &
HEALTH_PID=$!

HEALTH_READY=0
for _ in $(seq 1 30); do
    if python -c 'import os, urllib.request; urllib.request.urlopen("http://127.0.0.1:" + os.getenv("PORT", "8080") + "/", timeout=1).read()' >/dev/null 2>&1; then
        HEALTH_READY=1
        break
    fi
    sleep 1
done
if [ "$HEALTH_READY" -ne 1 ]; then
    echo "Render health server did not open the configured port."
    exit 1
fi

setsid sh -c '
    cd /root/bgutil-ytdlp-pot-provider/server/node_modules || { echo "PO Token provider directory missing"; exit 1; }
    while :; do
        deno run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts --host 127.0.0.1 || true
        echo "PO Token provider exited; restarting in 2 seconds"
        sleep 2
    done
' &
POT_PID=$!

POT_READY=0
for _ in $(seq 1 30); do
    if python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1).read()' >/dev/null 2>&1; then
        POT_READY=1
        break
    fi
    sleep 1
done
if [ "$POT_READY" -ne 1 ]; then
    echo "PO Token provider did not open port 4416 within 30 seconds."
    echo "YouTube extraction WILL fail without it. Check the deno logs above."
fi

# Discord can temporarily reject logins with a global 429. Keep the health
# server alive and retry without restarting the Render container.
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
