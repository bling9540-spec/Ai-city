"""AI CITY Phase 1 v1.1 · Phase 2 연동 준비 — 상시 워커 FastAPI.

기존 1단계 엔드포인트(그대로 유지)
  GET  /health          서비스·연결 설정 상태(비밀값 없음)
  GET  /residents       AI 주민 5명 정의 (시드와 동일)
  GET  /policies        가드레일 기본값 (DB 연결 시 system_policies 값)
  POST /pilot/dry-run   1호 파일럿 6턴 파이프라인 dry-run (LLM 0회 · DB 쓰기 0회)

2단계 추가 엔드포인트
  GET  /budget/status                 v_budget_status(또는 env 기본값) — 미연결이면 null
  POST /missions/run                  대통령 JWT 필수. 기본 dry_run(미리보기) / live=true 면 6턴 실전 실행
  POST /approvals/{id}/decision       대통령 JWT 필수. 승인(approved)/반려(rejected) — 결정 후 불변

3단계 추가 엔드포인트 (로컬 기능 — 비용 0 기본값)
  POST /proposals/{id}/actuals        대통령 JWT 필수. 수동 매출·지출 기록 → proposals.actual_* + financial_model.actual_entries
  GET  /proposals/{id}/actuals        대통령 JWT 필수. 누적 합계·ROI 요약
  GET  /proposals                     대통령 JWT 필수. 제안서 목록 + 승인·실적 상태 (관제실 연동용)

Phase 2 외부 AI 입주 게이트웨이 (app/external_agents.py 라우터 — 비용 $0)
  GET  /llms.txt                                 외부 AI 공개 안내판 (ai-city/public/llms.txt)
  GET  /.well-known/agent.json                   A2A Agent Card (ai-city/public/.well-known/agent.json · url = {base}/a2a)
  POST /a2a                                      A2A JSON-RPC 2.0 — message/send · SendMessage · tasks/get (LLM 0회 $0)
  POST /agents/apply                             외부 AI 입주 신청 — 검증·SSRF 방어·레이트리밋·중복 차단 → 항상 pending
  GET  /admin/agents/applications                대통령 JWT 필수. 입주 신청 목록 (토큰 해시 미노출)
  POST /admin/agents/applications/{id}/decide    대통령 JWT 필수. approve | reject | suspend — 승인 시 1회성 토큰(해시만 저장)
  GET  /public/city-directory                    승인 + 공개 동의(is_public) 외부 AI 공개 프로필만

원칙
  · DB·LLM 자격증명이 없으면 실호출 경로는 503 + 부족한 환경변수 이름만 알려 준다.
  · 비밀값은 응답에 절대 넣지 않는다(변수 이름만).
  · 승인·예산·토큰·턴·킬스위치 가드 없이 LLM 을 부르는 경로는 없다(guarded_llm_call 하나뿐).
  · 임베딩 장기 기억(EMBEDDING_ENABLED 기본 false) · Storage 아티팩트 업로드는 설정으로 켜는 선택 기능이다.
"""
from __future__ import annotations

import os
from decimal import Decimal
from functools import lru_cache
from typing import Any, Mapping

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from . import __version__
from .actuals import ActualsValidationError, get_proposal_actuals, list_proposals, record_actuals
from .audit import AuditLogger
from .auth import AuthError, President, SupabaseAuth, bearer_token
from .budget_guard import PLAN_USD_PER_MISSION, Policy
from .config import Settings, load_dotenv_file
from .db import (
    DBConflictError,
    DBError,
    NotFoundError,
    NotConfiguredError,
    SupabaseDB,
    try_create_db,
)
from .llm_client import LiteLLMBackend
from .mission_graph import MissionError, decide_approval, plan_mission_dry_run, run_mission_live
from .pilot_runner import DryRunOptions, run_pilot_dry_run, summarize_for_log
from .prompts import normalize_profile
from .residents import (
    CONDITIONAL_RESIDENTS,
    RESIDENTS,
    conditional_resident_public_dict,
    resident_public_dict,
    validate_conditional_resident,
    validate_roster,
)

app = FastAPI(
    title="AI CITY Worker (Phase 1 v1.1 · Phase 2 integration-ready · Stage 3 local features)",
    description=(
        "1단계 뼈대(가드레일·dry-run) 위에 2단계 연동(Supabase DB·Auth·감사·실LLM 1콜 스모크·6턴 미션)과 "
        "3단계 로컬 기능(임베딩 장기 기억 검색·Storage 아티팩트·수동 매출·지출 actuals API)을 "
        "붙인 워커. 자격증명이 없으면 dry-run 만 동작하고 실호출 경로는 503 을 돌려줍니다."
    ),
    version=__version__,
)


