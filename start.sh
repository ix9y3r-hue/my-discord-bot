#!/bin/sh
set -u

BOT_PID=0
POT_PID=0

start_pot() {
    setsid sh -c '
        cd /root/bgutil-ytdlp-pot-provider/server/node_modules
        while :; do
            deno run --allow-env --allow-net --allow-ffi=. --allow-read=. ../src/main.ts --host 127.0.0.1 || true
            echo "PO Token provider exited; restarting in 2 seconds"
            sleep 2
        done
    ' &
    POT_PID=$!
}

cleanup() {
    [ "$BOT_PID" -gt 0 ] && kill "$BOT_PID" 2>/dev/null || true
    if [ "$POT_PID" -gt 0 ]; then
        kill -TERM "-$POT_PID" 2>/dev/null || kill "$POT_PID" 2>/dev/null || true
    fi
}
trap cleanup TERM INT EXIT

start_pot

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
cleanup
trap - TERM INT EXIT
exit "$STATUS"
