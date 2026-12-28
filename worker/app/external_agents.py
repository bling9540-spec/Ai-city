"""AI CITY Phase 2 — 외부 AI 입주 게이트웨이 (정문).

전 세계 외부 AI 에이전트가 스스로 찾아와 입주를 신청하는 공개 정문 라우터.
기존 Phase 1/2/3 경로·동작은 건드리지 않고 `main.py` 에 라우터만 최소 연결한다.

엔드포인트
  GET  /llms.txt                                      공개 안내판 (ai-city/public/llms.txt)
  GET  /.well-known/agent.json                        A2A Agent Card (ai-city/public/.well-known/agent.json · url = {base}/a2a)
  POST /a2a                                           A2A JSON-RPC 2.0 — message/send · SendMessage · tasks/get (app/a2a_jsonrpc.py · LLM 0회 $0)
  POST /agents/apply                                  입주 신청 접수 — 검증·SSRF 방어·레이트리밋·중복 차단 → 항상 pending
  GET  /admin/agents/applications                     대통령 JWT 전용 — 신청 목록(토큰 해시 미노출)
  POST /admin/agents/applications/{app_id}/decide     대통령 JWT 전용 — approve | reject | suspend
                                                      · approve: 1회성 랜덤 토큰 발급 → DB 엔 해시만 저장, 원문은 응답 1회
  GET  /public/city-directory                         승인 + 공개 동의(is_public) 외부 AI 프로필만(연락처·해시 0)

안전 울타리 (설계서: docs/ai-city-phase2/external-agent-gateway-spec.md)
  · 외부 AI 는 BYO key / 0원 샌드박스 — 이 모듈은 도시 LLM 키·예산을 읽거나 LLM 을 호출하지 않는다($0).
  · 자동 승인 없음: 신청 insert 는 항상 status=pending 이며 토큰·심사 컬럼은 null. 승인은 대통령 JWT 로만.
  · 신청 URL 은 https·443·userinfo 금지·IP 리터럴 금지·DNS 해석 결과 전부 공인 IP(is_global)일 때만 통과.
    신청 시점에 URL 을 실제로 요청(fetch)하지 않는다(아웃바운드 0 — DNS 조회만).
  · 토큰 원문은 승인 응답 1회에만 — DB·감사 로그·목록·공개 디렉터리 어디에도 남기지 않는다.
  · 레이트리밋은 단일 워커 인메모리 스텁(설계서 §4.4) — 멀티워커 전환 시 Redis/DB 카운터로 교체.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit, urlunsplit
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from .audit import AuditLogger
from .auth import President, SupabaseAuth
from .config import Settings
from .db import DBConflictError, NotFoundError, SupabaseDB, try_create_db

router = APIRouter()

# ── 상수 (0002_external_agents.sql CHECK 값과 동일) ─────────────────────────
PROTOCOLS: tuple[str, ...] = ("a2a", "mcp", "rest")
PRICING_MODELS: tuple[str, ...] = ("byo_key", "free_sandbox", "revenue_share", "other")
APPLICATION_STATUSES: tuple[str, ...] = ("pending", "approved", "rejected", "suspended")
ACTIVE_STATUSES: tuple[str, ...] = ("pending", "approved", "suspended")   # 중복 차단 대상

DECISION_ALIASES: dict[str, str] = {
    "approve": "approved", "approved": "approved",
    "reject": "rejected", "rejected": "rejected",
    "suspend": "suspended", "suspended": "suspended",
}

TOKEN_PREFIX = "aicity_ext_"
TOKEN_BYTES = 32                                   # secrets.token_urlsafe(32) → 256-bit 엔트로피
API_KEY_HASH_PREFIX = "sha256:"
TOKEN_PREFIX_DISPLAY_LEN = len(TOKEN_PREFIX) + 4   # 식별용 prefix (인증에는 쓰지 않음)

DEFAULT_RATE_LIMIT_PER_HOUR = 60
APPLY_RATE_LIMIT_PER_HOUR_PER_IP = 10
APPLY_RATE_LIMIT_PER_HOUR_GLOBAL = 60

MAX_CAPABILITIES = 20
MAX_CAPABILITY_LEN = 64
MAX_DESCRIPTION_LEN = 2000
MAX_REVIEW_NOTE_LEN = 1000
ALLOWED_URL_PORT = 443
MAX_URL_LEN = 500

PUBLIC_DIR = Path(__file__).resolve().parents[2] / "public"
LLMS_TXT_PATH = PUBLIC_DIR / "llms.txt"
AGENT_CARD_PATH = PUBLIC_DIR / ".well-known" / "agent.json"

# ── 정규식 ────────────────────────────────────────────────────────────────
_UNSAFE_URL_CHARS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_NAME_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f<>]")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_WS_RE = re.compile(r"\s+")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+$")

_BLOCKED_EXACT_HOSTS = frozenset({
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata.google.internal", "metadata.goog", "instance-data",
})
_BLOCKED_HOST_SUFFIXES = (
    ".localhost", ".local", ".localdomain", ".internal", ".home.arpa",
    ".lan", ".intranet", ".corp", ".localnet",
)


# ────────────────────────────────────────────────────────────────────────
# 예외
# ────────────────────────────────────────────────────────────────────────

class GatewayValidationError(Exception):
    """입력·정책 검증 오류 — 상태코드와 코드가 붙은 HTTPException 으로 바꿔 응답한다."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        field: str | None = None,
        status_code: int = 422,
        headers: Mapping[str, str] | None = None,
        detail_extra: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field
        self.status_code = int(status_code)
        self.headers = dict(headers or {})
        self.detail_extra = dict(detail_extra or {})

    def to_detail(self) -> dict[str, Any]:
        detail: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.field:
            detail["field"] = self.field
        detail.update(self.detail_extra)
        return detail

    def to_http(self) -> HTTPException:
        return HTTPException(status_code=self.status_code, detail=self.to_detail(), headers=self.headers or None)


