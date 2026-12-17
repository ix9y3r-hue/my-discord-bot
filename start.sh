#!/bin/sh
set -u

BOT_PID=0
HEALTH_PID=0
LOG_PID=0
POT_PID=0

cleanup() {
    if [ "$LOG_PID" -gt 0 ]; then
        kill "$LOG_PID" 2>/dev/null || true
    fi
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

# Set DISABLE_POT_SERVER=1 to skip the PO Token provider (frees RAM on 512 MB plans).
# Only clients that need a PO Token (mweb, web_safari) depend on it.
if [ "${DISABLE_POT_SERVER:-0}" = "1" ]; then
    echo "PO Token provider disabled by DISABLE_POT_SERVER=1"
else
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
fi

# --- Retry loop with intelligent backoff ---
# Keep the health server alive, but leave Discord alone after a 429.
BACKOFF=60
MAX_BACKOFF=3600
LOG_PID=0

while :; do
    : > /tmp/bot_run.log
    python /app/main.py > /tmp/bot_run.log 2>&1 &
    BOT_PID=$!
    # Stream the bot log while preserving Python's actual exit status.
    tail -n +1 -f /tmp/bot_run.log &
    LOG_PID=$!
    wait "$BOT_PID"
    STATUS=$?
    BOT_PID=0
    if [ "$LOG_PID" -gt 0 ]; then
        kill "$LOG_PID" 2>/dev/null || true
        wait "$LOG_PID" 2>/dev/null || true
        LOG_PID=0
    fi

    if [ "$STATUS" -eq 0 ]; then
        echo "Bot process exited normally."
        break
    fi

    if grep -q "Discord 429 Too Many Requests" /tmp/bot_run.log 2>/dev/null; then
        echo "Discord HTTP 429 detected during login."
        # One slow retry per cooldown (default 1 hour) keeps the bot from staying
        # offline forever after a temporary block, without hammering Discord.
        # Set DISCORD_429_COOLDOWN_SECONDS=0 to keep the old "wait for manual restart" mode.
        COOLDOWN="${DISCORD_429_COOLDOWN_SECONDS:-3600}"
        case "$COOLDOWN" in ''|*[!0-9]*) COOLDOWN=3600 ;; esac
        if [ "$COOLDOWN" -gt 0 ]; then
            echo "Waiting ${COOLDOWN}s before ONE more login attempt. The health server stays online."
            sleep "$COOLDOWN"
            continue
        fi
        echo "Automatic retries are DISABLED. Manually restart this Render service ONCE after checking the diagnostics."
        while :; do
            sleep 86400
        done
    fi

    echo "Bot process exited with status $STATUS; retrying in $BACKOFF seconds."
    sleep "$BACKOFF"

    if [ "$BACKOFF" -lt "$MAX_BACKOFF" ]; then
        BACKOFF=$((BACKOFF * 2))
        if [ "$BACKOFF" -gt "$MAX_BACKOFF" ]; then
            BACKOFF=$MAX_BACKOFF
        fi
    fi
done
exit "$STATUS"
