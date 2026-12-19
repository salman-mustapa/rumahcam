#!/usr/bin/env sh
set -eu

WORKERS_FILE="/config/v380_workers.tsv"
LEGACY_CFG="/config/camera.cfg"
RELOAD_FILE="/config/reload.ts"

mkdir -p /config

get_reload_stamp() {
  if [ -f "$RELOAD_FILE" ]; then
    cat "$RELOAD_FILE" 2>/dev/null || printf '0'
  else
    printf '0'
  fi
}

run_single_worker() {
  CAM_ID="$1"
  CAM_IP="$2"
  CAM_PORT="$3"
  DEV_ID="$4"
  CAM_USER="$5"
  CAM_PASS="$6"
  RTSP_PORT="$7"
  HTTP_PORT="$8"

  STATUS_FILE="/config/status_${CAM_ID}.txt"
  LOG_FILE="/config/decoder_${CAM_ID}.log"

  while true; do
    if [ -z "$DEV_ID" ] || [ -z "$CAM_PASS" ] || [ -z "$CAM_IP" ]; then
      printf 'waiting_password\n' > "$STATUS_FILE"
      sleep 10
      continue
    fi

    printf 'connecting\n' > "$STATUS_FILE"
    echo "[CameraBridge:${CAM_ID}] Connecting ${CAM_IP}:${CAM_PORT} (ID=${DEV_ID}, user=${CAM_USER}, rtsp=:${RTSP_PORT}, http=:${HTTP_PORT})..."
    : > "$LOG_FILE"

    /app/V380Decoder \
      --id "$DEV_ID" \
      --username "$CAM_USER" \
      --password "$CAM_PASS" \
      --ip "$CAM_IP" \
      --port "$CAM_PORT" \
      --source lan \
      --output rtsp \
      --enable-api \
      --rtsp-port "$RTSP_PORT" \
      --http-port "$HTTP_PORT" >"$LOG_FILE" 2>&1 &
    DEC_PID=$!

    trap 'kill "$DEC_PID" 2>/dev/null || true; exit 0' TERM INT

    while kill -0 "$DEC_PID" 2>/dev/null; do
      if grep -q '\[AUTH\] success' "$LOG_FILE" 2>/dev/null; then
        printf 'connected\n' > "$STATUS_FILE"
      fi
      sleep 2
    done

    wait "$DEC_PID" 2>/dev/null || true

    if grep -q 'invalid username' "$LOG_FILE" 2>/dev/null; then
      printf 'auth_invalid_username\n' > "$STATUS_FILE"
      echo "[CameraBridge:${CAM_ID}] Auth rejected: invalid username (1011)."
      sleep 60
    elif grep -q 'invalid password' "$LOG_FILE" 2>/dev/null; then
      printf 'auth_invalid_password\n' > "$STATUS_FILE"
      echo "[CameraBridge:${CAM_ID}] Auth rejected: invalid password (1012)."
      sleep 60
    elif grep -q 'invalid device id' "$LOG_FILE" 2>/dev/null; then
      printf 'auth_invalid_device_id\n' > "$STATUS_FILE"
      echo "[CameraBridge:${CAM_ID}] Auth rejected: invalid device ID (1018)."
      sleep 60
    else
      printf 'reconnecting\n' > "$STATUS_FILE"
      echo "[CameraBridge:${CAM_ID}] Disconnected, reconnecting in 8s..."
      sleep 8
    fi
  done
}

CHILD_PIDS=""

stop_all_workers() {
  for p in $CHILD_PIDS; do
    kill "$p" 2>/dev/null || true
  done
  # Also ensure any V380Decoder child binaries are terminated cleanly
  pkill -f '/app/V380Decoder' 2>/dev/null || true
  for p in $CHILD_PIDS; do
    wait "$p" 2>/dev/null || true
  done
  CHILD_PIDS=""
}

trap 'stop_all_workers; exit 0' TERM INT

while true; do
  STAMP="$(get_reload_stamp)"
  stop_all_workers

  STARTED=0
  if [ -f "$WORKERS_FILE" ]; then
    while IFS='	' read -r cid cip cport devid cuser cpass rport hport; do
      [ -z "$cid" ] && continue
      case "$cid" in \#*) continue ;; esac
      run_single_worker "$cid" "$cip" "$cport" "$devid" "$cuser" "$cpass" "$rport" "$hport" &
      CHILD_PIDS="$CHILD_PIDS $!"
      STARTED=$((STARTED + 1))
    done < "$WORKERS_FILE"
  fi

  if [ "$STARTED" -eq 0 ]; then
    echo "[CameraBridge] Standby — menunggu kamera V380 dikonfigurasi di RumahCam..."
  else
    echo "[CameraBridge] Supervising ${STARTED} active V380 camera worker(s)."
  fi

  while [ "$(get_reload_stamp)" = "$STAMP" ]; do
    sleep 2
  done
  echo "[CameraBridge] Config change detected — reloading workers..."
done
