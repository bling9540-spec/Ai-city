"""AI CITY Phase 2 — Supabase DB 래퍼 (PostgREST · supabase-py · 선택적 psycopg 직결).

설계
  · supabase-py(`create_client(url, service_role_key)`)는 **지연 import** 한다. 이 모듈은
    패키지가 없어도 import 되고, 실제로 DB 에 붙을 때만 필요하다.
  · 이 파일의 `SupabaseDB` 는 supabase-py v2 와 같은 최소 표면을 가진 어떤 클라이언트든
    받는다:  client.table(name).select(...).eq(...).order(...).limit(...).execute() → .data
             client.table(name).insert(row).execute() → .data
             client.table(name).update(values).eq(...).execute() → .data
             client.rpc(fn, params).execute() → .data
    그래서 테스트에서는 같은 표면을 흉내 낸 인메모리 모의 클라이언트를 주입한다
    (tests/fakes.py — 실제 Supabase 가 아니다).
  · 환경변수(SUPABASE_URL · SUPABASE_SERVICE_ROLE_KEY)가 없으면 `NotConfiguredError`.
    호출부(main.py / smoke_llm_once.py)는 이 예외를 "미연결" 상태로 바꿔 응답한다.
  · 스키마는 supabase/migrations/0001_phase1_init.sql 과 1:1 로 맞춘다.
    - RPC: fn_check_run_allowed(uuid, text) · fn_match_memories(...) · fn_can_execute_reality(uuid)
    - 원장: agent_runs (queued/running 예약 → succeeded/failed/timeout 정산)
    - 미션 = mission_id 로 묶인 conversations + tasks + messages, 결과는 proposals + approvals
    - 감사: audit_logs (append-only — update/delete 함수 없음)
  · psycopg 직결(SUPABASE_DB_URL)은 **선택**이다 — `DirectPG` 는 핑·advisory lock 용도만 둔다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence
from uuid import uuid4

from .config import Settings

# ── 상수 (0001_phase1_init.sql CHECK 값과 동일) ────────────────────────────
TRIGGER_SOURCES = frozenset({"president_mission", "schedule", "external_issue", "manual"})
RUN_TYPES = frozenset({"mission_turn", "scheduled", "issue", "manual_test"})
RUN_STATUSES = frozenset({
    "queued", "running", "succeeded", "failed", "timeout",
    "blocked_budget", "blocked_policy", "blocked_cooldown", "blocked_loop",
    "cancelled", "killed",
})
MESSAGE_TYPES = frozenset({
    "chat", "task_assignment", "result", "review", "proposal_link", "approval_event", "system_event",
})
TASK_TYPES = frozenset({"mission", "research", "concept", "finance_review", "proposal", "ops", "general"})
TASK_STATUSES = frozenset({
    "queued", "in_progress", "blocked", "review", "awaiting_approval", "done", "failed", "cancelled",
})
APPROVAL_TYPES = frozenset({
    "business_plan", "company_establishment", "reality_execution", "investment", "policy_change",
})
APPROVAL_DECISIONS = {"approve": "approved", "approved": "approved", "reject": "rejected", "rejected": "rejected"}
AUDIT_ACTOR_TYPES = frozenset({"agent", "president", "system", "worker"})
AUDIT_SEVERITIES = frozenset({"info", "warning", "error", "critical"})
PROPOSAL_VERIFICATION_STATUSES = frozenset({"pending", "passed", "flagged", "failed"})

ADVISORY_LOCK_KEY = 42001  # 동시 실행 1개(문서 01-architecture §7.1)


# ────────────────────────────────────────────────────────────────────────
# 예외
# ────────────────────────────────────────────────────────────────────────

class NotConfiguredError(RuntimeError):
    """DB 자격증명(또는 선택 기능의 자격증명)이 없어 연결할 수 없을 때."""

    def __init__(self, message: str, missing: Sequence[str] | None = None) -> None:
        super().__init__(message)
        self.missing = list(missing or [])

    def to_dict(self) -> dict:
        return {"code": "not_configured", "message": str(self), "missing": self.missing}


class DBError(RuntimeError):
    """DB 오류(제약 위반·RPC 오류 등)."""

    def __init__(self, message: str, code: str = "db_error", detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.detail = detail


class DBConflictError(DBError):
    """상태가 이미 바뀐 경우 등(예: 이미 결정된 승인)."""


class NotFoundError(DBError):
    """행을 찾지 못함."""


# ────────────────────────────────────────────────────────────────────────
# 값 정규화
# ────────────────────────────────────────────────────────────────────────

def jsonable(value: Any) -> Any:
    """Decimal / datetime / UUID 등을 JSON·jsonb 저장 가능한 값으로 바꾼다."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, Mapping):
        return {str(k): jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(v) for v in value]
    return str(value)


