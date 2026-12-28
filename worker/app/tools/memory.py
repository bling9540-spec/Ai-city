"""AI CITY 3단계 — 임베딩 장기 기억 검색 & 거절 사유 feedback 저장.

스키마 정합 (supabase/migrations/0001_phase1_init.sql)
  · ai_memories: agent_id(uuid, not null) · mission_id · memory_type ∈ {episodic, semantic, reflection, feedback}
    scope ∈ {personal, team, city} · content · summary · embedding vector(1536) ·
    source_type ∈ {message, task, run, manual, proposal} · source_id text · importance 0..1
  · fn_match_memories(p_agent_id uuid, p_query_embedding vector(1536), p_match_count int, p_min_similarity float)
      → 본인 personal + 모든 team/city 기억에서 유사도 상위 N개 (embedding is not null 인 행만)

동작 원칙
  · EMBEDDING_ENABLED 플래그 기본 false — 플래그 OFF 이거나 OPENAI_API_KEY 가 없으면
    `embed_text()` 는 EmbeddingDisabledError, `search_memories()` 는 조용히 빈 리스트(오류 없음, 외부 호출 0회).
  · 임베딩 모델 text-embedding-3-small (1536차원, $0.02 / 1M tokens). openai / litellm 은 호출 시점에 지연 import.
  · 타임아웃은 워커 상한(≤60초, CALL_TIMEOUT_SEC) 안으로 자른다.
  · 예산 가드: 호출 전에 추정 비용(토큰 × 단가)을 남은 일/월 예산(v_budget_status) · Kill Switch · max_usd 캡과 비교해
    넘으면 호출하지 않고 EmbeddingBudgetError. (임베딩은 보강 기능이므로 검색 경로에서는 조용히 빈 결과로 떨어진다)
  · 거절 사유는 `save_feedback_memory()` 로 팀 기억(memory_type='feedback', scope='team', source_type='proposal')에 저장.
    임베딩이 꺼져 있으면 텍스트만 저장한다(embedding NULL — 나중에 임베딩만 붙이면 검색 대상이 된다).
  · 이 파일은 어떤 가짜 임베딩·가짜 기억도 만들지 않는다. 테스트는 client 를 주입해 mock 으로만 검증한다.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Mapping, Sequence

from ..audit import AuditLogger
from ..budget_guard import ABSOLUTE_MAX_TIMEOUT_SEC
from ..config import Settings
from ..db import DBError, SupabaseDB

EMBEDDING_MODEL_DEFAULT = "text-embedding-3-small"
EMBEDDING_DIMENSIONS = 1536                       # ai_memories.embedding vector(1536)
EMBEDDING_USD_PER_1M_TOKENS = Decimal("0.02")     # text-embedding-3-small 공개 단가
MAX_EMBEDDING_INPUT_CHARS = 6000                  # 입력 상한 (≈2,000 토큰 — 비용·지연 제한)
DEFAULT_TOP_K = 5
MAX_TOP_K = 20                                    # fn_match_memories 가 greatest(1, least(p_match_count, 20))
DEFAULT_MIN_SIMILARITY = 0.20
USD_QUANT = Decimal("0.000001")
FEEDBACK_IMPORTANCE = 0.70
FEEDBACK_IMPORTANCE_NO_REASON = 0.50


# ────────────────────────────────────────────────────────────────────────
# 예외 · 결과
# ────────────────────────────────────────────────────────────────────────

class EmbeddingError(RuntimeError):
    """임베딩 호출 실패(공급자 오류·타임아웃·응답 형식 이상·예산 확인 불가)."""

    def __init__(self, message: str, *, code: str = "embedding_error") -> None:
        super().__init__(message)
        self.code = code


class EmbeddingDisabledError(EmbeddingError):
    """EMBEDDING_ENABLED=false 또는 키 미설정 — 호출하지 않는다."""

    def __init__(self, message: str = "임베딩 비활성(EMBEDDING_ENABLED=false 또는 OPENAI_API_KEY 미설정)") -> None:
        super().__init__(message, code="embedding_disabled")


class EmbeddingBudgetError(EmbeddingError):
    """예산 가드 차단 — 공급자를 호출하지 않는다."""

    def __init__(self, message: str, *, code: str = "embedding_budget_exceeded") -> None:
        super().__init__(message, code=code)


@dataclass(frozen=True)
class EmbeddingResult:
    embedding: list[float]
    model: str
    input_tokens: int
    cost_usd: Decimal
    provider: str          # "openai" | "litellm"
    latency_ms: int
    truncated: bool = False
    text_chars: int = 0


# ────────────────────────────────────────────────────────────────────────
# 유틸
# ────────────────────────────────────────────────────────────────────────

def _dec(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _get(obj: Any, key: str, default: Any = None) -> Any:
    """dict / pydantic 객체 공통 읽기."""
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0xAC00 <= code <= 0xD7A3 or 0x1100 <= code <= 0x11FF or 0x3130 <= code <= 0x318F
        or 0x4E00 <= code <= 0x9FFF or 0x3040 <= code <= 0x30FF
    )


def estimate_embedding_tokens(text: str) -> int:
    """보수적 토큰 추정 — 한글·한자 1자≈1토큰, 그 밖 4자≈1토큰 (cl100k 계열 근사)."""
    s = str(text or "")
    cjk = sum(1 for ch in s if _is_cjk(ch))
    other = len(s) - cjk
    return max(1, cjk + (other + 3) // 4)


def estimate_embedding_cost_usd(tokens: int) -> Decimal:
    cost = (Decimal(max(0, int(tokens))) * EMBEDDING_USD_PER_1M_TOKENS) / Decimal(1_000_000)
    return cost.quantize(USD_QUANT, rounding=ROUND_HALF_UP)


def is_embedding_enabled(settings: Settings | None = None, client: Any | None = None) -> bool:
    """플래그 ON + (OPENAI_API_KEY 또는 테스트 주입 client) — 둘 다 있어야 임베딩을 시도한다."""
    settings = settings or Settings.from_env()
    return bool(settings.embedding_enabled and (settings.openai_api_key or client is not None))


def _clip(text: str, max_chars: int) -> str:
    text = str(text or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def _blocked(audit: AuditLogger | None, *, agent_id: str | None, code: str, reason: str,
             summary: str, details: Mapping[str, Any] | None = None) -> None:
    if audit is not None:
        audit.log(
            "memory.embedding_blocked",
            summary=summary[:500],
            actor_type="worker",
            entity_type="ai_memories",
            entity_id=agent_id,
            severity="warning",
            details={"code": code, "reason": reason, **dict(details or {})},
        )


def _failed(audit: AuditLogger | None, *, agent_id: str | None, code: str, error: str,
            details: Mapping[str, Any] | None = None) -> None:
    if audit is not None:
        audit.log(
            "memory.embedding_failed",
            summary=f"임베딩 실패 — {code}",
            actor_type="worker",
            entity_type="ai_memories",
            entity_id=agent_id,
            severity="warning",
            details={"code": code, "error": error[:300], **dict(details or {})},
        )


# ────────────────────────────────────────────────────────────────────────
# embed_text — 지연 import (openai / litellm) · 타임아웃 · 예산 가드
# ────────────────────────────────────────────────────────────────────────

def _call_openai_style(client: Any, *, model: str, text: str, timeout: float) -> Any:
    return client.embeddings.create(model=model, input=text, timeout=timeout)


def _make_openai_client(settings: Settings, timeout: float) -> Any:
    from openai import OpenAI  # 지연 import — 미설치 환경에서도 이 모듈은 import 된다

    return OpenAI(api_key=settings.openai_api_key, timeout=timeout, max_retries=0)


def _call_litellm(module: Any, *, model: str, text: str, api_key: str | None, timeout: float) -> Any:
    return module.embedding(
        model=f"openai/{model}", input=[text], api_key=api_key, timeout=timeout, num_retries=0,
    )


def embed_text(
    text: str,
    *,
    settings: Settings | None = None,
    timeout_sec: float | None = None,
    max_usd: Decimal | float | str | None = None,
    db: SupabaseDB | None = None,
    audit: AuditLogger | None = None,
    client: Any | None = None,
    litellm_module: Any | None = None,
    agent_id: str | None = None,
) -> EmbeddingResult:
    """텍스트 1건을 1536차원 임베딩으로 바꾼다 (text-embedding-3-small).

    · 비활성이면 EmbeddingDisabledError (공급자 호출 0회)
    · 예산 가드(db=v_budget_status · kill_switch · max_usd 캡)에 걸리면 EmbeddingBudgetError (호출 0회)
    · 공급자 오류·타임아웃·차원 이상이면 EmbeddingError
    """
    settings = settings or Settings.from_env()
    if not is_embedding_enabled(settings, client):
        raise EmbeddingDisabledError()
    raw_text = str(text or "").strip()
    if not raw_text:
        raise ValueError("embed_text: text 가 비어 있습니다")

    truncated = len(raw_text) > MAX_EMBEDDING_INPUT_CHARS
    input_text = raw_text[:MAX_EMBEDDING_INPUT_CHARS]
    est_tokens = estimate_embedding_tokens(input_text)
    est_cost = estimate_embedding_cost_usd(est_tokens)
    model = settings.embedding_model or EMBEDDING_MODEL_DEFAULT

    # ── 예산 가드: max_usd 캡 ──
    cap = _dec(max_usd)
    if cap is not None and est_cost > cap:
        _blocked(audit, agent_id=agent_id, code="max_usd_cap_exceeded",
                 reason=f"est ${est_cost} > cap ${cap}",
                 summary=f"임베딩 차단 — max_usd 캡 초과 (추정 ${est_cost} > ${cap})",
                 details={"estimated_cost_usd": float(est_cost), "max_usd": float(cap)})
        raise EmbeddingBudgetError(
            f"임베딩 예상 비용 ${est_cost} 이 상한 ${cap} 을 넘습니다", code="max_usd_cap_exceeded",
        )

    # ── 예산 가드: 남은 일/월 예산 + Kill Switch (DB 연결 시) ──
    if db is not None:
        try:
            row = db.get_budget_status()
        except DBError as e:
            _failed(audit, agent_id=agent_id, code="budget_check_failed", error=str(e))
            raise EmbeddingError(f"예산 확인 실패 — 임베딩 호출 중단: {e}", code="budget_check_failed") from e
        if row.get("kill_switch_active") is True:
            _blocked(audit, agent_id=agent_id, code="kill_switch", reason="kill_switch_active",
                     summary="임베딩 차단 — Kill Switch 작동 중")
            raise EmbeddingBudgetError("Kill Switch 가 켜져 있어 임베딩을 호출하지 않습니다", code="kill_switch")
        daily_remaining = _dec(row.get("daily_remaining_usd"))
        monthly_remaining = _dec(row.get("monthly_remaining_usd"))
        if daily_remaining is not None and (daily_remaining <= 0 or est_cost > daily_remaining):
            _blocked(audit, agent_id=agent_id, code="daily_budget_exhausted",
                     reason=f"daily_remaining_usd={daily_remaining}",
                     summary=f"임베딩 차단 — 일 예산 부족 (남은 ${daily_remaining} < 추정 ${est_cost})",
                     details={"daily_remaining_usd": float(daily_remaining), "estimated_cost_usd": float(est_cost)})
            raise EmbeddingBudgetError("오늘 예산이 남지 않아 임베딩을 호출하지 않습니다", code="daily_budget_exhausted")
        if monthly_remaining is not None and (monthly_remaining <= 0 or est_cost > monthly_remaining):
            _blocked(audit, agent_id=agent_id, code="monthly_budget_exhausted",
                     reason=f"monthly_remaining_usd={monthly_remaining}",
                     summary=f"임베딩 차단 — 월 예산 부족 (남은 ${monthly_remaining} < 추정 ${est_cost})",
                     details={"monthly_remaining_usd": float(monthly_remaining), "estimated_cost_usd": float(est_cost)})
            raise EmbeddingBudgetError("이번 달 예산이 남지 않아 임베딩을 호출하지 않습니다", code="monthly_budget_exhausted")

    # ── 타임아웃: 워커 상한(≤60초) 안으로 ──
    if timeout_sec is not None:
        timeout = float(timeout_sec)
    else:
        timeout = float(settings.call_timeout_sec)
    timeout = max(1.0, min(timeout, float(ABSOLUTE_MAX_TIMEOUT_SEC)))

    # ── 호출 (지연 import) ──
    provider = "openai"
    t0 = time.perf_counter()
    resp: Any
    try:
        if client is not None:
            resp = _call_openai_style(client, model=model, text=input_text, timeout=timeout)
        elif settings.openai_api_key:
            try:
                real_client = _make_openai_client(settings, timeout)
            except ImportError:
                real_client = None
            if real_client is not None:
                resp = _call_openai_style(real_client, model=model, text=input_text, timeout=timeout)
            else:
                provider = "litellm"
                module = litellm_module
                if module is None:
                    import litellm as module  # type: ignore[no-redef]  # 지연 import
                resp = _call_litellm(module, model=model, text=input_text,
                                     api_key=settings.openai_api_key, timeout=timeout)
        else:  # pragma: no cover - is_embedding_enabled 가 먼저 막는다
            raise EmbeddingDisabledError()
    except EmbeddingError:
        raise
    except Exception as e:  # 공급자·타임아웃·네트워크 오류 통일
        name = type(e).__name__
        code = "embedding_timeout" if (isinstance(e, TimeoutError) or "Timeout" in name) else "embedding_provider_error"
        _failed(audit, agent_id=agent_id, code=code, error=f"{name}: {e}",
                details={"provider": provider, "model": model, "timeout_sec": timeout})
        raise EmbeddingError(f"임베딩 호출 실패({code}): {name}: {str(e)[:200]}", code=code) from e
    latency_ms = int((time.perf_counter() - t0) * 1000)

    # ── 응답 파싱·검증 ──
    data = _get(resp, "data")
    first = data[0] if isinstance(data, (list, tuple)) and data else None
    vector_raw = _get(first, "embedding") if first is not None else None
    if not isinstance(vector_raw, (list, tuple)) or len(vector_raw) == 0:
        _failed(audit, agent_id=agent_id, code="empty_embedding", error="응답에 embedding 이 없습니다")
        raise EmbeddingError("임베딩 응답에 embedding 이 없습니다", code="empty_embedding")
    if len(vector_raw) != EMBEDDING_DIMENSIONS:
        _failed(audit, agent_id=agent_id, code="bad_embedding_dimension",
                error=f"차원 {len(vector_raw)} ≠ {EMBEDDING_DIMENSIONS}")
        raise EmbeddingError(
            f"임베딩 차원이 {len(vector_raw)} 입니다 — ai_memories.embedding 은 vector({EMBEDDING_DIMENSIONS}) 만 허용합니다",
            code="bad_embedding_dimension",
        )
    try:
        vector = [float(x) for x in vector_raw]
    except Exception as e:
        raise EmbeddingError("임베딩 벡터 값이 숫자가 아닙니다", code="bad_embedding_values") from e

    usage = _get(resp, "usage")
    used_tokens_raw = _get(usage, "prompt_tokens") if usage is not None else None
    if used_tokens_raw is None and usage is not None:
        used_tokens_raw = _get(usage, "total_tokens")
    try:
        used_tokens = int(used_tokens_raw) if used_tokens_raw is not None else est_tokens
    except Exception:
        used_tokens = est_tokens
    if used_tokens <= 0:
        used_tokens = est_tokens
    cost = estimate_embedding_cost_usd(used_tokens)

    return EmbeddingResult(
        embedding=vector,
        model=model,
        input_tokens=used_tokens,
        cost_usd=cost,
        provider=provider,
        latency_ms=latency_ms,
        truncated=truncated,
        text_chars=len(input_text),
    )


# ────────────────────────────────────────────────────────────────────────
# search_memories — fn_match_memories RPC 래퍼
# ────────────────────────────────────────────────────────────────────────

def _normalize_hit(row: Mapping[str, Any]) -> dict | None:
    if not isinstance(row, Mapping):
        return None
    memory_id = row.get("memory_id", row.get("id"))
    content = str(row.get("content") or "").strip()
    summary = row.get("summary")
    if not content and not summary:
        return None
    sim = row.get("similarity")
    try:
        similarity = float(sim) if sim is not None else None
    except Exception:
        similarity = None
    summary_text = str(summary).strip() if summary else None
    # fn_match_memories 는 memory_type 을 돌려주지 않는다 — feedback 원장의 고정 접두사로 추론해 표시만 붙인다.
    memory_type = row.get("memory_type")
    if not memory_type and (content.startswith("[승인 반려]") or (summary_text or "").startswith("반려 사유:")):
        memory_type = "feedback"
    return {
        "memory_id": memory_id,
        "owner_id": row.get("owner_id", row.get("agent_id")),
        "content": content,
        "summary": summary_text,
        "scope": str(row.get("scope") or "personal"),
        "memory_type": str(memory_type) if memory_type else None,
        "importance": row.get("importance"),
        "similarity": similarity,
        "created_at": row.get("created_at"),
    }


def search_memories(
    db: SupabaseDB | None,
    agent_id: str | None,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    *,
    settings: Settings | None = None,
    audit: AuditLogger | None = None,
    min_similarity: float = DEFAULT_MIN_SIMILARITY,
    embedding_client: Any | None = None,
    litellm_module: Any | None = None,
) -> list[dict]:
    """장기 기억 검색 — query 를 임베딩해 fn_match_memories RPC 를 호출하고 상위 top_k 행을 돌려준다.

    비활성(EMBEDDING_ENABLED=false · 키 없음) 이거나 예산·공급자 문제가 있으면 **조용히 []** 를 돌려준다
    (기억 검색은 프롬프트 보강 기능이므로 미션을 멈추지 않는다 — 차단·실패 사유는 audit_logs 에 남는다).
    """
    if db is None or not agent_id:
        return []
    settings = settings or Settings.from_env()
    if not is_embedding_enabled(settings, embedding_client):
        return []
    query_text = _clip(str(query or ""), MAX_EMBEDDING_INPUT_CHARS)
    if not query_text:
        return []
    try:
        emb = embed_text(
            query_text, settings=settings, db=db, audit=audit, client=embedding_client,
            litellm_module=litellm_module, agent_id=str(agent_id),
        )
    except (EmbeddingError, ValueError):
        return []
    k = max(1, min(int(top_k or DEFAULT_TOP_K), MAX_TOP_K))
    try:
        rows = db.match_memories(
            str(agent_id), emb.embedding, match_count=k, min_similarity=float(min_similarity),
        )
    except DBError:
        return []
    hits: list[dict] = []
    for row in rows or []:
        hit = _normalize_hit(row)
        if hit is not None:
            hits.append(hit)
        if len(hits) >= k:
            break
    return hits


# ────────────────────────────────────────────────────────────────────────
# save_feedback_memory — 승인 거절(rejected) 사유 → 팀 기억(feedback)
# ────────────────────────────────────────────────────────────────────────

def save_feedback_memory(
    db: SupabaseDB | None,
    proposal_id: str | None,
    agent_id: str | None,
    reason: str | None,
    *,
    mission_id: str | None = None,
    approval_id: str | None = None,
    title: str | None = None,
    actor_user_id: str | None = None,
    settings: Settings | None = None,
    audit: AuditLogger | None = None,
    importance: float | None = None,
    embed: bool = True,
    embedding_client: Any | None = None,
    litellm_module: Any | None = None,
    now: datetime | None = None,
) -> dict:
    """승인 반려 사유를 ai_memories 에 `memory_type='feedback'`, `scope='team'` 으로 저장한다.

    · EMBEDDING_ENABLED=false(기본) 면 텍스트만 저장(embedding NULL). 나중에 임베딩만 채우면 fn_match_memories 검색 대상이 된다.
    · 임베딩이 켜져 있어도 예산·공급자 문제로 실패하면 텍스트만 저장하고 `embedded:false` · `embedding_error` 를 남긴다
      (반려 결정 자체를 막지 않는다).
    · agent_id 가 없으면(제안서에 제안 주민이 없는 드문 경우) 저장하지 않고 saved:false 를 돌려준다.
    """
    if db is None:
        return {"saved": False, "reason": "db_not_connected"}
    agent_key = str(agent_id or "").strip()
    if not agent_key:
        return {"saved": False, "reason": "agent_id_missing", "proposal_id": proposal_id}
    settings = settings or Settings.from_env()

    proposal: dict | None = None
    if proposal_id:
        try:
            proposal = db.get_proposal(str(proposal_id))
        except Exception:
            proposal = None
    if proposal:
        mission_id = mission_id or proposal.get("mission_id")
        title = title or proposal.get("title")

    reason_text = str(reason or "").strip()
    title_text = str(title or "").strip() or f"제안서 {proposal_id or '(id 없음)'}"
    if reason_text:
        content = f"[승인 반려] {title_text} — 사유: {reason_text}"
        summary = _clip(f"반려 사유: {reason_text}", 160)
        imp = FEEDBACK_IMPORTANCE
    else:
        content = f"[승인 반려] {title_text} — 사유 미기재 (다음 제안서에서 같은 약점을 보완할 것)"
        summary = "승인 반려 — 사유 미기재"
        imp = FEEDBACK_IMPORTANCE_NO_REASON
    if importance is not None:
        imp = float(importance)
    imp = max(0.0, min(1.0, imp))

    embedding: list[float] | None = None
    embedding_info: dict[str, Any] = {"embedded": False, "error": None}
    if embed and is_embedding_enabled(settings, embedding_client):
        try:
            emb = embed_text(
                content, settings=settings, db=db, audit=audit, client=embedding_client,
                litellm_module=litellm_module, agent_id=agent_key,
            )
            embedding = emb.embedding
            embedding_info = {
                "embedded": True, "error": None,
                "input_tokens": emb.input_tokens, "cost_usd": float(emb.cost_usd),
            }
        except EmbeddingError as e:
            embedding_info = {"embedded": False, "error": f"{e.code}: {e}"[:200], "code": e.code}

    saved = db.insert_ai_memory(
        agent_id=agent_key,
        content=content,
        scope="team",
        memory_type="feedback",
        mission_id=mission_id,
        summary=summary,
        embedding=embedding,
        source_type="proposal",
        source_id=str(proposal_id) if proposal_id else None,
        importance=imp,
    )
    memory_id = saved.get("id") if isinstance(saved, Mapping) else None

    if audit is not None:
        audit.log(
            "memory.saved",
            summary=f"반려 사유를 팀 기억(feedback)에 저장 — {title_text[:80]}",
            actor_type="president" if actor_user_id else "worker",
            actor_user_id=actor_user_id,
            entity_type="ai_memories",
            entity_id=memory_id,
            severity="info",
            occurred_at=now,
            details={
                "memory_type": "feedback",
                "scope": "team",
                "source_type": "proposal",
                "source_id": str(proposal_id) if proposal_id else None,
                "proposal_id": proposal_id,
                "approval_id": approval_id,
                "agent_id": agent_key,
                "embedded": bool(embedding_info.get("embedded")),
                "importance": imp,
                "reason_chars": len(reason_text),
            },
        )

    return {
        "saved": True,
        "memory_id": memory_id,
        "memory_type": "feedback",
        "scope": "team",
        "source_type": "proposal",
        "source_id": str(proposal_id) if proposal_id else None,
        "agent_id": agent_key,
        "importance": imp,
        "content": content,
        "summary": summary,
        "embedded": bool(embedding_info.get("embedded")),
        "embedding_error": embedding_info.get("error"),
        "proposal_id": proposal_id,
        "approval_id": approval_id,
        "mission_id": mission_id,
    }
