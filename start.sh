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
trap cleanup TERM INT EXIT

# Give the local token provider a short startup window before the bot starts.
for _ in $(seq 1 20); do
    if python -c 'import urllib.request; urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1).read()' >/dev/null 2>&1; then
        break
    fi
    sleep 1
done

python /app/main.py &
BOT_PID=$!
wait "$BOT_PID"
STATUS=$?
kill "$POT_PID" 2>/dev/null || true
wait "$POT_PID" 2>/dev/null || true
trap - TERM INT EXIT
exit "$STATUS"