def _as_decimal(value: Any) -> Decimal:
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _as_dict(data: Any) -> dict:
    """RPC 결과(스칼라 jsonb → dict, 또는 [dict])를 dict 로."""
    if isinstance(data, list):
        if not data:
            return {}
        first = data[0]
        return first if isinstance(first, dict) else {"value": first}
    if isinstance(data, dict):
        return data
    return {"value": data}


def _first_row(data: Any) -> dict | None:
    if isinstance(data, list):
        return data[0] if data and isinstance(data[0], dict) else None
    if isinstance(data, dict):
        return data
    return None


def _obj_to_dict(value: Any) -> dict:
    """storage3 응답(dict 또는 pydantic 모델)을 dict 로 통일한다."""
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    for attr in ("model_dump", "dict"):
        fn = getattr(value, attr, None)
        if callable(fn):
            try:
                out = fn()
                if isinstance(out, Mapping):
                    return dict(out)
            except Exception:
                pass
    return {"value": value}


def _clean_filters(filters: Mapping[str, Any] | None) -> dict:
    return {k: v for k, v in (filters or {}).items() if v is not None}


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


# ────────────────────────────────────────────────────────────────────────
# Supabase(PostgREST) 래퍼
# ────────────────────────────────────────────────────────────────────────

class SupabaseDB:
    """supabase-py v2 클라이언트 표면 위의 얇은 래퍼.

    실제 생성: `SupabaseDB.from_settings(settings)` 또는 `SupabaseDB(create_client(...))`.
    테스트:     `SupabaseDB(FakeSupabaseClient())`.
    """

    def __init__(self, client: Any, *, source: str = "supabase-py(PostgREST · service_role)") -> None:
        self._client = client
        self.source = source
        self.closed = False

    # ── 생성 ──
    @classmethod
    def from_settings(cls, settings: Settings) -> "SupabaseDB":
        missing = settings.missing_for_db_client()
        if missing:
            raise NotConfiguredError(
                "Supabase DB 클라이언트 설정이 없습니다 — .env 에 " + ", ".join(missing) + " 를 채우세요.",
                missing,
            )
        try:
            from supabase import create_client  # 지연 import (미설치 환경에서도 이 모듈은 import 가능)
        except Exception as e:  # pragma: no cover - 이 환경에는 미설치
            raise NotConfiguredError(
                "supabase 패키지가 설치되어 있지 않습니다 — `pip install -r requirements.txt` 를 실행하세요.",
                ["supabase(python package)"],
            ) from e
        client = create_client(settings.supabase_url, settings.supabase_service_role_key)
        return cls(client)

    # ── 저수준 ──
    def _table(self, name: str):
        return self._client.table(name)

    def select(
        self,
        table: str,
        *,
        columns: str = "*",
        filters: Mapping[str, Any] | None = None,
        order_by: str | None = None,
        desc: bool = False,
        limit: int | None = None,
    ) -> list[dict]:
        q = self._table(table).select(columns)
        for key, val in _clean_filters(filters).items():
            q = q.eq(key, val)
        if order_by:
            q = q.order(order_by, desc=desc)
        if limit is not None:
            q = q.limit(limit)
        resp = q.execute()
        data = getattr(resp, "data", None) or []
        return list(data)

    def select_one(self, table: str, *, columns: str = "*", filters: Mapping[str, Any] | None = None) -> dict | None:
        rows = self.select(table, columns=columns, filters=filters, limit=1)
        return rows[0] if rows else None

    def insert(self, table: str, row: Mapping[str, Any]) -> dict:
        resp = self._table(table).insert(jsonable(dict(row))).execute()
        first = _first_row(getattr(resp, "data", None))
        if first is None:
            raise DBError(f"insert({table}) 가 행을 돌려주지 않았습니다", code="insert_no_row")
        return first

    def update(self, table: str, values: Mapping[str, Any], *, filters: Mapping[str, Any]) -> list[dict]:
        q = self._table(table).update(jsonable(dict(values)))
        for key, val in _clean_filters(filters).items():
            q = q.eq(key, val)
        resp = q.execute()
        data = getattr(resp, "data", None) or []
        return list(data)

    def rpc(self, fn: str, params: Mapping[str, Any] | None = None) -> Any:
        resp = self._client.rpc(fn, jsonable(dict(params or {}))).execute()
        return getattr(resp, "data", None)

    def ping(self) -> bool:
        """가벼운 연결 확인 — system_policies(id=1) 한 행 읽기."""
        try:
            row = self.select_one("system_policies", columns="id", filters={"id": 1})
            return row is not None
        except Exception:
            return False

    # ── RPC 래퍼 ──
    def check_run_allowed(self, agent_id: str, trigger_source: str = "president_mission") -> dict:
        """fn_check_run_allowed(p_agent_id, p_trigger_source) → 판정 jsonb."""
        data = self.rpc("fn_check_run_allowed", {"p_agent_id": agent_id, "p_trigger_source": trigger_source})
        gate = _as_dict(data)
        if "allowed" not in gate:
            raise DBError(f"fn_check_run_allowed 응답 형식이 예상과 다릅니다: {gate!r}", code="bad_gate_response")
        return gate

    def match_memories(
        self,
        agent_id: str,
        query_embedding: Sequence[float],
        *,
        match_count: int = 6,
        min_similarity: float = 0.20,
    ) -> list[dict]:
        """fn_match_memories(p_agent_id, p_query_embedding, p_match_count, p_min_similarity)."""
        data = self.rpc("fn_match_memories", {
            "p_agent_id": agent_id,
            "p_query_embedding": list(query_embedding),
            "p_match_count": int(match_count),
            "p_min_similarity": float(min_similarity),
        })
        return list(data or []) if isinstance(data, list) else []

    def can_execute_reality(self, proposal_id: str) -> bool:
        """fn_can_execute_reality(proposal_id) — 승인된 reality_execution 승인이 있어야 True."""
        data = self.rpc("fn_can_execute_reality", {"p_proposal_id": proposal_id})
        if isinstance(data, list):
            data = data[0] if data else False
        return bool(data)

    def insert_ai_memory(
        self,
        *,
        agent_id: str,
        content: str,
        scope: str = "personal",
        memory_type: str = "episodic",
        mission_id: str | None = None,
        summary: str | None = None,
        embedding: Sequence[float] | None = None,
        source_type: str | None = None,
        source_id: str | None = None,
        importance: float = 0.5,
    ) -> dict:
        """ai_memories 한 행 저장 (임베딩 1536차원 — text-embedding-3-small)."""
        row: dict[str, Any] = {
            "agent_id": agent_id,
            "mission_id": mission_id,
            "memory_type": memory_type,
            "scope": scope,
            "content": content,
            "summary": summary,
            "importance": importance,
            "source_type": source_type,
            "source_id": source_id,
        }
        if embedding is not None:
            row["embedding"] = list(embedding)
        return self.insert("ai_memories", row)

    # ── 정책·예산 ──
    def get_policy_row(self) -> dict:
        row = self.select_one("system_policies", filters={"id": 1})
        if row is None:
            raise DBError(
                "system_policies(id=1) 행이 없습니다 — supabase/migrations/0001_phase1_init.sql 을 먼저 실행하세요.",
                code="policy_row_missing",
            )
        return row

    def get_budget_status(self) -> dict:
        """v_budget_status(id=1) — KST 경계 · queued/running 은 예약액 합산."""
        row = self.select_one("v_budget_status", filters={"id": 1})
        if row is None:
            raise DBError("v_budget_status 행이 없습니다 — 마이그레이션 0001 적용을 확인하세요.", code="budget_view_missing")
        return row

    # ── 주민 ──
    def list_agents(self) -> list[dict]:
        return self.select("ai_agents", order_by="resident_no", desc=False)

    def get_agent_by_id(self, agent_id: str) -> dict | None:
        return self.select_one("ai_agents", filters={"id": agent_id})

    def get_agent(self, key: str) -> dict | None:
        """핸들(`doyun`) 또는 주민번호(`AI-00000002`)로 주민 행을 찾는다."""
        row = self.select_one("ai_agents", filters={"handle": key})
        if row is None:
            row = self.select_one("ai_agents", filters={"resident_no": key})
        return row

    def require_agent(self, key: str) -> dict:
        row = self.get_agent(key)
        if row is None:
            raise NotFoundError(f"ai_agents 에서 주민을 찾지 못했습니다: {key!r} — 시드 5명(0001 마이그레이션)을 확인하세요.",
                                code="agent_not_found")
        return row

    # ── agent_runs (예산 원장) ──
    def insert_agent_run(
        self,
        *,
        agent_id: str,
        model_alias: str,
        model_tier: str,
        model_name: str | None = None,
        reserved_cost_usd: Decimal | float | str = "0",
        status: str = "queued",
        trigger_source: str = "president_mission",
        run_type: str = "mission_turn",
        task_id: str | None = None,
        conversation_id: str | None = None,
        turn_no: int | None = None,
        metadata: Mapping[str, Any] | None = None,
        started_at: str | None = None,
    ) -> dict:
        if status not in RUN_STATUSES:
            raise DBError(f"agent_runs.status 허용값 아님: {status}", code="bad_run_status")
        if trigger_source not in TRIGGER_SOURCES:
            # agent_runs.trigger_source CHECK 는 'manual' 까지 허용하지만 LLM 게이트는 3종만 — 여기선 기록값만 검증
            raise DBError(f"agent_runs.trigger_source 허용값 아님: {trigger_source}", code="bad_trigger_source")
        if run_type not in RUN_TYPES:
            raise DBError(f"agent_runs.run_type 허용값 아님: {run_type}", code="bad_run_type")
        row = {
            "id": str(uuid4()),
            "agent_id": agent_id,
            "task_id": task_id,
            "conversation_id": conversation_id,
            "turn_no": turn_no,
            "trigger_source": trigger_source,
            "run_type": run_type,
            "status": status,
            "model_alias": model_alias,
            "model_name": model_name,
            "model_tier": model_tier,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "reserved_cost_usd": float(_as_decimal(reserved_cost_usd)),
            "cost_usd": 0.0,
            "metadata": jsonable(dict(metadata or {})),
            "started_at": started_at,
        }
        return self.insert("agent_runs", row)

    def mark_run_running(self, run_id: str, *, started_at: datetime | None = None) -> dict:
        rows = self.update("agent_runs", {"status": "running", "started_at": _now_iso(started_at)}, filters={"id": run_id})
        if not rows:
            raise DBError(f"agent_runs 행을 찾지 못했습니다: {run_id}", code="run_not_found")
        return rows[0]

    def settle_run_success(
        self,
        run_id: str,
        *,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: Decimal,
        reserved_cost_usd: Decimal | None = None,
        latency_ms: int | None = None,
        provider_request_id: str | None = None,
        metadata_patch: Mapping[str, Any] | None = None,
        finished_at: datetime | None = None,
    ) -> dict:
        """정산 성공 — cost_usd 로 예약액을 치환하고 status 를 succeeded 로.

        같은 UPDATE 로 status 가 queued/running → succeeded 로 바뀌면 DB 트리거
        fn_agent_runs_after_settle 가 ai_agents(오류 0 · 쿨다운 +30분)를 갱신한다.
        """
        rows = self.select("agent_runs", filters={"id": run_id}, limit=1)
        if not rows:
            raise DBError(f"agent_runs 행을 찾지 못했습니다: {run_id}", code="run_not_found")
        meta = dict(rows[0].get("metadata") or {})
        meta.update(jsonable(dict(metadata_patch or {})))
        values = {
            "status": "succeeded",
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "cost_usd": float(_as_decimal(cost_usd)),
            "reserved_cost_usd": float(_as_decimal(reserved_cost_usd if reserved_cost_usd is not None else cost_usd)),
            "latency_ms": latency_ms,
            "provider_request_id": provider_request_id,
            "finished_at": _now_iso(finished_at),
            "metadata": meta,
        }
        updated = self.update("agent_runs", values, filters={"id": run_id})
        if not updated:
            raise DBError(f"agent_runs 정산 실패: {run_id}", code="run_settle_failed")
        return updated[0]

    def settle_run_failure(
        self,
        run_id: str,
        *,
        status: str = "failed",
        error_code: str | None = None,
        error_message: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: Decimal | float | str = "0",
        reserved_cost_usd: Decimal | float | str | None = None,
        latency_ms: int | None = None,
        metadata_patch: Mapping[str, Any] | None = None,
        finished_at: datetime | None = None,
    ) -> dict:
        """정산 실패/타임아웃 — status 가 failed/timeout 으로 바뀌면 트리거가 오류 +1(3회면 자동 정지)."""
        if status not in ("failed", "timeout", "killed", "cancelled"):
            raise DBError(f"정산할 수 없는 실패 상태: {status}", code="bad_settle_status")
        rows = self.select("agent_runs", filters={"id": run_id}, limit=1)
        if not rows:
            raise DBError(f"agent_runs 행을 찾지 못했습니다: {run_id}", code="run_not_found")
        meta = dict(rows[0].get("metadata") or {})
        meta.update(jsonable(dict(metadata_patch or {})))
        values: dict[str, Any] = {
            "status": status,
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "cost_usd": float(_as_decimal(cost_usd)),
            "error_code": error_code,
            "error_message": (error_message or None) and str(error_message)[:1000],
            "latency_ms": latency_ms,
            "finished_at": _now_iso(finished_at),
            "metadata": meta,
        }
        if reserved_cost_usd is not None:
            values["reserved_cost_usd"] = float(_as_decimal(reserved_cost_usd))
        updated = self.update("agent_runs", values, filters={"id": run_id})
        if not updated:
            raise DBError(f"agent_runs 실패 정산 실패: {run_id}", code="run_settle_failed")
        return updated[0]

    # ── conversations · tasks · messages ──
    def create_conversation(
        self,
        *,
        mission_id: str | None,
        title: str,
        created_by_user_id: str | None = None,
        created_by_agent_id: str | None = None,
        max_turns: int = 6,
        kind: str = "mission",
        is_private: bool = True,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict:
        if not (1 <= int(max_turns) <= 6):
            raise DBError("conversations.max_turns 는 1~6 만 허용(DB CHECK)", code="bad_max_turns")
        row = {
            "id": str(uuid4()),
            "mission_id": mission_id,
            "kind": kind,
            "title": title[:200],
            "created_by_agent_id": created_by_agent_id,
            "created_by_user_id": created_by_user_id,
            "is_private": is_private,
            "turn_count": 0,
            "max_turns": int(max_turns),
            "status": "open",
            "metadata": jsonable(dict(metadata or {})),
        }
        return self.insert("conversations", row)

    def close_conversation(self, conversation_id: str, *, status: str = "closed") -> dict:
        if status not in ("open", "closed", "archived"):
            raise DBError(f"conversations.status 허용값 아님: {status}", code="bad_conversation_status")
        rows = self.update("conversations", {"status": status}, filters={"id": conversation_id})
        if not rows:
            raise NotFoundError(f"conversation 없음: {conversation_id}", code="conversation_not_found")
        return rows[0]

    def get_conversation(self, conversation_id: str) -> dict | None:
        return self.select_one("conversations", filters={"id": conversation_id})

    def create_task(
        self,
        *,
        mission_id: str,
        task_type: str,
        title: str,
        description: str = "",
        assigned_agent_id: str | None = None,
        created_by_agent_id: str | None = None,
        status: str = "queued",
        priority: int = 3,
        turn_no: int | None = None,
        parent_task_id: str | None = None,
        input_data: Mapping[str, Any] | None = None,
    ) -> dict:
        if task_type not in TASK_TYPES:
            task_type = "general"
        if status not in TASK_STATUSES:
            raise DBError(f"tasks.status 허용값 아님: {status}", code="bad_task_status")
        row = {
            "id": str(uuid4()),
            "mission_id": mission_id,
            "parent_task_id": parent_task_id,
            "task_type": task_type,
            "title": title[:200],
            "description": (description or "")[:4000],
            "assigned_agent_id": assigned_agent_id,
            "created_by_agent_id": created_by_agent_id,
            "status": status,
            "priority": max(1, min(5, int(priority))),
            "turn_no": turn_no,
            "input": jsonable(dict(input_data or {})),
        }
        return self.insert("tasks", row)

    def update_task(self, task_id: str, values: Mapping[str, Any]) -> dict:
        clean = dict(values)
        if "status" in clean and clean["status"] not in TASK_STATUSES:
            raise DBError(f"tasks.status 허용값 아님: {clean['status']}", code="bad_task_status")
        if "task_type" in clean and clean["task_type"] not in TASK_TYPES:
            clean["task_type"] = "general"
        rows = self.update("tasks", clean, filters={"id": task_id})
        if not rows:
            raise NotFoundError(f"task 없음: {task_id}", code="task_not_found")
        return rows[0]

    def get_task(self, task_id: str) -> dict | None:
        return self.select_one("tasks", filters={"id": task_id})

    def insert_message(
        self,
        conversation_id: str,
        *,
        sender_type: str,
        content: str,
        message_type: str = "chat",
        turn_no: int = 0,
        sender_agent_id: str | None = None,
        sender_user_id: str | None = None,
        run_id: str | None = None,
        task_id: str | None = None,
        citations: Sequence[Mapping[str, Any]] | None = None,
        token_count: int | None = None,
    ) -> dict:
        """messages 한 행. CHECK 제약(sender_* · message_type · turn_no ≤ max_turns)을 먼저 검증한다."""
        if sender_type == "agent" and not sender_agent_id:
            raise DBError("sender_type=agent 는 sender_agent_id 가 필요합니다 (messages_sender_chk)", code="bad_sender")
        if sender_type == "president" and not sender_user_id:
            raise DBError("sender_type=president 는 sender_user_id 가 필요합니다 (messages_sender_chk)", code="bad_sender")
        if sender_type not in ("agent", "president", "system"):
            raise DBError(f"messages.sender_type 허용값 아님: {sender_type}", code="bad_sender")
        if message_type not in MESSAGE_TYPES:
            raise DBError(f"messages.message_type 허용값 아님: {message_type}", code="bad_message_type")
        if not conversation_id:
            raise DBError("conversation_id 가 필요합니다", code="conversation_required")
        row = {
            "id": None,  # identity — 클라이언트가 보내지 않는다
            "conversation_id": conversation_id,
            "task_id": task_id,
            "run_id": run_id,
            "sender_type": sender_type,
            "sender_agent_id": sender_agent_id,
            "sender_user_id": sender_user_id,
            "message_type": message_type,
            "turn_no": int(turn_no),
            "content": content,
            "citations": jsonable(list(citations or [])),
            "token_count": token_count,
        }
        row.pop("id")
        return self.insert("messages", row)

    def list_messages(self, conversation_id: str) -> list[dict]:
        return self.select("messages", filters={"conversation_id": conversation_id}, order_by="id", desc=False)

    # ── proposals · approvals ──
    def create_proposal(
        self,
        *,
        mission_id: str | None,
        conversation_id: str | None,
        title: str,
        content_md: str,
        summary: str = "",
        proposal_type: str = "business_plan",
        proposed_by_agent_id: str | None = None,
        contributor_agent_ids: Sequence[str] | None = None,
        expected_revenue_krw: int = 0,
        virtual_revenue_credit: float = 0,
        expected_cost_krw: int = 0,
        financial_model: Mapping[str, Any] | None = None,
        risk_notes: str | None = None,
        verification_notes: str | None = None,
        verified_by_agent_id: str | None = None,
        verification_status: str = "pending",
        reality_action_required: str | None = None,
        status: str = "draft",
        submitted_at: datetime | None = None,
        artifact_path: str | None = None,
    ) -> dict:
        if proposal_type not in ("business_plan", "company_establishment", "reality_execution", "investment", "other"):
            raise DBError(f"proposals.proposal_type 허용값 아님: {proposal_type}", code="bad_proposal_type")
        if verification_status not in PROPOSAL_VERIFICATION_STATUSES:
            raise DBError(f"proposals.verification_status 허용값 아님: {verification_status}",
                          code="bad_verification_status")
        if int(expected_revenue_krw) < 0 or int(expected_cost_krw) < 0 or float(virtual_revenue_credit) < 0:
            raise DBError("금액은 0 이상이어야 합니다 (DB CHECK)", code="negative_amount")
        row = {
            "id": str(uuid4()),
            "mission_id": mission_id,
            "conversation_id": conversation_id,
            "proposal_type": proposal_type,
            "title": title[:200],
            "summary": summary,
            "content_md": content_md,
            "artifact_path": artifact_path,
            "proposed_by_agent_id": proposed_by_agent_id,
            "contributor_agent_ids": [str(x) for x in (contributor_agent_ids or [])],
            "expected_revenue_krw": int(expected_revenue_krw),
            "virtual_revenue_credit": float(virtual_revenue_credit),
            "actual_revenue_krw": 0,
            "expected_cost_krw": int(expected_cost_krw),
            "actual_cost_krw": 0,
            "financial_model": jsonable(dict(financial_model or {})),
            "risk_notes": risk_notes,
            "verification_notes": verification_notes,
            "verified_by_agent_id": verified_by_agent_id,
            "verification_status": verification_status,
            "reality_action_required": reality_action_required,
            "status": status,
            "submitted_at": _now_iso(submitted_at) if submitted_at is not None else None,
        }
        return self.insert("proposals", row)

    def get_proposal(self, proposal_id: str) -> dict | None:
        return self.select_one("proposals", filters={"id": proposal_id})

    def update_proposal(self, proposal_id: str, values: Mapping[str, Any]) -> dict:
        rows = self.update("proposals", values, filters={"id": proposal_id})
        if not rows:
            raise NotFoundError(f"proposal 없음: {proposal_id}", code="proposal_not_found")
        return rows[0]

    def create_approval(
        self,
        *,
        proposal_id: str,
        mission_id: str | None,
        title: str,
        request_summary: str = "",
        approval_type: str = "business_plan",
        requested_by_agent_id: str | None = None,
        expected_revenue_krw: int = 0,
        virtual_revenue_credit: float = 0,
        expected_cost_krw: int = 0,
        payload: Mapping[str, Any] | None = None,
        expires_in_hours: int = 72,
        now: datetime | None = None,
    ) -> dict:
        if approval_type not in APPROVAL_TYPES:
            raise DBError(f"approvals.approval_type 허용값 아님: {approval_type}", code="bad_approval_type")
        base = now or datetime.now(timezone.utc)
        from datetime import timedelta
        row = {
            "id": str(uuid4()),
            "proposal_id": proposal_id,
            "mission_id": mission_id,
            "approval_type": approval_type,
            "title": title[:200],
            "request_summary": request_summary,
            "requested_by_agent_id": requested_by_agent_id,
            "status": "pending",
            "expires_at": (base + timedelta(hours=int(expires_in_hours))).astimezone(timezone.utc).isoformat(),
            "expected_revenue_krw": int(expected_revenue_krw),
            "virtual_revenue_credit": float(virtual_revenue_credit),
            "actual_revenue_krw": 0,
            "expected_cost_krw": int(expected_cost_krw),
            "actual_cost_krw": 0,
            "payload": jsonable(dict(payload or {})),
        }
        return self.insert("approvals", row)

    def get_approval(self, approval_id: str) -> dict | None:
        return self.select_one("approvals", filters={"id": approval_id})

    def list_approvals(self, *, status: str | None = None) -> list[dict]:
        return self.select("approvals", filters={"status": status}, order_by="created_at", desc=True)

    def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        user_id: str,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> dict:
        """대통령 승인/반려 — approvals.status 갱신만 한다.

        같은 UPDATE 로 status 가 pending → approved/rejected 로 바뀌면 DB 트리거
        fn_approvals_after_decision 이 proposals.status 동기화 + audit_logs('approval.*') 를 남긴다.
        결정된 승인은 불변(fn_approvals_immutable) — 두 번째 결정은 DBConflictError.
        """
        normalized = APPROVAL_DECISIONS.get(str(decision).strip().lower())
        if normalized is None:
            raise ValueError(f"decision 은 approved/rejected 여야 합니다: {decision!r}")
        current = self.get_approval(approval_id)
        if current is None:
            raise NotFoundError(f"approvals 행을 찾지 못했습니다: {approval_id}", code="approval_not_found")
        if current.get("status") != "pending":
            raise DBConflictError(
                f"이미 결정된 승인입니다(status={current.get('status')}) — 결정된 승인은 변경할 수 없습니다.",
                code="approval_already_decided",
            )
        values = {
            "status": normalized,
            "decision_by_user_id": user_id,
            "decision_reason": (reason or None),
            "decided_at": _now_iso(now),
        }
        updated = self.update("approvals", values, filters={"id": approval_id, "status": "pending"})
        if not updated:
            raise DBConflictError("승인 상태가 방금 바뀌었습니다 — 다시 조회하세요.", code="approval_already_decided")
        return updated[0]

    # ── audit_logs (append-only) ──
    def insert_audit_log(self, row: Mapping[str, Any]) -> dict:
        data = dict(row)
        actor = data.get("actor_type", "worker")
        if actor not in AUDIT_ACTOR_TYPES:
            raise DBError(f"audit_logs.actor_type 허용값 아님: {actor}", code="bad_audit_actor")
        if data.get("severity", "info") not in AUDIT_SEVERITIES:
            raise DBError(f"audit_logs.severity 허용값 아님: {data.get('severity')}", code="bad_audit_severity")
        if not data.get("action") or not data.get("summary"):
            raise DBError("audit_logs 는 action 과 summary 가 필요합니다", code="bad_audit_row")
        clean = {k: v for k, v in data.items() if k in (
            "occurred_at", "actor_type", "actor_agent_id", "actor_user_id", "action",
            "entity_type", "entity_id", "severity", "summary", "details",
        )}
        clean["details"] = jsonable(dict(clean.get("details") or {}))
        return self.insert("audit_logs", clean)

    def list_audit_logs(self, *, action: str | None = None, limit: int = 100) -> list[dict]:
        return self.select("audit_logs", filters={"action": action}, order_by="id", desc=True, limit=limit)

    # ── 3단계: proposals 목록 · approvals 조회 ──
    def list_proposals(self, *, status: str | None = None, limit: int = 20) -> list[dict]:
        """proposals 목록 (최신 생성 순). status 를 주면 그 상태만."""
        return self.select("proposals", filters={"status": status}, order_by="created_at", desc=True, limit=int(limit))

    def list_approvals_for_proposal(self, proposal_id: str, *, limit: int = 5) -> list[dict]:
        return self.select(
            "approvals", filters={"proposal_id": proposal_id}, order_by="created_at", desc=True, limit=int(limit),
        )

    # ── 3단계: Storage (비공개 버킷 artifacts) ──
    def has_storage(self) -> bool:
        return getattr(self._client, "storage", None) is not None

    def storage_upload(
        self,
        bucket: str,
        path: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
        upsert: bool = False,
    ) -> dict:
        """supabase-py Storage: client.storage.from_(bucket).upload(path, data, {content-type, x-upsert})."""
        storage = getattr(self._client, "storage", None)
        if storage is None:
            raise NotConfiguredError(
                "이 DB 클라이언트에는 Storage 가 없습니다 — Supabase Storage(버킷 artifacts) 연동을 확인하세요.",
                ["storage"],
            )
        options = {"content-type": content_type, "x-upsert": "true" if upsert else "false"}
        try:
            resp = storage.from_(bucket).upload(path, data, options)
        except Exception as e:  # storage3 오류를 DBError 로 통일
            raise DBError(f"Storage 업로드 실패({bucket}/{path}): {str(e)[:300]}", code="storage_upload_failed") from e
        result = _obj_to_dict(resp)
        if result.get("error"):
            raise DBError(f"Storage 업로드 오류({bucket}/{path}): {result.get('error')}",
                          code="storage_upload_failed", detail=result)
        return result or {"path": path}

    def storage_signed_url(self, bucket: str, path: str, *, expires_in: int = 60) -> dict:
        """client.storage.from_(bucket).create_signed_url(path, expires_in) → {'url': ..., 'path': ...}."""
        storage = getattr(self._client, "storage", None)
        if storage is None:
            raise NotConfiguredError(
                "이 DB 클라이언트에는 Storage 가 없습니다 — Supabase Storage(버킷 artifacts) 연동을 확인하세요.",
                ["storage"],
            )
        try:
            resp = storage.from_(bucket).create_signed_url(path, int(expires_in))
        except Exception as e:
            raise DBError(f"Storage 서명 URL 발급 실패({bucket}/{path}): {str(e)[:300]}",
                          code="storage_signed_url_failed") from e
        result = _obj_to_dict(resp)
        if result.get("error"):
            raise DBError(f"Storage 서명 URL 오류({bucket}/{path}): {result.get('error')}",
                          code="storage_signed_url_failed", detail=result)
        url = (result.get("signedURL") or result.get("signed_url") or result.get("signedUrl")
               or result.get("url"))
        if not url:
            raise DBError(f"Storage 서명 URL 응답에 url 이 없습니다({bucket}/{path})",
                          code="storage_signed_url_failed", detail=result)
        return {"url": str(url), "path": path, "bucket": bucket, "expires_in": int(expires_in), "raw": result}


# ────────────────────────────────────────────────────────────────────────
# 선택: psycopg 직결 (SUPABASE_DB_URL) — 핑 + advisory lock 전용
# ────────────────────────────────────────────────────────────────────────

@dataclass
class DirectPG:
    """psycopg3 직결/풀러 래퍼(선택). 동시 실행 1개(advisory lock 42001) 확인용.

    Phase 2 에서는 필수가 아니다 — 없으면 워커는 advisory lock 없이 단일 프로세스(workers=1)로 돈다.
    """

    dsn: str

    @classmethod
    def from_settings(cls, settings: Settings) -> "DirectPG":
        if not settings.supabase_db_url:
            raise NotConfiguredError("SUPABASE_DB_URL 이 없습니다 — psycopg 직결은 선택 기능입니다.", ["SUPABASE_DB_URL"])
        return cls(dsn=settings.supabase_db_url)

    def connect(self):
        try:
            import psycopg  # 지연 import
        except Exception as e:  # pragma: no cover
            raise NotConfiguredError(
                "psycopg 가 설치되어 있지 않습니다 — 선택 기능입니다(`pip install 'psycopg[binary]'`).",
                ["psycopg"],
            ) from e
        return psycopg.connect(self.dsn, connect_timeout=5)

    def ping(self) -> bool:
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("select 1")
                return cur.fetchone()[0] == 1

    def try_advisory_lock(self, key: int = ADVISORY_LOCK_KEY) -> bool:
        """세션 단위 advisory lock — 이미 다른 워커가 잡고 있으면 False."""
        with self.connect() as conn:
            with conn.cursor() as cur:
                cur.execute("select pg_try_advisory_lock(%s)", (key,))
                return bool(cur.fetchone()[0])


def db_status(settings: Settings) -> dict:
    """DB 연결 설정 상태 요약 (비밀값 없음)."""
    return {
        "configured": not settings.missing_for_db_client(),
        "missing": settings.missing_for_db_client(),
        "client": "supabase-py(PostgREST · service_role)",
        "direct_pg_configured": bool(settings.supabase_db_url),
        "auth_configured": settings.auth_configured,
    }


def try_create_db(settings: Settings) -> tuple["SupabaseDB | None", dict]:
    """설정이 있으면 SupabaseDB 를 만들고, 없으면 (None, 상태) 를 돌려준다."""
    if settings.missing_for_db_client():
        return None, db_status(settings)
    try:
        return SupabaseDB.from_settings(settings), db_status(settings)
    except NotConfiguredError as e:
        st = db_status(settings)
        st["error"] = str(e)
        return None, st
