#!/usr/bin/env bash
# Живой smoke: бот 60 c + воркер один проход, оба должны выжить без падений.
set -e

timeout -s INT 60 python -m app.runner &
RUNNER_PID=$!
sleep 20
timeout -s INT 40 python -m worker.main &
WORKER_PID=$!

wait $RUNNER_PID || code=$?
if [ "${code:-0}" -ne 124 ] && [ "${code:-0}" -ne 0 ]; then exit "$code"; fi
wait $WORKER_PID || code2=$?
if [ "${code2:-0}" -ne 124 ] && [ "${code2:-0}" -ne 0 ]; then exit "$code2"; fi
echo "SMOKE OK: оба сервиса прожили отведённое время без падений"