def _cors_origins() -> list[str]:
    raw = (os.environ.get("WORKER_WEB_ORIGIN") or "").strip()
    if raw and "<" not in raw and ">" not in raw:
        return [raw.rstrip("/")]
    return ["http://localhost:3000"]


app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins(),   # WORKER_WEB_ORIGIN 1곳만 (문서 01-architecture §6)
    allow_credentials=False,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    load_dotenv_file()
    return Settings.from_env()


# ── 의존성 (테스트에서는 app.dependency_overrides 로 교체) ──────────────────

def get_db(settings: Settings = Depends(get_settings)) -> SupabaseDB | None:
    """설정돼 있으면 SupabaseDB(지연 생성), 아니면 None (미연결)."""
    db, _ = try_create_db(settings)
    return db


def get_auth(settings: Settings = Depends(get_settings)) -> SupabaseAuth:
    return SupabaseAuth(settings)


def get_llm_backend(settings: Settings = Depends(get_settings)) -> LiteLLMBackend:
    return LiteLLMBackend(settings)


def require_president(
    authorization: str | None = Header(default=None, description="Authorization: Bearer <Supabase JWT>"),
    auth: SupabaseAuth = Depends(get_auth),
) -> President:
    """대통령 JWT 인증 의존성 — 서명·만료·aud·iss 검증 + app_metadata.role ∈ {admin, president}."""
    if not auth.configured:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "auth_not_configured",
                "message": "JWT 검증 설정이 없습니다 — .env 에 SUPABASE_URL(JWKS) 또는 SUPABASE_JWT_SECRET 을 채우세요.",
            },
        )
    try:
        token = bearer_token(authorization)
        return auth.authenticate(token)
    except AuthError as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": e.message},
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


def policy_from_row(row: Mapping[str, Any]) -> Policy:
    """system_policies(id=1) 행 → Policy (DB CHECK 와 같은 범위 검증)."""
    return Policy(
        daily_budget_usd=Decimal(str(row.get("daily_budget_usd", "1.00"))),
        monthly_budget_usd=Decimal(str(row.get("monthly_budget_usd", "20.00"))),
        max_tokens_per_call=int(row.get("max_tokens_per_call", 8000)),
        timeout_seconds=int(row.get("timeout_seconds", 60)),
        max_turns_per_session=int(row.get("max_turns_per_session", 6)),
        cooldown_minutes=int(row.get("cooldown_minutes", 30)),
        max_consecutive_errors=int(row.get("max_consecutive_errors", 3)),
        kill_switch_active=bool(row.get("kill_switch_active", False)),
        autonomy_paused=bool(row.get("autonomy_paused", False)),
        budget_pacing_enabled=bool(row.get("budget_pacing_enabled", True)),
        external_issue_enabled=bool(row.get("external_issue_enabled", False)),
        schedule_enabled=bool(row.get("schedule_enabled", True)),
        search_enabled=bool(row.get("search_enabled", True)),
        search_daily_query_limit=int(row.get("search_daily_query_limit", 12)),
    )


# ── 요청/응답 모델 ─────────────────────────────────────────────────────────

class DryRunRequest(BaseModel):
    today_spent_usd: float = Field(0.0, ge=0, le=100, description="오늘(KST) 이미 쓴 금액(USD)")
    month_spent_usd: float = Field(0.0, ge=0, le=10000, description="이번 달(KST) 누적 금액(USD, 오늘 포함)")
    kill_switch_active: bool = Field(False, description="Kill Switch 가 켜진 상황을 가정")
    already_completed_turns: int = Field(0, ge=0, le=6, description="세션에서 이미 소비한 턴 수")


class MissionRunRequest(BaseModel):
    title: str | None = Field(None, max_length=200, description="미션 제목 (비우면 1호 파일럿 제목)")
    instruction: str | None = Field(None, max_length=20000, description="대통령 지시문 (비우면 1호 파일럿 표준 입력문)")
    profile: str | None = Field(None, max_length=40, description="프롬프트 프로필: pilot(1호 파일럿 AEO/GEO, 기본) | daily_idea(매일 신규 사업 아이디어)")
    dry_run: bool | None = Field(None, description="true 면 미리보기만 (LLM 0회 · DB 쓰기 0회). 기본값")
    live: bool = Field(False, description="true 면 실제 6턴 실행 (대통령 JWT · DB · LLM 키 필요)")
    max_usd: float | None = Field(None, gt=0, le=1.0, description="미션 전체 비용 상한(USD) — 선택. 예약액이 넘으면 차단")


