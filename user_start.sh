#!/usr/bin/env bash
# Idempotent launcher for the voice chatbot (port 8082).
# Logs: logs/start.log ; pid: logs/server.pid
set -uo pipefail
cd "$(dirname "$0")"
mkdir -p logs data/tts

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a logs/start.log; }

# 1) Python Edge-TTS dependency (idempotent). Falls back to browser TTS if unavailable.
if ! python3 -c "import edge_tts" >/dev/null 2>&1; then
  log "edge-tts not found, installing (pip --user) ..."
  if pip3 install --break-system-packages --user edge-tts >>logs/start.log 2>&1; then
    log "edge-tts installed"
  else
    log "WARN: edge-tts install failed; browser speech synthesis will be used"
  fi
else
  log "edge-tts already installed"
fi

# 2) Already running?
if curl -fsS --max-time 2 http://127.0.0.1:8082/health >/dev/null 2>&1; then
  log "server already healthy on :8082, nothing to do"
  exit 0
fi

# 3) Start server
log "starting node server.js on :8082 ..."
nohup node server.js >>logs/start.log 2>&1 &
echo $! > logs/server.pid
sleep 1.2

if curl -fsS --max-time 3 http://127.0.0.1:8082/health >/dev/null 2>&1; then
  log "server is up (pid $(cat logs/server.pid))"
else
  log "ERROR: server did not become healthy; see logs/start.log"
  exit 1
fi
