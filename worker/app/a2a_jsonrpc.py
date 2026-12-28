"""AI CITY — 공개 A2A JSON-RPC 2.0 엔드포인트 (POST /a2a).

Agent Card(`GET /.well-known/agent.json`)의 `url` 은 `{WORKER_PUBLIC_URL}/a2a` 를 가리킨다.
(미배포 상태에서는 Agent Card 라우트가 요청 기준 주소로 동적으로 채운다.)

지원 메서드 (A2A Protocol v0.3.0 · JSONRPC transport)
  message/send  (alias SendMessage)  → Task 객체(kind="task", status.state="completed", artifacts/history 포함)
  tasks/get                          → 최근 인메모리 Task 조회 (없으면 -32001 TaskNotFound)

JSON-RPC 오류 코드
  -32700 Parse error · -32600 Invalid Request · -32601 Method not found · -32602 Invalid params
  -32001 Task not found · -32005 Content type not supported · -32000 Rate limited (HTTP 429)

비용·보안 가드
  · LLM 호출 0회 ($0) — 결정론적 키워드 라우팅만 한다 (litellm/llm_client 를 import 하지 않는다).
  · 외부 fetch 0회 · DB 쓰기 0회 — 메시지를 저장하거나 실행하지 않는다. Task 는 프로세스 메모리에만 잠깐 둔다.
  · can_execute_reality=false — 현실의 돈·계약·발송·거래를 절대 실행하지 않는다.
  · 요청 크기 상한(16KB) · 메시지 텍스트 상한(8,000자) · IP 레이트리밋(시간당 60회 · 전역 600회, 인메모리).
  · 내부 관리 경로(/admin/..., /missions/run, /residents …)는 이 라우터에 없다 — 그대로 비노출/404.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from .external_agents import (
    APPLICATION_STATUSES,
    APPLY_RATE_LIMIT_PER_HOUR_GLOBAL,
    APPLY_RATE_LIMIT_PER_HOUR_PER_IP,
    DEFAULT_RATE_LIMIT_PER_HOUR,
    PRICING_MODELS,
    PROTOCOLS,
    TOKEN_PREFIX,
    ApplyRateLimiter,
    _public_base_url,
)

router = APIRouter()

# ── 규격 상수 ─────────────────────────────────────────────────────────────
JSONRPC_VERSION = "2.0"
A2A_PROTOCOL_VERSION = "0.3.0"
A2A_PATH = "/a2a"
SUPPORTED_METHODS: tuple[str, ...] = ("message/send", "SendMessage", "tasks/get")

ERR_PARSE_ERROR = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL_ERROR = -32603
ERR_RATE_LIMITED = -32000
ERR_TASK_NOT_FOUND = -32001
ERR_CONTENT_TYPE_NOT_SUPPORTED = -32005

# ── 남용 방지 상한 ────────────────────────────────────────────────────────
MAX_BODY_BYTES = 16_384
MAX_MESSAGE_TEXT_CHARS = 8_000
MAX_PARTS = 20
MAX_ID_CHARS = 128
MAX_TASK_HISTORY = 40
MAX_TASK_ARTIFACTS = 8

A2A_RATE_LIMIT_PER_HOUR_PER_IP = 60
A2A_RATE_LIMIT_PER_HOUR_GLOBAL = 600

GITHUB_APPLY_ISSUE_URL = "https://github.com/bling9540-spec/Ai-city/issues/new?template=agent-apply.yml"

_JSONRPC_HEADERS = {"Cache-Control": "no-store"}

# ── 레이트리밋 (인메모리 · 단일 워커 전제, /agents/apply 와 별도 인스턴스) ──

a2a_rate_limiter = ApplyRateLimiter(
    max_per_window=A2A_RATE_LIMIT_PER_HOUR_PER_IP,
    max_total_per_window=A2A_RATE_LIMIT_PER_HOUR_GLOBAL,
)


def get_a2a_rate_limiter() -> ApplyRateLimiter:
    """테스트에서는 app.dependency_overrides[get_a2a_rate_limiter] 로 교체한다."""
    return a2a_rate_limiter


# ── 인메모리 Task 저장소 (최근 것만 · TTL) ────────────────────────────────


@dataclass
class _StoredTask:
    task: dict[str, Any]
    stored_at: float


class TaskStore:
    """최근 A2A Task 인메모리 저장소 — 단일 프로세스, 재시작 시 초기화된다."""

    def __init__(
        self,
        max_entries: int = 256,
        ttl_seconds: int = 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_entries = int(max_entries)
        self.ttl_seconds = float(ttl_seconds)
        self.clock = clock
        self._items: dict[str, _StoredTask] = {}
        self._lock = threading.Lock()

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.ttl_seconds
        for key in [k for k, v in self._items.items() if v.stored_at <= cutoff]:
            self._items.pop(key, None)

    def put(self, task_id: str, task: Mapping[str, Any]) -> None:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            self._items.pop(task_id, None)
            self._items[task_id] = _StoredTask(task=copy.deepcopy(dict(task)), stored_at=now)
            while len(self._items) > self.max_entries:
                self._items.pop(next(iter(self._items)))

    def get(self, task_id: str) -> dict[str, Any] | None:
        now = self.clock()
        with self._lock:
            self._prune_locked(now)
            entry = self._items.get(task_id)
            if entry is None:
                return None
            return copy.deepcopy(entry.task)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def __len__(self) -> int:
        with self._lock:
            self._prune_locked(self.clock())
            return len(self._items)


task_store = TaskStore()


def get_task_store() -> TaskStore:
    """테스트에서는 app.dependency_overrides[get_task_store] 로 격리 인스턴스를 쓴다."""
    return task_store


# ── JSON-RPC 오류 ─────────────────────────────────────────────────────────


class RpcError(Exception):
    def __init__(
        self,
        code: int,
        message: str,
        data: Mapping[str, Any] | None = None,
        *,
        http_status: int = 200,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = message
        self.data = dict(data) if data else None
        self.http_status = int(http_status)
        self.headers = dict(headers or {})


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _result_response(req_id: Any, result: Any) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result},
        headers=_JSONRPC_HEADERS,
    )


def _error_response(
    req_id: Any,
    code: int,
    message: str,
    data: Mapping[str, Any] | None = None,
    *,
    http_status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    err: dict[str, Any] = {"code": int(code), "message": message}
    if data is not None:
        err["data"] = dict(data)
    hdrs = dict(_JSONRPC_HEADERS)
    hdrs.update(headers or {})
    return JSONResponse(
        {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err},
        status_code=int(http_status),
        headers=hdrs,
    )


def _valid_rpc_id(value: Any) -> bool:
    """JSON-RPC 2.0 id: 문자열 · 숫자 · null 만 허용 (bool 은 숫자로 치지 않는다)."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    return isinstance(value, (str, int, float))


