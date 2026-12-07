#!/usr/bin/env bash
# Живой smoke: бот 60 c + воркер один проход, оба должны выжить без падений.
#
# ВАЖНО: фоновые (&) процессы в неинтерактивном shell ИГНОРИРУЮТ SIGINT —
# поэтому timeout без -s (шлёт SIGTERM, его не игнорируют) с добитием -k 5.
set -e

timeout -k 5 60 python -m app.runner &
RUNNER_PID=$!
sleep 20
timeout -k 5 40 python -m worker.main &
WORKER_PID=$!

# 124 = таймаут отработал штатно, 143 = SIGTERM подхвачен, 0 = чистый выход
wait $RUNNER_PID || code=$?
if [ "${code:-0}" -ne 0 ] && [ "${code:-0}" -ne 124 ] && [ "${code:-0}" -ne 143 ]; then
  echo "runner упал с кодом $code"; exit "$code"
fi
wait $WORKER_PID || code2=$?
if [ "${code2:-0}" -ne 0 ] && [ "${code2:-0}" -ne 124 ] && [ "${code2:-0}" -ne 143 ]; then
  echo "worker упал с кодом $code2"; exit "$code2"
fi
echo "SMOKE OK: оба сервиса прожили отведённое время без падений"