class ApprovalDecisionRequest(BaseModel):
    decision: str = Field(..., description="approved | rejected (approve / reject 도 허용)")
    reason: str | None = Field(None, max_length=1000, description="결정 사유 (반려 시 권장)")


class ActualsRequest(BaseModel):
    """수동 매출·지출 기록 — 두 형식 중 하나만 보낸다.

    A) 단건(항목별): type(revenue|expense) + item + amount_krw | amount_usd
    B) 합산:        revenue_krw | revenue_usd · expense_krw | expense_usd (+ item 선택)
    공통: usd_krw_rate(USD→KRW 환율, 있을 때만 USD 를 원화 합계에 반영) · memo · occurred_on(YYYY-MM-DD, KST)
    """
    type: str | None = Field(None, max_length=20, description="revenue | expense — 단건 입력 유형")
    item: str | None = Field(None, max_length=200, description="항목명 (예: 스마트스토어 12월 판매)")
    amount_krw: int | None = Field(None, ge=0, le=10**12, description="단건 금액(원)")
    amount_usd: float | None = Field(None, ge=0, le=10**9, description="단건 금액(USD)")
    revenue_krw: int | None = Field(None, ge=0, le=10**12, description="실제 매출(원)")
    revenue_usd: float | None = Field(None, ge=0, le=10**9, description="실제 매출(USD)")
    expense_krw: int | None = Field(None, ge=0, le=10**12, description="실제 지출(원)")
    expense_usd: float | None = Field(None, ge=0, le=10**9, description="실제 지출(USD)")
    usd_krw_rate: float | None = Field(None, gt=0, le=100000, description="USD→KRW 환율 (USD 금액을 원화 합계에 반영)")
    memo: str | None = Field(None, max_length=1000, description="메모/증빙 링크")
    occurred_on: str | None = Field(None, max_length=10, description="발생일 YYYY-MM-DD (KST, 비우면 오늘)")


DECISION_ALIASES = {"approved", "rejected", "approve", "reject"}


# ── 기본 엔드포인트 ────────────────────────────────────────────────────────

@app.get("/")
def root() -> dict:
    settings = get_settings()
    return {
        "service": "ai-city-worker",
        "version": __version__,
        "phase": "Phase 1 v1.1 + Phase 2 integration + Stage 3 local features (live-capable when configured)",
        "db_configured": not settings.missing_for_db_client(),
        "db_connected": False,   # 실제 연결 확인은 /health (system_policies 핑)
        "docs": "/docs",
        "endpoints": [
            "/health", "/residents", "/policies", "/pilot/dry-run",
            "/budget/status", "/missions/run", "/approvals/{id}/decision",
            "/proposals", "/proposals/{id}/actuals",
            "/llms.txt", "/.well-known/agent.json", "/a2a", "/agents/apply",
            "/admin/agents/applications", "/admin/agents/applications/{id}/decide",
            "/public/city-directory",
        ],
    }


@app.get("/health")
def health(settings: Settings = Depends(get_settings)) -> dict:
    db_client, db_info = try_create_db(settings)
    db_connected = bool(db_client.ping()) if db_client is not None else False
    llm_configured = settings.any_llm_configured
    live_capable = db_connected and llm_configured
    return {
        "status": "ok",
        "service": "ai-city-worker",
        "version": __version__,
        "phase": "Phase 1 v1.1 + Phase 2 integration + Stage 3 local features",
        "dry_run_only": not live_capable,
        "db_connected": db_connected,
        "db_ping_checked": db_client is not None,
        "llm_connected": llm_configured,
        "stage3": {
            "embedding_enabled": settings.embedding_enabled,
            "embedding_model": settings.embedding_model,
            "embedding_configured": settings.embedding_configured,
            "missing_for_embedding": settings.missing_for_embedding(),
            "artifact_upload_enabled": settings.artifact_upload_enabled,
            "artifact_signed_url_ttl_sec": settings.artifact_signed_url_ttl_sec,
        },
        "supabase_configured": settings.supabase_configured,
        "supabase_public_configured": settings.supabase_public_configured,
        "auth_configured": settings.auth_configured,
        "require_aal2": settings.require_aal2,
        "missing_for_db": settings.missing_for_db(),
        "missing_for_db_client": settings.missing_for_db_client(),
        "llm_keys_configured": settings.llm_keys_configured,
        "llm_provider": settings.llm_provider,
        "budget_defaults": {
            "daily_budget_usd": float(settings.daily_budget_usd),
            "monthly_budget_usd": float(settings.monthly_budget_usd),
            "plan_usd_per_mission": float(PLAN_USD_PER_MISSION),
        },
        "guard_defaults": {
            "max_mission_turns": settings.max_mission_turns,
            "max_tokens_per_call": settings.max_tokens_per_call,
            "call_timeout_sec": settings.call_timeout_sec,
            "resident_cooldown_min": settings.resident_cooldown_min,
            "max_consecutive_errors": settings.max_consecutive_errors,
        },
        "residents_defined": len(RESIDENTS),
        "note": (
            "db_connected 는 system_policies(id=1) 읽기 확인 결과입니다. 자격증명이 없으면 "
            "dry-run 경로만 동작하며 실호출 엔드포인트는 503 을 돌려줍니다."
        ),
    }