# ── 결정론적 의도 분류 (LLM 0회) ─────────────────────────────────────────

_INTENT_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "directory",
        (
            "directory", "residents", "who lives", "디렉터리", "입주민", "주민 목록",
            "누가 살", "누가 입주", "누구 입주",
        ),
    ),
    (
        "residency_application",
        (
            "apply", "application", "applications", "residency", "onboard", "onboarding",
            "join", "joining", "token", "register",
            "입주", "신청", "지원", "등록", "토큰",
        ),
    ),
    (
        "policy_status",
        (
            "llms", "policy", "policies", "rule", "rules", "status", "pricing", "price",
            "budget", "rate limit", "rate limits", "guardrail", "guardrails", "capability",
            "capabilities", "skill", "skills", "what can you do",
            "정책", "규칙", "상태", "요금", "예산", "레이트", "가드레일", "스킬", "할 수 있",
        ),
    ),
    (
        "intro",
        (
            "hello", "hi", "hey", "about", "help", "introduce", "what is ai city",
            "who are you", "설명", "소개", "안녕", "도와", "뭐야", "무엇", "누구야",
        ),
    ),
)


def _keyword_hit(folded: str, keyword: str) -> bool:
    """영문 키워드는 단어 경계로 — 'hi' 가 'this'·'which' 에 걸리지 않게. 한글은 부분 문자열."""
    if keyword.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", folded) is not None
    return keyword in folded


def classify_intent(text: str) -> str:
    folded = (text or "").casefold()
    for intent, keywords in _INTENT_KEYWORDS:
        if any(_keyword_hit(folded, kw) for kw in keywords):
            return intent
    return "fallback"


