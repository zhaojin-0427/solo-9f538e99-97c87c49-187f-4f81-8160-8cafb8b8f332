#!/usr/bin/env bash
# 本地无 Docker 环境下的等价拓扑验证：
#   两个独立 SQLite 文件 == 两个独立容器 + 两个独立数据卷
#   两台仪器作为独立子进程运行（与 Compose 中的独立容器一一对应）
#
# 生产形态请使用：docker compose up --build
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
DATA_DIR="${SQLITE_DIR:-/tmp/sealtest-data}"
PORT="${APP_PORT:-8000}"
rm -rf "$DATA_DIR"
mkdir -p "$DATA_DIR"

export STORAGE_DRIVER=sqlite
export SQLITE_DIR="$DATA_DIR"
export APP_PORT="$PORT"
export INSTRUMENT_URLS='["http://127.0.0.1:8081","http://127.0.0.1:8082"]'

cleanup() {
  jobs -p | xargs -r kill 2>/dev/null || true
}
trap cleanup EXIT

(
  cd "$ROOT"
  APP_URL="http://127.0.0.1:$PORT" INSTRUMENT_ID=INS-A INSTRUMENT_PORT=8081 \
    SAMPLE_MS=200 AUTO_DEMO=1 AUTO_CYCLE_SAMPLES=40 FIXTURE_POOL="F1,F3" \
    python3 -u instrument/simulator.py
) &
(
  cd "$ROOT"
  APP_URL="http://127.0.0.1:$PORT" INSTRUMENT_ID=INS-B INSTRUMENT_PORT=8082 \
    SAMPLE_MS=200 AUTO_DEMO=1 AUTO_CYCLE_SAMPLES=45 FIXTURE_POOL="F2,F4" \
    python3 -u instrument/simulator.py
) &

cd "$ROOT"
python3 -u -m app.server