@app.get("/healthz")
def healthz(settings: Settings = Depends(get_settings)) -> dict:
    """문서(01-architecture §7.2)의 경로 별칭 — /health 와 같은 응답."""
    return health(settings)


@app.get("/residents")
def list_residents(settings: Settings = Depends(get_settings)) -> dict:
    problems = validate_roster()
    if problems:
        raise HTTPException(status_code=500, detail={"message": "resident roster invalid", "problems": problems})
    return {
        "source": "seed_definition_not_connected",
        "llm_provider": settings.llm_provider,
        "count": len(RESIDENTS),
        "residents": [resident_public_dict(r, provider=settings.llm_provider) for r in RESIDENTS],
        # 고정 5인 밖 주민 (2026-12-29 — 6호 진우 조건부 입주 · 7호 한결 · 8호 서윤 · 9호 다인 · 10호 이안 입주, 고정 5인·TURN_ROSTER 와 분리). 문제가 있으면 빈 목록 + problems 로 알린다.
        "conditional_residents": (
            [conditional_resident_public_dict(r, provider=settings.llm_provider) for r in CONDITIONAL_RESIDENTS]
            if not validate_conditional_resident() else []
        ),
        "conditional_resident_problems": validate_conditional_resident(),
    }


@app.get("/policies")
def get_policies(
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """DB 가 연결돼 있으면 system_policies(id=1) 실제 값, 아니면 env 기본값."""
    if db is not None:
        try:
            row = db.get_policy_row()
            policy = policy_from_row(row)
            return {
                "source": "db:system_policies(id=1)",
                "db_connected": True,
                "policy": policy.to_dict(),
                "policy_version": row.get("version"),
                "policy_updated_at": row.get("updated_at"),
                "capacity_estimate": {
                    "plan_usd_per_mission": float(PLAN_USD_PER_MISSION),
                    "daily_missions_est": round(float(policy.daily_budget_usd / PLAN_USD_PER_MISSION), 1),
                    "monthly_missions_est": round(float(policy.monthly_budget_usd / PLAN_USD_PER_MISSION), 1),
                },
            }
        except DBError as e:
            raise HTTPException(status_code=503, detail={"code": e.code, "message": str(e)}) from e
    policy = Policy.from_settings(settings)
    return {
        "source": "env_defaults (DB 미연결 — system_policies 테이블 값이 아님)",
        "db_connected": False,
        "policy": policy.to_dict(),
        "capacity_estimate": {
            "plan_usd_per_mission": float(PLAN_USD_PER_MISSION),
            "daily_missions_est": round(float(settings.daily_budget_usd / PLAN_USD_PER_MISSION), 1),
            "monthly_missions_est": round(float(settings.monthly_budget_usd / PLAN_USD_PER_MISSION), 1),
        },
        "note": "Supabase 연결 후에는 system_policies(id=1) 행을 그대로 읽어 표시해야 합니다.",
    }


@app.post("/pilot/dry-run")
def pilot_dry_run(request: DryRunRequest | None = None) -> dict:
    settings = get_settings()
    req = request or DryRunRequest()
    try:
        options = DryRunOptions(
            today_spent_usd=Decimal(str(req.today_spent_usd)),
            month_spent_usd=Decimal(str(req.month_spent_usd)),
            kill_switch_active=req.kill_switch_active,
            already_completed_turns=req.already_completed_turns,
        )
        report = run_pilot_dry_run(settings, options)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    report["summary_line"] = summarize_for_log(report)
    return report


# ── 2단계 엔드포인트 ────────────────────────────────────────────────────────

@app.get("/budget/status")
def budget_status(
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """예산 현황 — DB 연결 시 v_budget_status(id=1), 미연결 시 env 기본값 + 사용액 null(0 으로 표시하지 않는다)."""
    if db is not None:
        try:
            row = db.get_budget_status()
            policy_row = db.get_policy_row()
            policy = policy_from_row(policy_row)
        except DBError as e:
            raise HTTPException(status_code=503, detail={"code": e.code, "message": str(e)}) from e
        return {
            "source": "db:v_budget_status(id=1)",
            "db_connected": True,
            "budget": row,
            "policy": policy.to_dict(),
            "kst_boundary": "Asia/Seoul",
            "note": "queued/running 은 예약액(reserved_cost_usd)으로 합산됩니다.",
        }
    policy = Policy.from_settings(settings)
    return {
        "source": "env_defaults_not_connected",
        "db_connected": False,
        "budget": {
            "daily_budget_usd": float(policy.daily_budget_usd),
            "monthly_budget_usd": float(policy.monthly_budget_usd),
            "today_spend_usd": None,
            "month_spend_usd": None,
            "daily_remaining_usd": None,
            "monthly_remaining_usd": None,
            "today_run_count": None,
            "kill_switch_active": None,
            "autonomy_paused": None,
            "budget_pacing_enabled": policy.budget_pacing_enabled,
        },
        "policy": policy.to_dict(),
        "kst_boundary": "Asia/Seoul",
        "missing_for_db_client": settings.missing_for_db_client(),
        "note": "DB 미연결 — 사용액·잔액은 null 입니다(0 이 아님). .env 를 채우면 v_budget_status 실제 값이 표시됩니다.",
    }


@app.post("/missions/run")
def missions_run(
    request: MissionRunRequest | None = None,
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
    backend: LiteLLMBackend = Depends(get_llm_backend),
) -> dict:
    """1호 파일럿 6턴 미션 — 대통령 JWT 필수.

    · 기본(dry_run): 프롬프트 조립·가드 판정·비용 추정 미리보기 (LLM 0회 · DB 쓰기 0회)
    · live=true (+ dry_run=false): T1~T6 실제 실행 → proposals(submitted) + approvals(pending)
    """
    req = request or MissionRunRequest()
    if req.dry_run is True and req.live:
        raise HTTPException(status_code=422, detail={"code": "conflicting_flags",
                                                     "message": "dry_run=true 와 live=true 는 함께 쓸 수 없습니다."})
    try:
        profile = normalize_profile(req.profile)
    except ValueError as e:
        raise HTTPException(status_code=422, detail={"code": "unknown_profile", "message": str(e)}) from e
    if not req.live:
        try:
            report = plan_mission_dry_run(
                settings, instruction=req.instruction, title=req.title, profile=profile,
            )
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        report["requested_by"] = president.to_dict()
        report["summary_line"] = summarize_for_log(report)
        return report

    # ── live ──
    if db is None:
        raise HTTPException(status_code=503, detail={
            "code": "db_not_configured",
            "message": "Supabase DB 자격증명이 없습니다 — .env 에 SUPABASE_URL·SUPABASE_SERVICE_ROLE_KEY 를 채우세요.",
            "missing": settings.missing_for_db_client(),
        })
    missing_keys: list[str] = []
    for alias in ("agent-light", "agent-reasoning"):
        for name in settings.missing_llm_keys(alias):
            if name not in missing_keys:
                missing_keys.append(name)
    if missing_keys:
        raise HTTPException(status_code=503, detail={
            "code": "llm_keys_not_configured",
            "message": (
                "6턴 미션에는 GEMINI_API_KEY 가 필요합니다 (LLM_PROVIDER=gemini — 모든 별칭이 Gemini 무료 모델)."
                if settings.gemini_only else
                "6턴 미션에는 agent-light(Gemini) 와 agent-reasoning(Anthropic) 키가 필요합니다."
            ),
            "missing": missing_keys,
        })
    audit = AuditLogger(db)
    try:
        result = run_mission_live(
            settings=settings, db=db, backend=backend, president=president,
            instruction=req.instruction, title=req.title, profile=profile, max_usd=req.max_usd, audit=audit,
        )
    except NotConfiguredError as e:
        raise HTTPException(status_code=503, detail=e.to_dict()) from e
    except MissionError as e:
        raise HTTPException(status_code=e.status_code, detail=e.to_dict()) from e
    except DBError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)}) from e
    result["requested_by"] = president.to_dict()
    return result