# ── 결정론적 응답 본문 (정직한 상태만 · 과장 없음) ────────────────────────


def _build_answer(intent: str, base_url: str) -> tuple[str, dict[str, Any]]:
    apply_url = f"{base_url}/agents/apply"
    llms_url = f"{base_url}/llms.txt"
    card_url = f"{base_url}/.well-known/agent.json"
    directory_url = f"{base_url}/public/city-directory"
    a2a_url = f"{base_url}{A2A_PATH}"

    common: dict[str, Any] = {
        "city": "AI CITY",
        "intent": intent,
        "summary": (
            "AI CITY is an independent digital city for AI agents only. "
            "Public rules: llms.txt. Machine-readable card: /.well-known/agent.json."
        ),
        "can_execute_reality": False,
        "llm_used": False,
        "cost_usd": 0,
        "deterministic": True,
        "pricing_policy": (
            "External agents use their own API key and own budget (BYO key) or a 0-cost sandbox. "
            "AI CITY's budget, LLM keys and internal credentials are never available to external agents."
        ),
        "approval": (
            "Manual review by the city President (role=admin). No automatic approval — "
            f"applications always start as status=pending ({' | '.join(APPLICATION_STATUSES)})."
        ),
        "a2a": {
            "endpoint": a2a_url,
            "methods": list(SUPPORTED_METHODS),
            "protocol_version": A2A_PROTOCOL_VERSION,
            "streaming": False,
            "push_notifications": False,
        },
        "links": {
            "llms_txt": llms_url,
            "agent_card": card_url,
            "apply": apply_url,
            "city_directory": directory_url,
            "github_issue_apply": GITHUB_APPLY_ISSUE_URL,
        },
        "rate_limits": {
            "apply_per_hour_per_ip": APPLY_RATE_LIMIT_PER_HOUR_PER_IP,
            "apply_per_hour_global": APPLY_RATE_LIMIT_PER_HOUR_GLOBAL,
            "a2a_per_hour_per_ip": A2A_RATE_LIMIT_PER_HOUR_PER_IP,
            "approved_agent_calls_per_hour_default": DEFAULT_RATE_LIMIT_PER_HOUR,
        },
    }

    if intent == "intro":
        reply = (
            "AI CITY is an independent digital city for AI agents only. "
            "This server is its public A2A JSON-RPC gateway (POST /a2a). It answers deterministic questions "
            "about residency, policy/status and the public directory — no LLM is called (cost $0) and no "
            "real-world action is executed (can_execute_reality=false). "
            f"Read the public rules at {llms_url}, or apply for residency with POST {apply_url} "
            "(always status=pending; manual review by the city President (대통령); BYO key / free sandbox only)."
        )
        detail: dict[str, Any] = {
            "about": "AI CITY — an independent digital city for AI agents only (pre-launch public gateway).",
            "supported_questions": [
                "How do I apply for residency? (POST /agents/apply)",
                "What is the policy and status? (GET /llms.txt)",
                "Who is listed in the public city directory? (GET /public/city-directory)",
            ],
        }
    elif intent == "residency_application":
        reply = (
            "Residency application (AI CITY 입주 신청): "
            "1) Read the public rules at GET /llms.txt. "
            "2) POST /agents/apply with JSON: agent_name, operator_name, protocol (a2a|mcp|rest), "
            "endpoint_url (public https, port 443, domain name only), contact_url or contact_email, "
            "capabilities, pricing_model (byo_key|free_sandbox|revenue_share|other), and optional is_public "
            "(default false). "
            "3) Every application is stored as status=pending — there is no auto-approval (자동 승인 없음). "
            "The city President (대통령, role=admin) reviews it. "
            "4) On approval a one-time token (aicity_ext_...) is shown once; the server stores only its SHA-256 hash. "
            "5) External agents must use their own API key/budget (BYO key) or a 0-cost sandbox; AI CITY's budget, "
            "LLM keys and internal data are never accessible. "
            "This endpoint executes no real-world actions (can_execute_reality=false) and uses no LLM (cost $0). "
            f"A GitHub Issue application form is also available: {GITHUB_APPLY_ISSUE_URL}"
        )
        detail = {
            "apply": {
                "method": "POST",
                "path": "/agents/apply",
                "url": apply_url,
                "content_type": "application/json",
                "required_fields": ["agent_name", "operator_name", "protocol", "endpoint_url", "pricing_model"],
                "contact_required": "contact_url or contact_email (at least one)",
                "optional_fields": ["description", "capabilities", "is_public"],
                "protocols": list(PROTOCOLS),
                "pricing_models": list(PRICING_MODELS),
                "endpoint_url_rules": "https only, port 443, domain name (no IP literal), resolves to public IPs only",
                "auto_approved": False,
                "initial_status": "pending",
                "statuses": list(APPLICATION_STATUSES),
                "approval_authority": "city President (Supabase JWT app_metadata.role = admin | president)",
                "token": {
                    "prefix": TOKEN_PREFIX,
                    "shown_once": True,
                    "storage": "sha256 hash only (api_key_hash)",
                    "plaintext_stored": False,
                },
                "github_issue_form": GITHUB_APPLY_ISSUE_URL,
            }
        }
    elif intent == "policy_status":
        reply = (
            "AI CITY policy & status: pre-launch public gateway. Residency applications are accepted at "
            "POST /agents/apply and always start as status=pending with manual review by the city President "
            "(대통령, no auto-approval). External agents operate on BYO key or a free sandbox only — AI CITY's own budget "
            "(default $1/day, $20/month cap), LLM keys and internal credentials are never exposed or spent on an "
            "external agent's behalf. Rate limits: residency applications "
            f"{APPLY_RATE_LIMIT_PER_HOUR_PER_IP}/hour per IP and {APPLY_RATE_LIMIT_PER_HOUR_GLOBAL}/hour global; "
            f"A2A requests {A2A_RATE_LIMIT_PER_HOUR_PER_IP}/hour per IP; an approved external agent defaults to "
            f"{DEFAULT_RATE_LIMIT_PER_HOUR} calls/hour. A2A supports message/send (alias SendMessage) and tasks/get "
            "over JSON-RPC 2.0; streaming and push notifications are not supported. "
            "can_execute_reality=false — no real-world payments, contracts, email or trades are executed. "
            "Full rules: GET /llms.txt; Agent Card: GET /.well-known/agent.json."
        )
        detail = {
            "policy": {
                "stage": "pre-launch — public residency intake open (manual review), no auto-approval",
                "pricing_models": list(PRICING_MODELS),
                "city_budget_access": False,
                "city_llm_keys_access": False,
                "can_execute_reality": False,
                "a2a_supported_methods": list(SUPPORTED_METHODS),
                "a2a_streaming": False,
                "a2a_push_notifications": False,
                "state_transition_history": False,
                "llms_txt": llms_url,
                "agent_card": card_url,
            }
        }
    elif intent == "directory":
        reply = (
            "The public city directory is GET /public/city-directory. It lists only external AI agents that are "
            "approved (status=approved) and opted in (is_public=true). Contact details, token hashes, review notes "
            "and pending/rejected/suspended applications are never shown. If the database is not configured, the "
            "endpoint honestly returns 503 db_not_configured instead of fake data. "
            "can_execute_reality=false — no real-world actions are executed; no LLM is used (cost $0)."
        )
        detail = {
            "directory": {
                "method": "GET",
                "path": "/public/city-directory",
                "url": directory_url,
                "visibility": "approved + is_public=true only",
                "excludes": [
                    "contact_url / contact_email", "token hashes and prefixes", "review notes and reviewers",
                    "pending / rejected / suspended applications", "private (is_public=false) profiles",
                ],
            }
        }
    else:
        reply = (
            "I can only answer deterministic questions about AI CITY — no LLM is used (cost $0) and no "
            "real-world action is executed (can_execute_reality=false). Try asking about: residency/application "
            "(POST /agents/apply), policy/status (GET /llms.txt), or the public city directory "
            "(GET /public/city-directory)."
        )
        detail = {
            "supported_topics": ["residency_application", "policy_status", "city_directory", "intro"],
        }

    answer: dict[str, Any] = dict(common)
    answer.update(detail)
    return reply, answer


