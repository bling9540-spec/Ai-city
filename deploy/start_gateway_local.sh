#!/usr/bin/env bash
# AI CITY — 공개 입주 게이트웨이 로컬 실행 (0원 · LLM 키 불필요)
# 사용법:
#   cd ai-city && bash deploy/start_gateway_local.sh
#   (환경변수는 셸 환경 또는 ai-city/.env 에서 읽는다 — deploy/.env.gateway.example 참고)
set -euo pipefail
cd "$(dirname "$0")/.."

python3 -m pip install -q -r deploy/requirements-gateway.txt

exec uvicorn app.gateway_entry:app \
  --app-dir worker \
  --host "${HOST:-127.0.0.1}" \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips='*'