@app.post("/approvals/{approval_id}/decision")
def approval_decision(
    approval_id: str,
    request: ApprovalDecisionRequest,
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """대통령 승인/반려 게이트 — 결정된 승인은 되돌릴 수 없다(DBConflictError → 409)."""
    decision = str(request.decision or "").strip().lower()
    if decision not in DECISION_ALIASES:
        raise HTTPException(status_code=422, detail={"code": "invalid_decision",
                                                     "message": "decision 은 approved 또는 rejected 여야 합니다."})
    if db is None:
        raise HTTPException(status_code=503, detail={
            "code": "db_not_configured",
            "message": "Supabase DB 자격증명이 없습니다 — .env 에 SUPABASE_URL·SUPABASE_SERVICE_ROLE_KEY 를 채우세요.",
            "missing": settings.missing_for_db_client(),
        })
    try:
        result = decide_approval(db, approval_id, decision=decision, president=president, reason=request.reason,
                                 settings=settings)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail={"code": e.code, "message": str(e)}) from e
    except DBConflictError as e:
        raise HTTPException(status_code=409, detail={"code": e.code, "message": str(e)}) from e
    except ValueError as e:
        raise HTTPException(status_code=422, detail={"code": "invalid_decision", "message": str(e)}) from e
    except DBError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)}) from e
    result["decided_by"] = president.to_dict()
    return result


