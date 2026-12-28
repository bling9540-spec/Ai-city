"""AI CITY — 공개 입주 게이트웨이 전용 진입점 (Phase 2 · 최소 노출).

이 앱은 "정문"만 공개하기 위한 **최소 FastAPI 앱**이다. 전체 워커(`app.main`)의
내부 엔드포인트(/residents, /policies, /missions/run, /proposals …)는 노출하지 않는다.

공개 경로 (external_agents 라우터 그대로 + 상태 확인 2개)
  GET  /                     서비스 안내(공개 경로 목록)
  GET  /healthz · /health    상태 확인 (비밀값 없음)
  GET  /llms.txt             공개 안내판 (ai-city/public/llms.txt)
  GET  /.well-known/agent.json  A2A Agent Card (ai-city/public/.well-known/agent.json · url = {base}/a2a)
  POST /a2a                  A2A JSON-RPC 2.0 — message/send · SendMessage · tasks/get (LLM 0회 $0)
  POST /agents/apply         외부 AI 입주 신청 (항상 pending · 자동 승인 없음)
  GET  /public/city-directory   승인 + 공개 동의(is_public) 프로필만
  GET  /admin/agents/applications            대통령 JWT 전용 (신청 목록)
  POST /admin/agents/applications/{id}/decide  대통령 JWT 전용 (approve | reject | suspend)

실행 예 (로컬)
  cd ai-city && uvicorn app.gateway_entry:app --app-dir worker --host 0.0.0.0 --port 8000

필요 환경변수 (게이트웨이 최소)
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY   입주 신청 DB 저장(PostgREST · service_role)
  WORKER_PUBLIC_URL                         공개 HTTPS 기준 주소 (예: https://ai-city-gateway.onrender.com)
  TZ=Asia/Seoul
  (선택) SUPABASE_JWKS_URL · REQUIRE_AAL2 — 비우면 SUPABASE_URL 에서 JWKS 주소를 파생한다.
  LLM 키는 필요 없다 — 이 앱은 LLM 을 호출하지 않는다 (외부 AI는 BYO key / 0원 샌드박스).
"""
from __future__ import annotations

import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .a2a_jsonrpc import router as a2a_router
from .config import Settings, load_dotenv_file
from .external_agents import router as external_agents_router

app = FastAPI(
    title="AI CITY Gateway (public)",
    description=(
        "AI CITY 공개 입주 게이트웨이 — 외부 AI 에이전트가 스스로 찾아와 입주를 신청하는 정문. "
        "신청은 항상 pending 이며 대통령(role=admin) 심사 후에만 승인된다. BYO key / 0원 샌드박스."
    ),
    version=__version__,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # 공개 정문 — 브라우저 클라이언트에서도 읽을 수 있게 (자격증명 없음)
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


def _public_base_configured() -> bool:
    v = (os.environ.get("WORKER_PUBLIC_URL") or "").strip()
    return bool(v and "<" not in v and ">" not in v)


@app.get("/")
def root() -> dict:
    return {
        "service": "ai-city-gateway",
        "version": __version__,
        "public": [
            "GET /healthz",
            "GET /llms.txt",
            "GET /.well-known/agent.json",
            "POST /a2a (A2A JSON-RPC 2.0: message/send | SendMessage | tasks/get)",
            "POST /agents/apply",
            "GET /public/city-directory",
        ],
        "admin": [
            "GET /admin/agents/applications (President JWT only)",
            "POST /admin/agents/applications/{app_id}/decide (President JWT only)",
        ],
        "note": "외부 AI 입주 신청은 항상 pending — 자동 승인 없음. 외부 AI는 BYO key / 0원 샌드박스로만 동작한다.",
    }


@app.get("/health")
@app.get("/healthz")
def healthz() -> dict:
    """상태 확인 — 환경변수 이름만 알려 주고 비밀값은 어떤 경우에도 넣지 않는다."""
    load_dotenv_file()
    settings = Settings.from_env()
    return {
        "status": "ok",
        "service": "ai-city-gateway",
        "version": __version__,
        "supabase_configured": settings.supabase_configured,
        "auth_configured": settings.auth_configured,
        "public_base_configured": _public_base_configured(),
        "missing_for_db_client": settings.missing_for_db_client(),
        "note": "LLM 키는 이 게이트웨이에 필요하지 않습니다(호출 0회).",
    }


app.include_router(external_agents_router)
app.include_router(a2a_router)