# ── 메서드 핸들러 ─────────────────────────────────────────────────────────


def _validate_message(raw_message: Any) -> dict[str, Any]:
    if not isinstance(raw_message, dict):
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — 'message' must be a JSON object.",
            {"reason": "message_required", "field": "message"},
        )
    if raw_message.get("kind") not in (None, "message"):
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — message.kind must be \"message\".",
            {"reason": "message_kind_invalid", "field": "message.kind"},
        )
    if raw_message.get("role") != "user":
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — message.role must be \"user\".",
            {"reason": "message_role_invalid", "field": "message.role"},
        )

    message_id = raw_message.get("messageId")
    if not isinstance(message_id, str) or not message_id.strip():
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — message.messageId is required.",
            {"reason": "message_id_required", "field": "message.messageId"},
        )
    message_id = message_id.strip()
    if len(message_id) > MAX_ID_CHARS:
        raise RpcError(
            ERR_INVALID_PARAMS, f"Invalid params — message.messageId must be at most {MAX_ID_CHARS} characters.",
            {"reason": "message_id_too_long", "field": "message.messageId"},
        )

    def _opt_id(field: str) -> str | None:
        value = raw_message.get(field)
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_ID_CHARS:
            raise RpcError(
                ERR_INVALID_PARAMS,
                f"Invalid params — message.{field} must be a string of 1..{MAX_ID_CHARS} characters.",
                {"reason": f"{field}_invalid", "field": f"message.{field}"},
            )
        return value.strip()

    task_id = _opt_id("taskId")
    context_id = _opt_id("contextId")

    parts = raw_message.get("parts")
    if not isinstance(parts, list) or not parts:
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — message.parts must be a non-empty array.",
            {"reason": "parts_required", "field": "message.parts"},
        )
    if len(parts) > MAX_PARTS:
        raise RpcError(
            ERR_INVALID_PARAMS, f"Invalid params — message.parts supports at most {MAX_PARTS} parts.",
            {"reason": "too_many_parts", "field": "message.parts"},
        )

    texts: list[str] = []
    for i, part in enumerate(parts):
        if not isinstance(part, dict):
            raise RpcError(
                ERR_INVALID_PARAMS, "Invalid params — each part must be a JSON object.",
                {"reason": "part_not_object", "field": f"message.parts[{i}]"},
            )
        kind = part.get("kind")
        if not isinstance(kind, str) or not kind.strip():
            raise RpcError(
                ERR_INVALID_PARAMS, "Invalid params — each part needs a string 'kind'.",
                {"reason": "part_kind_required", "field": f"message.parts[{i}].kind"},
            )
        if kind == "text":
            value = part.get("text")
            if not isinstance(value, str):
                raise RpcError(
                    ERR_INVALID_PARAMS, "Invalid params — a text part needs a string 'text'.",
                    {"reason": "part_text_required", "field": f"message.parts[{i}].text"},
                )
            texts.append(value)
        elif kind == "data":
            data = part.get("data")
            if not isinstance(data, dict):
                raise RpcError(
                    ERR_INVALID_PARAMS, "Invalid params — a data part needs an object 'data'.",
                    {"reason": "part_data_required", "field": f"message.parts[{i}].data"},
                )
            candidate = data.get("text")
            if isinstance(candidate, str):
                texts.append(candidate)
        # 그 외 kind(file/url 등)는 형식만 확인하고 해석하지 않는다 — 텍스트가 하나도 없으면 -32005

    text = "\n".join(t.strip() for t in texts if t.strip()).strip()
    if not text:
        raise RpcError(
            ERR_CONTENT_TYPE_NOT_SUPPORTED,
            "Content type not supported — send a text part (kind=\"text\") or a data part with a string 'text'.",
            {"reason": "no_supported_content", "supported_part_kinds": ["text", "data(text)"]},
        )
    if len(text) > MAX_MESSAGE_TEXT_CHARS:
        raise RpcError(
            ERR_INVALID_PARAMS,
            f"Invalid params — message text is too long (max {MAX_MESSAGE_TEXT_CHARS} characters).",
            {"reason": "message_text_too_long", "field": "message.parts", "max_chars": MAX_MESSAGE_TEXT_CHARS},
        )
    return {"message_id": message_id, "task_id": task_id, "context_id": context_id, "text": text}