# ────────────────────────────────────────────────────────────────────────
# 레이트리밋 스텁 (인메모리 · 단일 워커 전제)
# ────────────────────────────────────────────────────────────────────────

_GLOBAL_LIMIT_KEY = "__global__"


@dataclass
class ApplyRateLimiter:
    """POST /agents/apply 레이트리밋 스텁.

    같은 클라이언트(IP)당 `max_per_window` 건 + 전체 `max_total_per_window` 건 (기본 1시간 창).
    단일 워커 메모리라 재시작하면 초기화된다 — 멀티워커·영속 필요 시 Redis/DB 로 교체(설계서 §4.4).
    """

    max_per_window: int = APPLY_RATE_LIMIT_PER_HOUR_PER_IP
    max_total_per_window: int = APPLY_RATE_LIMIT_PER_HOUR_GLOBAL
    window_seconds: int = 3600
    clock: Callable[[], float] = field(default=time.monotonic)

    def __post_init__(self) -> None:
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - float(self.window_seconds)
        for key in list(self._hits):
            fresh = [t for t in self._hits[key] if t > cutoff]
            if fresh:
                self._hits[key] = fresh
            else:
                self._hits.pop(key, None)

    @staticmethod
    def _retry_after(hits: list[float], now: float, window: float) -> int:
        return max(1, int(hits[0] + window - now) + 1)

    def check_and_record(self, key: str) -> tuple[bool, int]:
        """허용이면 (True, 0) 을 기록하고, 초과면 (False, Retry-After 초) 를 돌려준다."""
        now = self.clock()
        window = float(self.window_seconds)
        with self._lock:
            self._prune_locked(now)
            client_hits = list(self._hits.get(key, []))
            global_hits = list(self._hits.get(_GLOBAL_LIMIT_KEY, []))
            if len(client_hits) >= int(self.max_per_window):
                return False, self._retry_after(client_hits, now, window)
            if len(global_hits) >= int(self.max_total_per_window):
                return False, self._retry_after(global_hits, now, window)
            client_hits.append(now)
            global_hits.append(now)
            self._hits[key] = client_hits
            self._hits[_GLOBAL_LIMIT_KEY] = global_hits
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


apply_rate_limiter = ApplyRateLimiter()


def get_rate_limiter() -> ApplyRateLimiter:
    """테스트에서는 app.dependency_overrides[get_rate_limiter] 로 교체한다."""
    return apply_rate_limiter


# ────────────────────────────────────────────────────────────────────────
# 의존성 (main.py 의 규칙 위임 — 요청 시점 지연 import 로 순환 import 방지)
# ────────────────────────────────────────────────────────────────────────

def get_settings() -> Settings:
    from .main import get_settings as main_get_settings

    return main_get_settings()


def get_db(settings: Settings = Depends(get_settings)) -> SupabaseDB | None:
    db, _ = try_create_db(settings)
    return db


def get_auth(settings: Settings = Depends(get_settings)) -> SupabaseAuth:
    return SupabaseAuth(settings)


def require_president(
    authorization: str | None = Header(default=None, description="Authorization: Bearer <Supabase JWT>"),
    auth: SupabaseAuth = Depends(get_auth),
) -> President:
    """대통령 JWT 인증 — main.require_president 와 같은 규칙(서명·만료·aud·iss·app_metadata.role)."""
    from . import main as main_module

    return main_module.require_president(authorization=authorization, auth=auth)


def _require_db(db: SupabaseDB | None, settings: Settings) -> SupabaseDB:
    if db is None:
        raise HTTPException(status_code=503, detail={
            "code": "db_not_configured",
            "message": "Supabase DB 자격증명이 없습니다 — .env 에 SUPABASE_URL·SUPABASE_SERVICE_ROLE_KEY 를 채우세요.",
            "missing": settings.missing_for_db_client(),
        })
    return db


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _map_db_error(e: Exception) -> HTTPException:
    """DB 오류 → HTTPException. 0002 미적용(테이블 없음)을 명확한 503 으로 알려 준다."""
    msg = str(e)
    low = msg.lower()
    if "external_agent_applications" in low and (
        "does not exist" in low or "pgrst205" in low or "42p01" in low or "relation" in low and "not exist" in low
    ):
        return HTTPException(status_code=503, detail={
            "code": "schema_not_applied",
            "message": (
                "external_agent_applications 테이블이 없습니다 — 대통령 승인 후 "
                "supabase/migrations/0002_external_agents.sql 을 적용하세요."
            ),
        })
    if isinstance(e, NotFoundError):
        return HTTPException(status_code=404, detail={"code": e.code, "message": msg})
    if isinstance(e, DBConflictError):
        return HTTPException(status_code=409, detail={"code": e.code, "message": msg})
    if "duplicate" in low or "unique" in low or "23505" in low:
        return HTTPException(status_code=409, detail={
            "code": "duplicate_application",
            "message": "이미 접수된 활성 신청과 중복됩니다(같은 엔드포인트 또는 같은 이름·운영 주체).",
        })
    if "immutable" in low or "transition_invalid" in low or "check" in low:
        return HTTPException(status_code=409, detail={"code": "db_guard_rejected", "message": msg[:500]})
    code = getattr(e, "code", None)
    return HTTPException(status_code=502, detail={
        "code": code if isinstance(code, str) and code else "db_error",
        "message": msg[:500],
    })


