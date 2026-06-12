#!/usr/bin/env bash
# 启动 AgentExchange MVP。依赖环境变量 DATABASE_URL（可放 .env）。
set -e
cd "$(dirname "$0")"
if [ ! -d venv ]; then
  python3 -m venv venv
  ./venv/bin/pip install -q -r requirements.txt
fi
if [ -f .env ]; then
  set -a; source .env; set +a
fi
exec ./venv/bin/uvicorn app.api:app --host 0.0.0.0 --port "${PORT:-8160}"