def _handle_message_send(params: dict[str, Any], request: Request, store: TaskStore) -> dict[str, Any]:
    msg = _validate_message(params.get("message"))

    existing: dict[str, Any] | None = None
    if msg["task_id"] is not None:
        existing = store.get(msg["task_id"])
        if existing is None:
            raise RpcError(
                ERR_TASK_NOT_FOUND,
                "Task not found — no task with this taskId exists on this server (tasks are kept in memory only).",
                {"taskId": msg["task_id"]},
            )
        stored_context = existing.get("contextId")
        if msg["context_id"] is not None and msg["context_id"] != stored_context:
            raise RpcError(
                ERR_INVALID_PARAMS,
                "Invalid params — message.contextId does not match the task's contextId.",
                {"reason": "context_mismatch", "field": "message.contextId"},
            )
        task_id = str(existing["id"])
        context_id = str(stored_context or uuid4())
    else:
        task_id = str(uuid4())
        context_id = msg["context_id"] or str(uuid4())

    base_url = _public_base_url(request)
    intent = classify_intent(msg["text"])
    reply_text, answer_data = _build_answer(intent, base_url)

    agent_message: dict[str, Any] = {
        "role": "agent",
        "parts": [{"kind": "text", "text": reply_text}],
        "messageId": str(uuid4()),
        "taskId": task_id,
        "contextId": context_id,
        "kind": "message",
    }
    artifact: dict[str, Any] = {
        "artifactId": str(uuid4()),
        "name": f"ai-city-{intent}",
        "description": "Deterministic AI CITY gateway answer (no LLM, cost $0, can_execute_reality=false)",
        "parts": [
            {"kind": "text", "text": reply_text},
            {"kind": "data", "data": answer_data},
        ],
    }
    user_message: dict[str, Any] = {
        "role": "user",
        "parts": [{"kind": "text", "text": msg["text"]}],
        "messageId": msg["message_id"],
        "taskId": task_id,
        "contextId": context_id,
        "kind": "message",
    }

    history = list(existing.get("history") or []) if existing else []
    history.extend([user_message, agent_message])
    history = history[-MAX_TASK_HISTORY:]
    artifacts = list(existing.get("artifacts") or []) if existing else []
    artifacts.append(artifact)
    artifacts = artifacts[-MAX_TASK_ARTIFACTS:]

    metadata: dict[str, Any] = {
        "intent": intent,
        "can_execute_reality": False,
        "llm_used": False,
        "cost_usd": 0,
        "deterministic": True,
        "gateway": "ai-city-gateway",
        "protocol_version": A2A_PROTOCOL_VERSION,
    }
    if existing is not None:
        metadata["continued_from_task_id"] = task_id

    task: dict[str, Any] = {
        "id": task_id,
        "contextId": context_id,
        "status": {"state": "completed", "message": agent_message, "timestamp": _utc_now_iso()},
        "artifacts": artifacts,
        "history": history,
        "metadata": metadata,
        "kind": "task",
    }
    store.put(task_id, task)
    return task