# ────────────────────────────────────────────────────────────────────────
# URL 검증 · SSRF 방어
# ────────────────────────────────────────────────────────────────────────

def resolve_host_ips(host: str) -> list[str]:
    """호스트 이름 → IP 문자열 목록. 테스트에서는 이 함수를 mock.patch 로 교체한다(네트워크 0)."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if sockaddr and str(sockaddr[0]) not in ips:
            ips.append(str(sockaddr[0]))
    return ips


def _is_blocked_ip(ip_text: str) -> bool:
    """사설·루프백·링크로컬·멀티캐스트·예약·미지정·CGNAT 등 공인 인터넷 밖 주소면 True."""
    try:
        ip = ipaddress.ip_address(str(ip_text).split("%", 1)[0])
    except ValueError:
        return True
    candidates = [ip]
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        candidates.append(mapped)
    for cand in candidates:
        if (
            cand.is_private or cand.is_loopback or cand.is_link_local or cand.is_multicast
            or cand.is_reserved or cand.is_unspecified or not cand.is_global
        ):
            return True
    return False


def validate_public_url(value: Any, *, field: str = "url") -> str:
    """외부 제출 URL 검증 + https 정규화.

    통과 조건: https · userinfo 없음 · 포트 443(또는 생략) · IP 리터럴 아님 · 도메인 이름 ·
               로컬/내부 호스트 이름 아님 · DNS 해석 결과 전부 공인 IP(is_global).
    신청 시점에 이 URL 로 요청을 보내지 않는다(DNS 조회만).
    """
    if not isinstance(value, str):
        raise GatewayValidationError("url_invalid_format", "URL 은 문자열이어야 합니다.", field=field)
    raw = value.strip()
    if not raw or len(raw) > MAX_URL_LEN:
        raise GatewayValidationError("url_invalid_format", f"URL 은 1~{MAX_URL_LEN}자여야 합니다.", field=field)
    if _UNSAFE_URL_CHARS_RE.search(raw):
        raise GatewayValidationError("url_invalid_format", "URL 에 공백·제어문자를 넣을 수 없습니다.", field=field)
    try:
        parsed = urlsplit(raw)
    except ValueError as e:
        raise GatewayValidationError("url_invalid_format", "URL 형식이 올바르지 않습니다.", field=field) from e

    if (parsed.scheme or "").lower() != "https":
        raise GatewayValidationError("url_invalid_scheme", "URL 은 https 만 허용합니다.", field=field)
    if parsed.username is not None or parsed.password is not None or "@" in (parsed.netloc or ""):
        raise GatewayValidationError("url_userinfo_blocked", "사용자 정보(user:pass@)가 붙은 URL 은 허용하지 않습니다.", field=field)
    try:
        port = parsed.port
    except ValueError as e:
        raise GatewayValidationError("url_port_blocked", "포트 형식이 올바르지 않습니다.", field=field) from e
    if port not in (None, ALLOWED_URL_PORT):
        raise GatewayValidationError("url_port_blocked", "외부 URL 은 기본 HTTPS 포트(443)만 허용합니다.", field=field)

    host_raw = parsed.hostname
    if not host_raw:
        raise GatewayValidationError("url_invalid_host", "호스트 이름이 없습니다.", field=field)
    host = str(host_raw).rstrip(".").lower()
    if not host or len(host) > 253:
        raise GatewayValidationError("url_invalid_host", "호스트 이름이 올바르지 않습니다.", field=field)

    # IP 리터럴 금지(IPv4 · IPv6 · [::1] 모두 hostname 으로 들어온다)
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
        ip_literal = True
    except ValueError:
        ip_literal = False
    if ip_literal:
        raise GatewayValidationError(
            "ssrf_ip_literal_blocked",
            "IP 주소를 직접 넣은 URL 은 허용하지 않습니다 — 공개 도메인 이름을 사용하세요.",
            field=field,
        )

    # IDN → punycode 정규화 후 라벨 검사
    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as e:
        raise GatewayValidationError("url_invalid_host", "호스트 이름을 변환할 수 없습니다.", field=field) from e
    if not ascii_host or len(ascii_host) > 253:
        raise GatewayValidationError("url_invalid_host", "호스트 이름이 올바르지 않습니다.", field=field)
    labels = ascii_host.split(".")
    if any(not _HOST_LABEL_RE.match(label) for label in labels):
        raise GatewayValidationError("url_invalid_host", "호스트 이름 형식이 올바르지 않습니다.", field=field)

    # 로컬·내부 호스트 이름 차단 (단일 라벨 호스트 포함)
    if (
        "." not in ascii_host
        or ascii_host in _BLOCKED_EXACT_HOSTS
        or ascii_host.endswith(_BLOCKED_HOST_SUFFIXES)
    ):
        raise GatewayValidationError(
            "ssrf_blocked",
            "로컬·내부 호스트 이름(localhost, *.local, *.internal 등)은 등록할 수 없습니다.",
            field=field,
        )

    # DNS 해석 결과가 하나라도 공인 IP 가 아니면 차단 (사설·루프백·링크로컬·메타데이터 IP)
    try:
        resolved = resolve_host_ips(ascii_host)
    except Exception as e:
        raise GatewayValidationError("url_unresolvable", "호스트 이름을 확인할 수 없습니다(DNS 조회 실패).", field=field) from e
    if not resolved:
        raise GatewayValidationError("url_unresolvable", "호스트 이름이 주소로 해석되지 않습니다.", field=field)
    if any(_is_blocked_ip(ip_text) for ip_text in resolved):
        raise GatewayValidationError(
            "ssrf_blocked",
            "내부·사설·루프백·메타데이터 주소로 해석되는 호스트는 등록할 수 없습니다.",
            field=field,
        )

    path = parsed.path or "/"
    return urlunsplit(("https", ascii_host, path, parsed.query, ""))


# ────────────────────────────────────────────────────────────────────────
# 입력 검증 · 정규화
# ────────────────────────────────────────────────────────────────────────

class AgentApplyRequest(BaseModel):
    """외부 AI 입주 신청 본문 (정규화·정책 검증은 normalize_application 이 한다)."""

    agent_name: str = Field(..., max_length=200, description="에이전트 이름 (2~80자)")
    operator_name: str = Field(..., max_length=300, description="운영 주체 (2~120자)")
    description: str = Field("", max_length=4000, description="설명 (2000자 이내)")
    protocol: str = Field(..., max_length=20, description="a2a | mcp | rest")
    endpoint_url: str = Field(..., max_length=1000, description="공개 HTTPS 엔드포인트 (443만, 도메인 이름)")
    contact_url: str | None = Field(None, max_length=1000, description="연락 URL (https) — contact_email 과 최소 1개")
    contact_email: str | None = Field(None, max_length=320, description="연락 이메일 — contact_url 과 최소 1개")
    capabilities: list[str] = Field(default_factory=list, description="능력 문자열 (최대 20개 · 항목당 64자)")
    pricing_model: str = Field(..., max_length=40, description="byo_key | free_sandbox | revenue_share | other")
    is_public: bool = Field(False, description="승인 후 공개 디렉터리 등재 희망(opt-in, 기본 false)")


class AgentDecisionRequest(BaseModel):
    """대통령 심사 결정 본문."""

    decision: str = Field(..., max_length=20, description="approve | reject | suspend (과거형도 허용)")
    review_note: str | None = Field(None, max_length=2000, description="심사 메모 (반려·정지 사유 권장)")
    rate_limit_per_hour: int | None = Field(
        None, ge=1, le=10000, description="승인 시 적용할 시간당 호출 한도 (선택, 기본 60)",
    )


def _clean_name(value: Any, *, field_name: str, min_len: int, max_len: int) -> str:
    if not isinstance(value, str):
        raise GatewayValidationError("invalid_field", f"{field_name} 은 문자열이어야 합니다.", field=field_name)
    text = _WS_RE.sub(" ", value).strip()
    if len(text) < min_len or len(text) > max_len:
        raise GatewayValidationError("invalid_field", f"{field_name} 은 {min_len}~{max_len}자여야 합니다.", field=field_name)
    if _NAME_FORBIDDEN_RE.search(text):
        raise GatewayValidationError("invalid_field", f"{field_name} 에 허용되지 않는 문자가 있습니다.", field=field_name)
    return text


def normalize_application(req: AgentApplyRequest) -> dict[str, Any]:
    """신청 본문 정규화 — 실패 시 GatewayValidationError(422)."""
    agent_name = _clean_name(req.agent_name, field_name="agent_name", min_len=2, max_len=80)
    operator_name = _clean_name(req.operator_name, field_name="operator_name", min_len=2, max_len=120)

    description = (req.description or "").strip()
    if len(description) > MAX_DESCRIPTION_LEN:
        raise GatewayValidationError("invalid_field", f"description 은 {MAX_DESCRIPTION_LEN}자 이내여야 합니다.", field="description")
    if _CONTROL_RE.search(description):
        raise GatewayValidationError("invalid_field", "description 에 제어문자가 있습니다.", field="description")

    protocol = str(req.protocol or "").strip().lower()
    if protocol not in PROTOCOLS:
        raise GatewayValidationError("invalid_protocol", f"protocol 은 {', '.join(PROTOCOLS)} 중 하나여야 합니다.", field="protocol")

    pricing_model = str(req.pricing_model or "").strip().lower()
    if pricing_model not in PRICING_MODELS:
        raise GatewayValidationError(
            "invalid_pricing_model", f"pricing_model 은 {', '.join(PRICING_MODELS)} 중 하나여야 합니다.",
            field="pricing_model",
        )

    endpoint_url = validate_public_url(req.endpoint_url, field="endpoint_url")

    contact_url: str | None = None
    if req.contact_url is not None and str(req.contact_url).strip():
        contact_url = validate_public_url(req.contact_url, field="contact_url")

    contact_email: str | None = None
    if req.contact_email is not None and str(req.contact_email).strip():
        email = str(req.contact_email).strip()
        if len(email) > 254 or not _EMAIL_RE.match(email):
            raise GatewayValidationError("invalid_contact_email", "contact_email 형식이 올바르지 않습니다.", field="contact_email")
        local, _, domain = email.rpartition("@")
        contact_email = f"{local}@{domain.lower()}"

    if contact_url is None and contact_email is None:
        raise GatewayValidationError(
            "contact_required", "contact_url 또는 contact_email 중 최소 1개가 필요합니다.", field="contact_url",
        )

    caps_in = list(req.capabilities or [])
    if len(caps_in) > MAX_CAPABILITIES:
        raise GatewayValidationError(
            "too_many_capabilities", f"capabilities 는 최대 {MAX_CAPABILITIES}개까지 가능합니다.", field="capabilities",
        )
    capabilities: list[str] = []
    seen: set[str] = set()
    for item in caps_in:
        if not isinstance(item, str):
            raise GatewayValidationError("invalid_capability", "capabilities 항목은 문자열이어야 합니다.", field="capabilities")
        cap = _WS_RE.sub(" ", item).strip()
        if not cap:
            raise GatewayValidationError("invalid_capability", "빈 capability 는 넣을 수 없습니다.", field="capabilities")
        if len(cap) > MAX_CAPABILITY_LEN:
            raise GatewayValidationError(
                "invalid_capability", f"capability 항목은 {MAX_CAPABILITY_LEN}자 이내여야 합니다.", field="capabilities",
            )
        if _NAME_FORBIDDEN_RE.search(cap):
            raise GatewayValidationError("invalid_capability", "capability 에 허용되지 않는 문자가 있습니다.", field="capabilities")
        key = cap.casefold()
        if key in seen:
            continue
        seen.add(key)
        capabilities.append(cap)

    return {
        "agent_name": agent_name,
        "operator_name": operator_name,
        "description": description,
        "protocol": protocol,
        "endpoint_url": endpoint_url,
        "contact_url": contact_url,
        "contact_email": contact_email,
        "capabilities": capabilities,
        "pricing_model": pricing_model,
        "is_public": bool(req.is_public),
    }


# ────────────────────────────────────────────────────────────────────────
# 토큰 (원문 1회 · DB 에는 sha256 해시만)
# ────────────────────────────────────────────────────────────────────────

def hash_agent_token(token: str) -> str:
    """토큰 원문 → 저장 형식 해시(`sha256:<64 hex>`). 후속 토큰 인증 미들웨어도 같은 함수를 쓴다."""
    return API_KEY_HASH_PREFIX + hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def generate_agent_token() -> tuple[str, str, str]:
    """1회성 전용 토큰 생성 → (원문 토큰, sha256 해시, 식별 prefix).

    원문 토큰은 승인 응답 1회 반환 외에는 어디에도 저장·기록하지 않는다. DB 에는 해시만 저장한다.
    """
    token = TOKEN_PREFIX + secrets.token_urlsafe(TOKEN_BYTES)
    digest = hash_agent_token(token)
    prefix = token[:TOKEN_PREFIX_DISPLAY_LEN]
    return token, digest, prefix


# ────────────────────────────────────────────────────────────────────────
# 직렬화 (화이트리스트 — 해시·연락처가 새어 나가지 않는다)
# ────────────────────────────────────────────────────────────────────────

def admin_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """대통령 심사 화면용 — 연락처·심사 기록은 포함, 토큰 해시(api_key_hash)는 절대 미포함."""
    return {
        "id": row.get("id"),
        "agent_name": row.get("agent_name"),
        "operator_name": row.get("operator_name"),
        "description": row.get("description") or "",
        "protocol": row.get("protocol"),
        "endpoint_url": row.get("endpoint_url"),
        "contact_url": row.get("contact_url"),
        "contact_email": row.get("contact_email"),
        "capabilities": list(row.get("capabilities") or []),
        "pricing_model": row.get("pricing_model"),
        "is_public": bool(row.get("is_public")),
        "status": row.get("status"),
        "rate_limit_per_hour": row.get("rate_limit_per_hour"),
        "has_api_key": bool(row.get("api_key_hash")),
        "api_key_prefix": row.get("api_key_prefix"),
        "reviewed_at": row.get("reviewed_at"),
        "reviewed_by": row.get("reviewed_by"),
        "review_note": row.get("review_note"),
        "approved_at": row.get("approved_at"),
        "suspended_at": row.get("suspended_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def public_directory_view(row: Mapping[str, Any]) -> dict[str, Any]:
    """공개 디렉터리 항목 — 공개 프로필 화이트리스트만. 연락처·토큰 해시·심사 메모·id 없음."""
    return {
        "agent_name": row.get("agent_name"),
        "operator_name": row.get("operator_name"),
        "description": row.get("description") or "",
        "protocol": row.get("protocol"),
        "capabilities": list(row.get("capabilities") or []),
        "pricing_model": row.get("pricing_model"),
        "endpoint_url": row.get("endpoint_url"),
        "listed_since": row.get("approved_at"),
    }


# ────────────────────────────────────────────────────────────────────────
# 중복 · 감사 헬퍼
# ────────────────────────────────────────────────────────────────────────

def _dup_url_key(url: Any) -> str:
    return str(url or "").strip().rstrip("/").lower()


def _dup_name_key(value: Any) -> str:
    return str(value or "").strip().casefold()


def find_active_duplicate(db: SupabaseDB, normalized: Mapping[str, Any]) -> dict | None:
    """활성(pending|approved|suspended) 신청 중 같은 엔드포인트 또는 같은 (이름, 운영 주체) 를 찾는다."""
    ep_key = _dup_url_key(normalized["endpoint_url"])
    name_key = _dup_name_key(normalized["agent_name"])
    op_key = _dup_name_key(normalized["operator_name"])
    for status in ACTIVE_STATUSES:
        rows = db.select(
            "external_agent_applications",
            columns="id,agent_name,operator_name,endpoint_url,status",
            filters={"status": status},
        )
        for row in rows or []:
            if not isinstance(row, Mapping):
                continue
            if _dup_url_key(row.get("endpoint_url")) == ep_key or (
                _dup_name_key(row.get("agent_name")) == name_key
                and _dup_name_key(row.get("operator_name")) == op_key
            ):
                return dict(row)
    return None


def _audit(
    db: SupabaseDB,
    *,
    action: str,
    summary: str,
    actor_type: str = "worker",
    actor_user_id: str | None = None,
    entity_id: str | None = None,
    severity: str = "info",
    details: Mapping[str, Any] | None = None,
) -> bool:
    """감사 로그 1건(베스트 에포트) — 이미 저장된 상태를 되돌리지 않도록 실패는 False 로만 남긴다."""
    try:
        AuditLogger(db).log(
            action,
            summary=summary,
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            entity_type="external_agent_applications",
            entity_id=entity_id,
            severity=severity,
            details=dict(details or {}),
        )
        return True
    except Exception:
        return False


def _is_uuid(value: Any) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


# ────────────────────────────────────────────────────────────────────────
# 공개 정적/동적 문서
# ────────────────────────────────────────────────────────────────────────

@router.get("/llms.txt")
def get_llms_txt() -> PlainTextResponse:
    """외부 AI 공개 안내판 — ai-city/public/llms.txt 를 그대로 제공한다."""
    if not LLMS_TXT_PATH.is_file():
        raise HTTPException(status_code=503, detail={
            "code": "llms_txt_missing", "message": "llms.txt 가 배포되지 않았습니다.",
        })
    text = LLMS_TXT_PATH.read_text(encoding="utf-8")
    return PlainTextResponse(
        text, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "public, max-age=300"},
    )


def _public_base_url(request: Request) -> str:
    """공개 기준 주소 — WORKER_PUBLIC_URL(공개 도메인 연결 시) 우선, 없으면 요청 기준 주소."""
    env = (os.environ.get("WORKER_PUBLIC_URL") or "").strip().rstrip("/")
    if env and "<" not in env and ">" not in env and env.lower().startswith(("http://", "https://")):
        return env
    return str(request.base_url).rstrip("/")


@router.get("/.well-known/agent.json")
def get_agent_card(request: Request) -> JSONResponse:
    """A2A 스타일 Agent Card — 정적 JSON 에 공개 기준 주소(url · documentationUrl)를 동적으로 채운다."""
    if not AGENT_CARD_PATH.is_file():
        raise HTTPException(status_code=503, detail={
            "code": "agent_card_missing", "message": "agent.json 이 배포되지 않았습니다.",
        })
    try:
        card = json.loads(AGENT_CARD_PATH.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(status_code=503, detail={
            "code": "agent_card_invalid", "message": "agent.json 을 읽을 수 없습니다.",
        }) from e
    if not isinstance(card, dict):
        raise HTTPException(status_code=503, detail={
            "code": "agent_card_invalid", "message": "agent.json 은 JSON 객체여야 합니다.",
        })
    base_url = _public_base_url(request)
    a2a_url = f"{base_url}/a2a"
    card = dict(card)
    # A2A 스펙: Agent Card 의 `url` 은 JSON-RPC 엔드포인트(POST /a2a)를 가리켜야 한다.
    card["url"] = a2a_url
    card["preferredTransport"] = "JSONRPC"
    card["additionalInterfaces"] = [{"url": a2a_url, "transport": "JSONRPC"}]
    provider = dict(card.get("provider") or {})
    provider["url"] = base_url
    card["provider"] = provider
    card["documentationUrl"] = f"{base_url}/llms.txt"
    endpoints = dict(card.get("endpoints") or {})
    endpoints["a2a"] = "/a2a"
    card["endpoints"] = endpoints
    return JSONResponse(card, headers={"Cache-Control": "public, max-age=300"})


# ────────────────────────────────────────────────────────────────────────
# POST /agents/apply — 입주 신청
# ────────────────────────────────────────────────────────────────────────

@router.post("/agents/apply", status_code=201)
def apply_for_residency(
    request: Request,
    payload: AgentApplyRequest,
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
    limiter: ApplyRateLimiter = Depends(get_rate_limiter),
) -> dict:
    """외부 AI 입주 신청 접수 — 항상 pending.

    순서: DB 확인(503) → 레이트리밋(429) → 입력·URL 검증/SSRF 방어(422) → 활성 중복 차단(409)
          → pending insert → 감사 기록. 신청 경로는 LLM·외부 fetch 를 하지 않는다($0).
    """
    db = _require_db(db, settings)

    client_ip = request.client.host if request.client and request.client.host else "unknown"
    allowed, retry_after = limiter.check_and_record(f"ip:{client_ip}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "rate_limited",
                "message": "입주 신청이 너무 많습니다 — 잠시 후 다시 시도하세요.",
                "retry_after_seconds": retry_after,
            },
            headers={"Retry-After": str(retry_after)},
        )

    try:
        normalized = normalize_application(payload)
    except GatewayValidationError as e:
        raise e.to_http() from e

    try:
        duplicate = find_active_duplicate(db, normalized)
    except Exception as e:
        raise _map_db_error(e) from e
    if duplicate is not None:
        err = GatewayValidationError(
            "duplicate_application",
            f"같은 엔드포인트 또는 같은 이름·운영 주체의 활성 신청이 이미 있습니다(상태: {duplicate.get('status')}).",
            status_code=409,
            detail_extra={"existing_status": duplicate.get("status")},
        )
        raise err.to_http()

    now = _now_iso()
    row: dict[str, Any] = {
        "id": str(uuid4()),
        **normalized,
        "status": "pending",
        "api_key_hash": None,
        "api_key_prefix": None,
        "rate_limit_per_hour": DEFAULT_RATE_LIMIT_PER_HOUR,
        "reviewed_at": None,
        "reviewed_by": None,
        "review_note": None,
        "approved_at": None,
        "suspended_at": None,
        "created_at": now,
        "updated_at": now,
    }
    try:
        inserted = db.insert("external_agent_applications", row)
    except Exception as e:
        raise _map_db_error(e) from e

    app_id = str(inserted.get("id") or row["id"])
    audit_logged = _audit(
        db,
        action="external_agent.applied",
        summary=f"외부 AI 입주 신청 접수 — {normalized['agent_name']} ({normalized['protocol']})",
        actor_type="system",
        entity_id=app_id,
        severity="info",
        details={
            "agent_name": normalized["agent_name"],
            "operator_name": normalized["operator_name"],
            "protocol": normalized["protocol"],
            "endpoint_url": normalized["endpoint_url"],
            "pricing_model": normalized["pricing_model"],
            "is_public": normalized["is_public"],
            "has_contact_url": normalized["contact_url"] is not None,
            "has_contact_email": normalized["contact_email"] is not None,
            "request_ip": client_ip,
            "status": "pending",
        },
    )

    return {
        "id": app_id,
        "status": "pending",
        "agent_name": normalized["agent_name"],
        "operator_name": normalized["operator_name"],
        "protocol": normalized["protocol"],
        "endpoint_url": normalized["endpoint_url"],
        "pricing_model": normalized["pricing_model"],
        "is_public": normalized["is_public"],
        "rate_limit_per_hour": DEFAULT_RATE_LIMIT_PER_HOUR,
        "submitted_at": inserted.get("created_at") or now,
        "auto_approved": False,
        "next_step": (
            "대통령(관리자) 심사 대기 — 승인 시 1회성 전용 토큰이 발급됩니다. "
            "승인 전에는 어떤 작업도 실행되지 않습니다."
        ),
        "audit_logged": audit_logged,
    }


# ────────────────────────────────────────────────────────────────────────
# 대통령 전용 — 신청 목록 · 심사 결정
# ────────────────────────────────────────────────────────────────────────

@router.get("/admin/agents/applications")
def list_agent_applications(
    status: str | None = Query(default=None, description="pending | approved | rejected | suspended"),
    limit: int = Query(default=20, ge=1, le=100),
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """외부 AI 입주 신청 목록 — 대통령 JWT 전용. 토큰 해시는 반환하지 않는다(has_api_key 로만 확인)."""
    db = _require_db(db, settings)
    status_filter: str | None = None
    if status is not None and str(status).strip():
        status_filter = str(status).strip().lower()
        if status_filter not in APPLICATION_STATUSES:
            raise HTTPException(status_code=422, detail={
                "code": "invalid_status",
                "message": f"status 는 {', '.join(APPLICATION_STATUSES)} 중 하나여야 합니다.",
            })
    try:
        rows = db.select(
            "external_agent_applications",
            filters={"status": status_filter},
            order_by="created_at",
            desc=True,
            limit=int(limit),
        )
    except Exception as e:
        raise _map_db_error(e) from e

    applications = [admin_view(r) for r in (rows or []) if isinstance(r, Mapping)]
    return {
        "count": len(applications),
        "filter": status_filter,
        "limit": int(limit),
        "applications": applications,
        "viewed_by": president.to_dict(),
        "note": (
            "토큰 해시는 목록에 포함되지 않습니다(has_api_key·api_key_prefix 로만 확인). "
            "원문 토큰은 승인 응답 1회에만 표시됩니다."
        ),
    }


@router.post("/admin/agents/applications/{app_id}/decide")
def decide_agent_application(
    app_id: str,
    request: AgentDecisionRequest,
    president: President = Depends(require_president),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """대통령 심사 결정 — approve | reject | suspend.

    상태기계: pending → approved | rejected,  approved → suspended (그 외 409).
    approve 시 1회성 랜덤 토큰을 만들어 sha256 해시만 저장하고 원문은 이 응답에서 1회만 돌려준다.
    """
    db = _require_db(db, settings)

    decision = DECISION_ALIASES.get(str(request.decision or "").strip().lower())
    if decision is None:
        raise HTTPException(status_code=422, detail={
            "code": "invalid_decision",
            "message": "decision 은 approve / reject / suspend 중 하나여야 합니다.",
        })

    note = (request.review_note or "").strip() or None
    if note is not None and len(note) > MAX_REVIEW_NOTE_LEN:
        raise HTTPException(status_code=422, detail={
            "code": "invalid_field", "message": f"review_note 는 {MAX_REVIEW_NOTE_LEN}자 이내여야 합니다.", "field": "review_note",
        })
    if note is not None and _CONTROL_RE.search(note):
        raise HTTPException(status_code=422, detail={
            "code": "invalid_field", "message": "review_note 에 제어문자가 있습니다.", "field": "review_note",
        })

    user_id = getattr(president, "user_id", None)
    if not user_id:
        raise HTTPException(status_code=401, detail={
            "code": "president_required", "message": "대통령 사용자 id 가 없습니다.",
        })
    if not _is_uuid(app_id):
        raise HTTPException(status_code=404, detail={
            "code": "application_not_found", "message": "입주 신청을 찾지 못했습니다.",
        })

    try:
        current = db.select_one("external_agent_applications", filters={"id": app_id})
    except Exception as e:
        raise _map_db_error(e) from e
    if current is None:
        raise HTTPException(status_code=404, detail={
            "code": "application_not_found", "message": "입주 신청을 찾지 못했습니다.",
        })

    current_status = str(current.get("status") or "")
    if current_status == "pending":
        if decision == "suspended":
            raise HTTPException(status_code=409, detail={
                "code": "invalid_transition", "message": "pending 신청은 먼저 승인해야 정지할 수 있습니다.",
            })
    elif current_status == "approved":
        if decision != "suspended":
            raise HTTPException(status_code=409, detail={
                "code": "application_already_decided", "message": "이미 승인된 신청입니다 — 정지(suspend)만 가능합니다.",
            })
    else:
        raise HTTPException(status_code=409, detail={
            "code": "application_already_decided",
            "message": (
                f"이미 종료된 신청(status={current_status})입니다 — 반려·정지된 신청은 되돌릴 수 없습니다. "
                "새 신청으로 다시 접수하세요."
            ),
        })

    now = _now_iso()
    values: dict[str, Any] = {
        "status": decision,
        "reviewed_at": now,
        "reviewed_by": user_id,
        "review_note": note,
    }
    token: str | None = None
    token_prefix: str | None = None

    if decision == "approved":
        token, token_hash, token_prefix = generate_agent_token()
        values.update({
            "api_key_hash": token_hash,
            "api_key_prefix": token_prefix,
            "approved_at": now,
            "rate_limit_per_hour": (
                int(request.rate_limit_per_hour) if request.rate_limit_per_hour is not None
                else int(current.get("rate_limit_per_hour") or DEFAULT_RATE_LIMIT_PER_HOUR)
            ),
        })
    elif decision == "suspended":
        values["suspended_at"] = now

    try:
        updated_rows = db.update(
            "external_agent_applications", values, filters={"id": app_id, "status": current_status},
        )
    except Exception as e:
        raise _map_db_error(e) from e
    if not updated_rows:
        raise HTTPException(status_code=409, detail={
            "code": "application_state_changed", "message": "신청 상태가 방금 바뀌었습니다 — 다시 조회하세요.",
        })
    updated = updated_rows[0]

    audit_action = {
        "approved": "external_agent.approved",
        "rejected": "external_agent.rejected",
        "suspended": "external_agent.suspended",
    }[decision]
    audit_details: dict[str, Any] = {
        "agent_name": updated.get("agent_name"),
        "protocol": updated.get("protocol"),
        "decision": decision,
        "status": decision,
        "previous_status": current_status,
        "review_note": note,
    }
    if token_prefix:
        audit_details["api_key_prefix"] = token_prefix
    audit_logged = _audit(
        db,
        action=audit_action,
        summary=f"외부 AI 입주 신청 {decision} — {updated.get('agent_name')}",
        actor_type="president",
        actor_user_id=user_id,
        entity_id=app_id,
        severity="warning",
        details=audit_details,
    )

    response: dict[str, Any] = {
        "id": app_id,
        "status": decision,
        "agent_name": updated.get("agent_name"),
        "operator_name": updated.get("operator_name"),
        "protocol": updated.get("protocol"),
        "is_public": bool(updated.get("is_public")),
        "rate_limit_per_hour": updated.get("rate_limit_per_hour"),
        "reviewed_by": user_id,
        "reviewed_at": updated.get("reviewed_at") or now,
        "review_note": updated.get("review_note"),
        "has_api_key": bool(updated.get("api_key_hash")),
        "api_key_prefix": updated.get("api_key_prefix"),
        "audit_logged": audit_logged,
        "decided_by": president.to_dict(),
    }
    if decision == "approved" and token is not None:
        response["api_token"] = token
        response["api_token_notice"] = (
            "이 토큰은 지금 한 번만 표시됩니다. 서버에는 sha256 해시만 저장되며 다시 조회할 수 없습니다. "
            "승인된 운영 주체에게 안전한 채널로 전달하고, 이 응답을 로그에 남기지 마세요."
        )
        response["token_storage"] = "sha256"
    response["note"] = (
        "감사 로그가 기록되었습니다." if audit_logged
        else "상태는 저장되었지만 감사 로그 기록에 실패했습니다 — audit_logs 를 확인하세요."
    )
    return response


# ────────────────────────────────────────────────────────────────────────
# GET /public/city-directory — 공개 디렉터리 (승인 + 공개 동의만)
# ────────────────────────────────────────────────────────────────────────

@router.get("/public/city-directory")
def public_city_directory(
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    settings: Settings = Depends(get_settings),
    db: SupabaseDB | None = Depends(get_db),
) -> dict:
    """승인(approved) + 공개 동의(is_public=true) 외부 AI 프로필만 반환.

    비공개(is_public=false) · 대기 · 반려 · 정지 신청은 제외. 연락처·토큰 해시·심사 메모·id 는 노출하지 않는다.
    """
    db = _require_db(db, settings)
    try:
        rows = db.select(
            "external_agent_applications",
            filters={"status": "approved", "is_public": True},
            order_by="approved_at",
            desc=True,
            limit=200,
        )
    except Exception as e:
        raise _map_db_error(e) from e

    visible = [
        r for r in (rows or [])
        if isinstance(r, Mapping) and r.get("status") == "approved" and r.get("is_public") is True
    ]
    agents = [public_directory_view(r) for r in visible[: int(limit)]]
    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "generated_at": _now_iso(),
        "count": len(agents),
        "visibility": (
            "approved + is_public=true only — 비공개·대기·반려·정지·연락처·토큰 해시·심사 메모 제외"
        ),
        "agents": agents,
    }