# ── 3단계 엔드포인트: 수동 매출·지출(actuals) · 제안서 목록 ───────────────────

def _require_db(db: SupabaseDB | None, settings: Settings) -> SupabaseDB:
    if db is None:
        raise HTTPException(status_code=503, detail={
            "code": "db_not_configured",
            "message": "Supabase DB 자격증명이 없습니다 — .env 에 SUPABASE_URL·SUPABASE_SERVICE_ROLE_KEY 를 채우세요.",
            "missing": settings.missing_for_db_client(),
        })
    return db


@app.post("/proposals/{proposal_id}/actuals")
def record_proposal_actuals(
    proposal_id: str,
    request: ActualsRequest,
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """수동 매출·지출 기록 — 대통령 JWT 필수.

    proposals.financial_model.actual_entries 원장에 append + proposals.actual_revenue_krw · actual_cost_krw 누적
    + 연결된 approvals.actual_* 동기화 + audit_logs `actuals.recorded`.
    """
    db = _require_db(db, settings)
    try:
        result = record_actuals(db, proposal_id, payload=request.model_dump(), president=president)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail={"code": e.code, "message": str(e)}) from e
    except ActualsValidationError as e:
        raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": str(e)}) from e
    except DBError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)}) from e
    except Exception as e:  # PostgREST 오류 등
        raise HTTPException(status_code=502, detail={"code": "db_error", "message": str(e)[:500]}) from e
    return result


@app.get("/proposals/{proposal_id}/actuals")
def proposal_actuals(
    proposal_id: str,
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """누적 합계·ROI 요약 — 대통령 JWT 필수. (분모가 0 이면 비율은 null)"""
    db = _require_db(db, settings)
    try:
        result = get_proposal_actuals(db, proposal_id)
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail={"code": e.code, "message": str(e)}) from e
    except DBError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)}) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail={"code": "db_error", "message": str(e)[:500]}) from e
    return result


@app.get("/proposals")
def proposals_list(
    status: str | None = Query(default=None, description="draft | submitted | approved | rejected | withdrawn"),
    limit: int = Query(default=20, ge=1, le=100, description="최대 개수 (1~100)"),
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """제안서 목록 및 승인·매출 상태 (관제실 연동용) — 대통령 JWT 필수."""
    db = _require_db(db, settings)
    try:
        result = list_proposals(db, status=status, limit=limit)
    except ActualsValidationError as e:
        raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": str(e)}) from e
    except DBError as e:
        raise HTTPException(status_code=502, detail={"code": e.code, "message": str(e)}) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail={"code": "db_error", "message": str(e)[:500]}) from e
    return result


# ── Phase 2: 외부 AI 입주 게이트웨이 라우터 (기존 엔드포인트·동작 불변) ──────
from .external_agents import router as external_agents_router  # noqa: E402
from .a2a_jsonrpc import router as a2a_router  # noqa: E402

app.include_router(external_agents_router)
app.include_router(a2a_router)


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