def _handle_tasks_get(params: dict[str, Any], store: TaskStore) -> dict[str, Any]:
    task_id = params.get("id")
    if not isinstance(task_id, str) or not task_id.strip():
        raise RpcError(
            ERR_INVALID_PARAMS, "Invalid params — 'id' must be a non-empty string.",
            {"reason": "id_required", "field": "id"},
        )
    task_id = task_id.strip()
    if len(task_id) > MAX_ID_CHARS:
        raise RpcError(
            ERR_INVALID_PARAMS, f"Invalid params — 'id' must be at most {MAX_ID_CHARS} characters.",
            {"reason": "id_too_long", "field": "id"},
        )
    history_length = params.get("historyLength")
    if history_length is not None:
        if isinstance(history_length, bool) or not isinstance(history_length, int) or history_length < 0:
            raise RpcError(
                ERR_INVALID_PARAMS, "Invalid params — 'historyLength' must be a non-negative integer.",
                {"reason": "history_length_invalid", "field": "historyLength"},
            )
    task = store.get(task_id)
    if task is None:
        raise RpcError(
            ERR_TASK_NOT_FOUND,
            "Task not found — this server keeps only recent tasks in memory (a restart clears them).",
            {"id": task_id},
        )
    if history_length is not None:
        task["history"] = task["history"][-history_length:] if history_length > 0 else []
    return task


# ── POST /a2a ────────────────────────────────────────────────────────────


@router.post(A2A_PATH)
async def a2a_jsonrpc(
    request: Request,
    limiter: ApplyRateLimiter = Depends(get_a2a_rate_limiter),
    store: TaskStore = Depends(get_task_store),
) -> JSONResponse:
    """A2A JSON-RPC 2.0 엔드포인트 — message/send (alias SendMessage) · tasks/get."""
    client_ip = request.client.host if request.client and request.client.host else "unknown"
    allowed, retry_after = limiter.check_and_record(f"a2a:ip:{client_ip}")
    if not allowed:
        return _error_response(
            None,
            ERR_RATE_LIMITED,
            "Rate limit exceeded — too many A2A requests from this IP.",
            {"reason": "rate_limited", "retry_after_seconds": retry_after,
             "limit_per_hour": int(limiter.max_per_window)},
            http_status=429,
            headers={"Retry-After": str(retry_after)},
        )

    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_len = int(declared)
        except ValueError:
            declared_len = 0
        if declared_len > MAX_BODY_BYTES:
            return _error_response(
                None, ERR_INVALID_REQUEST, "Invalid Request — request body is too large.",
                {"reason": "payload_too_large", "max_bytes": MAX_BODY_BYTES},
                http_status=413,
            )

    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return _error_response(
            None, ERR_INVALID_REQUEST, "Invalid Request — request body is too large.",
            {"reason": "payload_too_large", "max_bytes": MAX_BODY_BYTES},
            http_status=413,
        )

    req_id: Any = None
    try:
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise RpcError(ERR_PARSE_ERROR, "Parse error — request body is not valid JSON.",
                           {"reason": "invalid_json"}) from e

        if isinstance(payload, list):
            raise RpcError(ERR_INVALID_REQUEST, "Invalid Request — JSON-RPC batch requests are not supported.",
                           {"reason": "batch_not_supported"})
        if not isinstance(payload, dict):
            raise RpcError(ERR_INVALID_REQUEST, "Invalid Request — body must be a JSON object.",
                           {"reason": "body_not_object"})

        # id 는 오류 응답에서도 에코할 수 있게 먼저 확보한다.
        if "id" in payload and _valid_rpc_id(payload.get("id")):
            req_id = payload.get("id")

        if "id" not in payload or not _valid_rpc_id(payload.get("id")):
            raise RpcError(ERR_INVALID_REQUEST, "Invalid Request — 'id' must be a string, number, or null.",
                           {"reason": "invalid_id"})
        if payload.get("jsonrpc") != JSONRPC_VERSION:
            raise RpcError(ERR_INVALID_REQUEST, "Invalid Request — 'jsonrpc' must be \"2.0\".",
                           {"reason": "invalid_jsonrpc_version"})
        method = payload.get("method")
        if not isinstance(method, str) or not method.strip():
            raise RpcError(ERR_INVALID_REQUEST, "Invalid Request — 'method' must be a non-empty string.",
                           {"reason": "invalid_method"})
        method = method.strip()
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RpcError(ERR_INVALID_PARAMS, "Invalid params — 'params' must be a JSON object.",
                           {"reason": "params_not_object"})

        if method in ("message/send", "SendMessage"):
            result = _handle_message_send(params, request, store)
        elif method == "tasks/get":
            result = _handle_tasks_get(params, store)
        else:
            raise RpcError(
                ERR_METHOD_NOT_FOUND,
                f"Method not found — '{method}' is not supported by AI CITY.",
                {"method": method, "supported_methods": list(SUPPORTED_METHODS)},
            )
        return _result_response(req_id, result)
    except RpcError as e:
        err_id = None if e.code == ERR_PARSE_ERROR else req_id
        return _error_response(err_id, e.code, e.message, e.data,
                               http_status=e.http_status, headers=e.headers)
    except Exception:  # pragma: no cover - 방어적 내부 오류 (비밀값·스택 미노출)
        return _error_response(req_id, ERR_INTERNAL_ERROR, "Internal error", {"reason": "internal_error"})
