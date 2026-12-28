"""AI CITY Phase 2 — 가드가 입은 LLM 호출 (`guarded_llm_call`) + LiteLLM 백엔드.

호출 1건의 순서 (문서 01-architecture §3.1 의사코드 그대로)
  1. 트리거 화이트리스트      {schedule, external_issue, president_mission} 외 즉시 예외(PolicyViolation)
  2. 사전 게이트
       · DB 모드  : `fn_check_run_allowed(agent_id, trigger)` RPC (Kill Switch · 주민 상태 · 연속 오류 ·
                    쿨다운 · 일/월 예산 · 페이싱) + 남은 예산 ≥ 예약액 비교
       · 로컬 모드: `BudgetGuard.prepare_call()` (DB 판정의 메모리 미러 — 테스트/오프라인용)
  3. 토큰 사전 계산 — 입력(+10% 마진) + 출력 ≤ max_tokens_per_call(8,000)
  4. 예약(reserve) — 최악 비용(출력=max_output 가정)을 agent_runs 에 queued 로 잡고 running 으로
  5. 호출 — LiteLLM Router timeout 55초 / 워커 상한 60초 (백엔드가 timeout_sec 를 받는다)
  6. 정산(settle)
       · 성공      : 실제 토큰·비용으로 치환(status=succeeded, cost_usd) — DB 트리거가 쿨다운·오류 0 갱신
       · 타임아웃  : status=timeout, 입력 토큰 비용만 반영 — DB 트리거가 오류 +1 (3회면 자동 정지)
       · 공급자 오류: status=failed, cost 0 — DB 트리거가 오류 +1
       · 토큰 상한 초과: run.token_cap_breached critical 감사 (DB CHECK 8,000 백스톱)
  7. 감사(audit_logs): run.succeeded / run.failed / run.timeout / run.blocked_* / budget.blocked

⚠ 이 모듈은 실제 키가 없으면 LLM 을 호출하지 않는다. 테스트는 `LLMBackend` 인터페이스를 구현한
   모의 백엔드(tests/fakes.py)를 주입해 mock 으로 검증한다 — 가짜 응답을 실제 결과로 저장하지 않는다.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from .audit import AuditLogger
from .budget_guard import (
    ABSOLUTE_MAX_TIMEOUT_SEC,
    PRICING,
    ROUTER_TIMEOUT_MARGIN_SEC,
    TRIGGERS,
    AgentState,
    BudgetGuard,
    InMemoryLedger,
    Policy,
    PolicyViolation,
    blocked_run_status,
    estimate_cost,
)
from .config import Settings
from .db import SupabaseDB
from .residents import Resident, resolve_model

DEFAULT_LITELLM_CONFIG = Path(__file__).resolve().parent.parent / "config" / "litellm.yaml"
DEFAULT_LITELLM_GEMINI_CONFIG = Path(__file__).resolve().parent.parent / "config" / "litellm.gemini.yaml"
US_DOLLAR_QUANT = Decimal("0.000001")


# ────────────────────────────────────────────────────────────────────────
# 예외 · 응답
# ────────────────────────────────────────────────────────────────────────

class LLMError(Exception):
    pass


class LLMTimeoutError(LLMError):
    """공급자/라우터 타임아웃 (재시도 가능)."""


class LLMProviderError(LLMError):
    """공급자 오류 — code·retryable 로 재시도 여부를 구분한다."""

    def __init__(self, message: str, *, code: str = "provider_error", retryable: bool = False,
                 status_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code


@dataclass
class LLMResponse:
    """백엔드가 돌려주는 정규화된 응답."""
    content: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal | None = None
    model_name: str | None = None
    provider_request_id: str | None = None
    fallback_used: bool = False
    finish_reason: str | None = None


@runtime_checkable
class LLMBackend(Protocol):
    """LLM 호출 백엔드 인터페이스 — LiteLLMBackend(실제) / 테스트용 모의 백엔드."""

    def complete(self, model_alias: str, messages: list[dict], *, max_tokens: int,
                 temperature: float | None = None, timeout_sec: float = 55) -> LLMResponse: ...


# ────────────────────────────────────────────────────────────────────────
# 토큰 추정
# ────────────────────────────────────────────────────────────────────────

def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0xAC00 <= code <= 0xD7A3        # 한글 음절
        or 0x1100 <= code <= 0x11FF     # 한글 자모
        or 0x3130 <= code <= 0x318F     # 호환 자모
        or 0x4E00 <= code <= 0x9FFF     # CJK 통합 한자
        or 0x3040 <= code <= 0x30FF     # 가나
    )


def estimate_prompt_tokens(messages: Sequence[Mapping[str, Any]]) -> int:
    """보수적 입력 토큰 추정 (litellm.token_counter 를 못 쓸 때).

    한글·한자 등 CJK 문자는 1자 ≈ 1토큰, 그 밖(ASCII·기호)은 3자 ≈ 1토큰으로 센다.
    메시지마다 역할/구분 토큰 6개를 더한다. 과소 추정을 피하는 쪽으로 잡았다.
    """
    total = 0
    for m in messages:
        content = m.get("content") if isinstance(m, Mapping) else ""
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, Mapping):
                    parts.append(str(part.get("text", "")))
            content = " ".join(parts)
        text = str(content or "")
        cjk = sum(1 for ch in text if _is_cjk(ch))
        other = len(text) - cjk
        total += cjk + (other + 2) // 3 + 6
    return max(1, total)


def count_messages_tokens(backend: Any, alias: str, messages: Sequence[Mapping[str, Any]]) -> int:
    """백엔드가 token_counter 를 제공하면 그것을, 아니면 보수적 추정을 쓴다."""
    counter = getattr(backend, "count_tokens", None)
    if callable(counter):
        try:
            val = int(counter(alias, list(messages)))
            if val > 0:
                return val
        except Exception:
            pass
    return estimate_prompt_tokens(messages)


# ────────────────────────────────────────────────────────────────────────
# LiteLLM 설정 · 백엔드
# ────────────────────────────────────────────────────────────────────────

def get_litellm_config_path() -> Path:
    return DEFAULT_LITELLM_CONFIG


def load_litellm_config(path: str | Path | None = None) -> dict:
    """config/litellm.yaml 파싱 (PyYAML 지연 import)."""
    p = Path(path) if path else DEFAULT_LITELLM_CONFIG
    if not p.is_file():
        raise LLMProviderError(f"LiteLLM 설정 파일이 없습니다: {p}", code="litellm_config_missing")
    try:
        import yaml  # 지연 import
    except Exception as e:  # pragma: no cover
        raise LLMProviderError("PyYAML 이 설치되어 있지 않습니다 — pip install -r requirements.txt", code="yaml_missing") from e
    doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or not isinstance(doc.get("model_list"), list):
        raise LLMProviderError("litellm.yaml 형식 오류 — model_list 가 없습니다", code="litellm_config_invalid")
    return doc


def _deep_get(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _map_litellm_error(exc: Exception) -> LLMError:
    name = type(exc).__name__
    status_code = getattr(exc, "status_code", None)
    message = f"{name}: {str(exc)[:400]}"
    if isinstance(exc, (TimeoutError,)) or "Timeout" in name:
        return LLMTimeoutError(message)
    if status_code == 429 or "RateLimit" in name:
        return LLMProviderError(message, code="rate_limited", retryable=True, status_code=429)
    if isinstance(status_code, int) and status_code >= 500:
        return LLMProviderError(message, code="provider_5xx", retryable=True, status_code=status_code)
    if any(tag in name for tag in ("APIConnection", "ServiceUnavailable", "InternalServerError", "Timeout")):
        return LLMProviderError(message, code="provider_unavailable", retryable=True, status_code=status_code)
    return LLMProviderError(message, code="provider_error", retryable=False, status_code=status_code)


class LiteLLMBackend:
    """LiteLLM Router 기반 실제 백엔드 (litellm 은 호출 시점에 지연 import).

    · config/litellm.yaml 의 model_list(별칭 → 실제 모델·폴백)을 그대로 로드한다.
    · router timeout 은 55초(설정) — guarded_llm_call 이 계산한 timeout_sec(≤55)을 넘긴다.
    · 키는 litellm.yaml 의 `os.environ/...` 참조로만 읽는다(이 코드는 키 값을 보지 않는다).
    """

    def __init__(self, settings: Settings | None = None, *, config_path: str | Path | None = None,
                 router: Any = None, litellm_module: Any = None) -> None:
        self.settings = settings
        if config_path is not None:
            self.config_path = Path(config_path)
        elif settings is not None and getattr(settings, "gemini_only", False):
            # LLM_PROVIDER=gemini — agent-reasoning 도 Gemini 무료 모델로 라우팅하는 전용 설정
            self.config_path = DEFAULT_LITELLM_GEMINI_CONFIG
        else:
            self.config_path = DEFAULT_LITELLM_CONFIG
        self._router = router
        self._litellm = litellm_module
        self._config: dict | None = None

    def load_config(self) -> dict:
        if self._config is None:
            self._config = load_litellm_config(self.config_path)
        return self._config

    def available_aliases(self) -> list[str]:
        return [str(m.get("model_name")) for m in self.load_config().get("model_list", []) if isinstance(m, Mapping)]

    def configured_model_name(self, model_alias: str) -> str | None:
        """이 백엔드 설정(litellm*.yaml)에서 별칭에 연결된 실제 모델명 (예: gemini/gemini-3.5-flash-lite)."""
        for m in self.load_config().get("model_list", []):
            if isinstance(m, Mapping) and m.get("model_name") == model_alias:
                params = m.get("litellm_params") or {}
                model = params.get("model") if isinstance(params, Mapping) else None
                if model:
                    return str(model)
        primary = PRICING.get(model_alias)
        return primary.model_name if primary else None

    def _ensure(self) -> tuple[Any, Any]:
        if self._router is not None:
            return self._router, self._litellm
        try:
            import litellm  # 지연 import — 미설치 환경에서도 모듈 import 는 된다
        except Exception as e:  # pragma: no cover
            raise LLMProviderError(
                "litellm 패키지가 설치되어 있지 않습니다 — worker 에서 `pip install -r requirements.txt` 를 실행하세요.",
                code="litellm_not_installed", retryable=False,
            ) from e
        cfg = self.load_config()
        rs = cfg.get("router_settings") or {}
        kwargs: dict[str, Any] = {
            "model_list": cfg["model_list"],
            "timeout": float(rs.get("timeout", 55)),
            "num_retries": int(rs.get("num_retries", 0)),
        }
        if rs.get("fallbacks"):
            kwargs["fallbacks"] = rs["fallbacks"]
        if rs.get("allowed_fails") is not None:
            kwargs["allowed_fails"] = int(rs["allowed_fails"])
        if rs.get("cooldown_time") is not None:
            kwargs["cooldown_time"] = int(rs["cooldown_time"])
        self._router = litellm.Router(**kwargs)
        self._litellm = litellm
        if self.settings is not None and getattr(self.settings, "gemini_only", False):
            # Gemini 3.5 Flash-Lite 는 temperature 를 지원하지 않는다(UnsupportedParamsError) →
            # gemini 모드에서는 지원 안 하는 파라미터를 조용히 드롭한다.
            litellm.drop_params = True
        return self._router, self._litellm

    def count_tokens(self, model_alias: str, messages: list[dict]) -> int:
        """litellm.token_counter 가 있으면 그 값, 없으면 보수적 추정.

        LLM_PROVIDER=gemini 일 때는 보수적 휴리스틱(estimate_prompt_tokens)을 쓴다:
        2026-12-28 실측에서 litellm.token_counter 가 Gemini 실제 입력 토큰보다 약 35% 높게 세어
        (T5: 5,385 vs 실제 3,936) 출력 배분(8,000 − 입력×1.1)을 불필요하게 깎아 T5 JSON 을 잘렸다.
        같은 실측에서 estimate_prompt_tokens 는 실제와 3~9% 이내로 맞았다(입력 10% 마진 안).
        """
        if self.settings is not None and getattr(self.settings, "gemini_only", False):
            return estimate_prompt_tokens(messages)
        router, litellm = self._router, self._litellm
        if litellm is None:
            try:
                import litellm as _litellm  # type: ignore
                litellm = _litellm
            except Exception:
                litellm = None
        counter = getattr(litellm, "token_counter", None) if litellm is not None else None
        if callable(counter):
            model_name = self.configured_model_name(model_alias) or model_alias
            try:
                val = counter(model=model_name, messages=messages)
                if isinstance(val, int) and val > 0:
                    return val
            except Exception:
                pass
        return estimate_prompt_tokens(messages)

    def complete(self, model_alias: str, messages: list[dict], *, max_tokens: int,
                 temperature: float | None = None, timeout_sec: float = 55) -> LLMResponse:
        router, litellm = self._ensure()
        kwargs: dict[str, Any] = {
            "model": model_alias,
            "messages": messages,
            "max_tokens": int(max_tokens),
            "timeout": float(timeout_sec),
        }
        if temperature is not None and not (self.settings is not None and getattr(self.settings, "gemini_only", False)):
            kwargs["temperature"] = float(temperature)
        try:
            resp = router.completion(**kwargs)
        except LLMError:
            raise
        except Exception as e:
            raise _map_litellm_error(e) from e
        return self._parse_response(resp, litellm, model_alias,
                                    expected_model=self.configured_model_name(model_alias))

    @staticmethod
    def _parse_response(resp: Any, litellm: Any, model_alias: str,
                        expected_model: str | None = None) -> LLMResponse:
        usage = _deep_get(resp, "usage")
        prompt_tokens = int(_deep_get(usage, "prompt_tokens", 0) or 0)
        completion_tokens = int(_deep_get(usage, "completion_tokens", 0) or 0)
        choices = _deep_get(resp, "choices", []) or []
        content = ""
        finish_reason = None
        if choices:
            message = _deep_get(choices[0], "message")
            content = _deep_get(message, "content", "") or ""
            finish_reason = _deep_get(choices[0], "finish_reason")
        model_name = str(_deep_get(resp, "model", "") or "")
        hidden = _deep_get(resp, "hidden_params", None) or _deep_get(resp, "_hidden_params", None)
        provider_request_id = _deep_get(resp, "id", None)
        if isinstance(hidden, Mapping):
            provider_request_id = hidden.get("custom_llm_provider_response_id") or hidden.get("response_id") or provider_request_id
            cost_raw = hidden.get("response_cost")
        else:
            cost_raw = None
        if cost_raw is None and litellm is not None:
            try:
                cost_raw = litellm.completion_cost(completion_response=resp)
            except Exception:
                cost_raw = None
        cost_usd: Decimal | None = None
        if cost_raw is not None:
            try:
                cost_usd = Decimal(str(cost_raw)).quantize(US_DOLLAR_QUANT)
            except Exception:
                cost_usd = None
        primary = PRICING.get(model_alias)
        primary_model = expected_model or (primary.model_name if primary else "")
        primary_base = primary_model.lower().split("/")[-1] if primary_model else ""
        fallback_used = bool(model_name) and bool(primary_base) and (primary_base not in model_name.lower())
        return LLMResponse(
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            model_name=model_name or (primary_model or None),
            provider_request_id=str(provider_request_id) if provider_request_id else None,
            fallback_used=fallback_used,
            finish_reason=str(finish_reason) if finish_reason else None,
        )


# ────────────────────────────────────────────────────────────────────────
# 호출 결과
# ────────────────────────────────────────────────────────────────────────

def _usd(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None:
        return Decimal("0")
    return Decimal(str(value))


@dataclass
class LLMCallResult:
    called: bool
    status: str                      # succeeded | failed | timeout | blocked_budget | blocked_policy | blocked_cooldown | blocked_loop
    model_alias: str
    model_tier: str
    model_name: str | None = None
    override_tier: bool = False
    resident_no: str | None = None
    agent_name: str | None = None
    turn_no: int | None = None
    run_id: str | None = None
    content: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reserved_usd: Decimal | None = None
    cost_usd: Decimal | None = None
    latency_ms: int | None = None
    provider_request_id: str | None = None
    fallback_used: bool = False
    blocked_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    token_cap_breached: bool = False
    auto_stopped: bool = False
    agent_status_after: str | None = None
    consecutive_errors_after: int | None = None
    audit_events: list[str] = field(default_factory=list)
    detail: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"

    @property
    def blocked(self) -> bool:
        return self.status.startswith("blocked_")

    @property
    def retryable(self) -> bool:
        return self.status == "timeout" or bool(self.detail.get("retryable"))

    def to_dict(self, *, include_content: bool = True) -> dict:
        return {
            "called": self.called,
            "status": self.status,
            "ok": self.ok,
            "blocked": self.blocked,
            "retryable": self.retryable,
            "model_alias": self.model_alias,
            "model_tier": self.model_tier,
            "model_name": self.model_name,
            "override_tier": self.override_tier,
            "resident_no": self.resident_no,
            "agent_name": self.agent_name,
            "turn_no": self.turn_no,
            "run_id": self.run_id,
            "content": self.content if include_content else None,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reserved_usd": _usd(self.reserved_usd),
            "cost_usd": _usd(self.cost_usd),
            "latency_ms": self.latency_ms,
            "provider_request_id": self.provider_request_id,
            "fallback_used": self.fallback_used,
            "blocked_reason": self.blocked_reason,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "token_cap_breached": self.token_cap_breached,
            "auto_stopped": self.auto_stopped,
            "agent_status_after": self.agent_status_after,
            "consecutive_errors_after": self.consecutive_errors_after,
            "audit_events": list(self.audit_events),
            "detail": self.detail,
        }


# ────────────────────────────────────────────────────────────────────────
# 유틸
# ────────────────────────────────────────────────────────────────────────

def _blocked_audit_action(reason: str | None, status: str) -> str:
    if status == "blocked_budget" or reason in ("daily_budget_exhausted", "monthly_budget_exhausted", "pacing_guard"):
        return "budget.blocked"
    if status == "blocked_cooldown":
        return "run.blocked_cooldown"
    if status == "blocked_loop":
        return "run.blocked_loop"
    return "run.blocked_policy"


def _emit(audit: AuditLogger | None, events: list[str], action: str, **kwargs: Any) -> None:
    events.append(action)
    if audit is not None:
        audit.log(action, **kwargs)


def _agent_after(db: SupabaseDB, agent_id: str, agent_row: Mapping[str, Any] | None) -> dict:
    """정산 후 ai_agents 행을 다시 읽어 호출자의 agent_row 에 반영하고 돌려준다."""
    try:
        after = db.get_agent_by_id(agent_id) or {}
    except Exception:
        after = {}
    if agent_row is not None and after and isinstance(agent_row, dict):
        for key in ("status", "consecutive_errors", "cooldown_until", "last_run_at"):
            if key in after:
                agent_row[key] = after[key]
    return after


def _effective_timeout_sec(policy: Policy | None, fallback: int = ABSOLUTE_MAX_TIMEOUT_SEC) -> int:
    base = policy.timeout_seconds if policy is not None else fallback
    return min(int(base), ABSOLUTE_MAX_TIMEOUT_SEC)


# ────────────────────────────────────────────────────────────────────────
# guarded_llm_call
# ────────────────────────────────────────────────────────────────────────

def guarded_llm_call(
    *,
    resident: Resident,
    messages: list[dict],
    backend: LLMBackend,
    turn_no: int | None = None,
    trigger: str = "president_mission",
    # 로컬 모드 (DB 없이 — 테스트·오프라인)
    guard: BudgetGuard | None = None,
    agent_state: AgentState | None = None,
    # DB 모드 (실 Supabase — fn_check_run_allowed + agent_runs 원장)
    db: SupabaseDB | None = None,
    agent_row: Mapping[str, Any] | None = None,
    # 공통
    audit: AuditLogger | None = None,
    requested_max_output: int | None = None,
    temperature: float | None = None,
    prompt_tokens: int | None = None,
    token_counter: Callable[[Sequence[Mapping[str, Any]]], int] | None = None,
    run_type: str = "mission_turn",
    mission_id: str | None = None,
    conversation_id: str | None = None,
    task_id: str | None = None,
    max_usd_cap: Decimal | float | str | None = None,
    now: datetime | None = None,
    clock: Callable[[], float] | None = None,
    provider: str | None = None,
) -> LLMCallResult:
    """가드(트리거·정책·예산·토큰·턴)를 통과한 LLM 호출 1건. 차단돼도 예외 대신 결과(status=blocked_*)로 돌려준다.

    · trigger 가 화이트리스트 밖이면 `PolicyViolation` 예외 (호출 경로 자체가 없다).
    · db + agent_row 가 주어지면 DB 모드(fn_check_run_allowed RPC + agent_runs 원장).
      아니면 로컬 모드(BudgetGuard.prepare_call/reserve/settle_*).
    """
    BudgetGuard.check_trigger(trigger)  # 허용되지 않은 트리거는 즉시 예외
    now = now or datetime.now(timezone.utc)
    resolution = resolve_model(resident, turn_no, provider=provider)
    requested = int(requested_max_output if requested_max_output is not None else resident.max_output_tokens)
    temp = resident.temperature if temperature is None else float(temperature)
    cap = _dec(max_usd_cap) if max_usd_cap is not None else None
    clock = clock or time.perf_counter
    events: list[str] = []

    if prompt_tokens is None:
        if token_counter is not None:
            prompt_tokens = int(token_counter(messages))
        else:
            prompt_tokens = count_messages_tokens(backend, resolution.model_alias, messages)
    prompt_tokens = int(prompt_tokens)

    def base(**kw: Any) -> LLMCallResult:
        defaults = dict(
            called=False, status="blocked_policy",
            model_alias=resolution.model_alias, model_tier=resolution.model_tier,
            model_name=resolution.model_name, override_tier=resolution.override,
            resident_no=resident.resident_no, agent_name=resident.name, turn_no=turn_no,
            audit_events=events,
        )
        defaults.update(kw)
        return LLMCallResult(**defaults)

    expected_run_type = run_type
    if trigger == "schedule" and run_type == "mission_turn":
        expected_run_type = "scheduled"
    elif trigger == "external_issue" and run_type == "mission_turn":
        expected_run_type = "issue"

    # ── DB 모드 ──────────────────────────────────────────────────────────
    if db is not None:
        if agent_row is None:
            raise ValueError("DB 모드에서는 agent_row(ai_agents 행)가 필요합니다")
        agent_id = str(agent_row.get("id") or "")
        if not agent_id:
            raise ValueError("agent_row 에 id 가 없습니다")
        before_status = agent_row.get("status")

        gate = db.check_run_allowed(agent_id, trigger)
        if not gate.get("allowed"):
            reason = str(gate.get("reason") or "blocked")
            status = blocked_run_status(reason)
            run_id = None
            try:
                row = db.insert_agent_run(
                    agent_id=agent_id, model_alias=resolution.model_alias, model_name=resolution.model_name,
                    model_tier=resolution.model_tier, reserved_cost_usd=0, status=status,
                    trigger_source=trigger, run_type=expected_run_type, task_id=task_id,
                    conversation_id=conversation_id, turn_no=turn_no,
                    metadata={"blocked_reason": reason, "mission_id": mission_id,
                              "override_tier": resolution.override, "base_model_tier": resolution.base_model_tier},
                )
                run_id = row.get("id")
            except Exception:
                run_id = None
            action = _blocked_audit_action(reason, status)
            _emit(audit, events, action, summary=f"{resident.name} 호출 차단 — {reason}",
                  actor_type="worker", actor_agent_id=agent_id,
                  entity_type="agent_runs", entity_id=run_id,
                  severity="warning", details={"reason": reason, "gate": gate, "trigger": trigger})
            if reason in ("daily_budget_exhausted", "monthly_budget_exhausted", "pacing_guard"):
                events.append("run.blocked_budget")
            return base(status=status, blocked_reason=reason, run_id=run_id,
                        detail={"gate": gate, "trigger": trigger, "db_gate": True})

        policy_snapshot = Policy(
            daily_budget_usd=Decimal("0"), monthly_budget_usd=Decimal("0"),
            max_tokens_per_call=int(gate.get("max_tokens_per_call", 8000)),
            timeout_seconds=int(gate.get("timeout_seconds", 60)),
            max_turns_per_session=int(gate.get("max_turns_per_session", 6)),
            cooldown_minutes=int(gate.get("cooldown_minutes", 30)),
            max_consecutive_errors=int(gate.get("max_consecutive_errors", 3)),
        )
        token_guard = BudgetGuard(policy_snapshot, InMemoryLedger(), call_timeout_sec=ABSOLUTE_MAX_TIMEOUT_SEC)
        alloc = token_guard.allocate_tokens(prompt_tokens, requested)
        timeout_sec = _effective_timeout_sec(policy_snapshot)
        router_timeout_sec = max(5, timeout_sec - ROUTER_TIMEOUT_MARGIN_SEC)

        def db_blocked(reason: str, status: str, detail: dict) -> LLMCallResult:
            run_id = None
            try:
                row = db.insert_agent_run(
                    agent_id=agent_id, model_alias=resolution.model_alias, model_name=resolution.model_name,
                    model_tier=resolution.model_tier, reserved_cost_usd=0, status=status,
                    trigger_source=trigger, run_type=expected_run_type, task_id=task_id,
                    conversation_id=conversation_id, turn_no=turn_no,
                    metadata={"blocked_reason": reason, "mission_id": mission_id},
                )
                run_id = row.get("id")
            except Exception:
                run_id = None
            _emit(audit, events, _blocked_audit_action(reason, status),
                  summary=f"{resident.name} 호출 차단 — {reason}", actor_type="worker",
                  actor_agent_id=agent_id, entity_type="agent_runs", entity_id=run_id,
                  severity="warning", details={"reason": reason, **detail})
            if status == "blocked_budget":
                events.append("run.blocked_budget")
            return base(status=status, blocked_reason=reason, run_id=run_id,
                        prompt_tokens=prompt_tokens, detail={"gate": gate, **detail})

        if not alloc.allowed:
            return db_blocked(alloc.reason or "token_cap", "blocked_policy",
                              {"token_allocation": alloc.detail, "prompt_tokens": prompt_tokens,
                               "requested_max_output": requested})
        reserved_usd = estimate_cost(resolution.model_alias, alloc.effective_prompt_tokens, alloc.max_output_tokens)
        daily_remaining = _dec(gate.get("daily_remaining_usd"))
        monthly_remaining = _dec(gate.get("monthly_remaining_usd"))
        pacing_remaining = _dec(gate.get("pacing_remaining_usd"))
        pacing_enabled = bool(gate.get("pacing_enabled"))
        budget_reason: str | None = None
        if monthly_remaining <= 0 or reserved_usd > monthly_remaining:
            budget_reason = "monthly_budget_exhausted"
        elif daily_remaining <= 0 or reserved_usd > daily_remaining:
            budget_reason = "daily_budget_exhausted"
        elif pacing_enabled and trigger != "president_mission" and reserved_usd > pacing_remaining:
            budget_reason = "pacing_guard"
        if budget_reason is not None:
            return db_blocked(budget_reason, blocked_run_status(budget_reason), {
                "reserved_usd": float(reserved_usd), "daily_remaining_usd": float(daily_remaining),
                "monthly_remaining_usd": float(monthly_remaining), "pacing_remaining_usd": float(pacing_remaining),
                "pacing_enabled": pacing_enabled,
            })
        if cap is not None and reserved_usd > cap:
            _emit(audit, events, "run.blocked_policy",
                  summary=f"{resident.name} 호출 차단 — max_usd_cap_exceeded (예약 ${reserved_usd} > 상한 ${cap})",
                  actor_type="worker", actor_agent_id=agent_id, entity_type="agent_runs", entity_id=None,
                  severity="warning", details={"reason": "max_usd_cap_exceeded", "reserved_usd": float(reserved_usd),
                                               "max_usd_cap": float(cap)})
            return base(status="blocked_policy", blocked_reason="max_usd_cap_exceeded",
                        reserved_usd=reserved_usd, prompt_tokens=prompt_tokens,
                        detail={"reserved_usd": float(reserved_usd), "max_usd_cap": float(cap),
                                "max_output_tokens": alloc.max_output_tokens, "gate": gate})

        run_row = db.insert_agent_run(
            agent_id=agent_id, model_alias=resolution.model_alias, model_name=resolution.model_name,
            model_tier=resolution.model_tier, reserved_cost_usd=reserved_usd, status="queued",
            trigger_source=trigger, run_type=expected_run_type, task_id=task_id,
            conversation_id=conversation_id, turn_no=turn_no,
            metadata={"mission_id": mission_id, "trigger": trigger,
                      "override_tier": resolution.override, "base_model_tier": resolution.base_model_tier,
                      "base_model_alias": resolution.base_model_alias,
                      "prompt_tokens_planned": prompt_tokens,
                      "max_output_tokens": alloc.max_output_tokens},
        )
        run_id = str(run_row["id"])
        db.mark_run_running(run_id, started_at=now)

        t0 = clock()
        try:
            resp = backend.complete(
                resolution.model_alias, messages, max_tokens=alloc.max_output_tokens,
                temperature=temp, timeout_sec=router_timeout_sec,
            )
        except LLMTimeoutError as exc:
            latency_ms = int((clock() - t0) * 1000)
            cost = estimate_cost(resolution.model_alias, prompt_tokens, 0)
            db.settle_run_failure(
                run_id, status="timeout", error_code="timeout", error_message=str(exc),
                prompt_tokens=prompt_tokens, completion_tokens=0, cost_usd=cost,
                latency_ms=latency_ms, metadata_patch={"fallback": False}, finished_at=now,
            )
            after = _agent_after(db, agent_id, agent_row)
            status_after = after.get("status")
            auto_stopped = before_status == "active" and status_after == "stopped"
            _emit(audit, events, "run.timeout", summary=f"{resident.name} 호출 타임아웃 — {timeout_sec}초",
                  actor_type="worker", actor_agent_id=agent_id, entity_type="agent_runs", entity_id=run_id,
                  severity="warning", details={"error": str(exc)[:300], "timeout_sec": timeout_sec})
            return base(called=True, status="timeout", run_id=run_id, cost_usd=cost,
                        prompt_tokens=prompt_tokens, completion_tokens=0, latency_ms=latency_ms,
                        reserved_usd=reserved_usd, error_code="timeout", error_message=str(exc)[:500],
                        auto_stopped=auto_stopped, agent_status_after=status_after,
                        consecutive_errors_after=after.get("consecutive_errors"),
                        detail={"timeout_sec": timeout_sec, "router_timeout_sec": router_timeout_sec,
                                "retryable": True})
        except LLMProviderError as exc:
            latency_ms = int((clock() - t0) * 1000)
            db.settle_run_failure(
                run_id, status="failed", error_code=exc.code or "provider_error",
                error_message=str(exc), prompt_tokens=prompt_tokens, completion_tokens=0,
                cost_usd=0, latency_ms=latency_ms,
                metadata_patch={"fallback": False, "retryable": bool(exc.retryable)}, finished_at=now,
            )
            after = _agent_after(db, agent_id, agent_row)
            status_after = after.get("status")
            auto_stopped = before_status == "active" and status_after == "stopped"
            _emit(audit, events, "run.failed", summary=f"{resident.name} 호출 실패 — {exc.code}",
                  actor_type="worker", actor_agent_id=agent_id, entity_type="agent_runs", entity_id=run_id,
                  severity="error", details={"error_code": exc.code, "error": str(exc)[:300],
                                             "retryable": bool(exc.retryable)})
            return base(called=True, status="failed", run_id=run_id, cost_usd=Decimal("0"),
                        prompt_tokens=prompt_tokens, completion_tokens=0, latency_ms=latency_ms,
                        reserved_usd=reserved_usd, error_code=exc.code or "provider_error",
                        error_message=str(exc)[:500], auto_stopped=auto_stopped,
                        agent_status_after=status_after,
                        consecutive_errors_after=after.get("consecutive_errors"),
                        detail={"retryable": bool(exc.retryable), "status_code": exc.status_code})

        latency_ms = int((clock() - t0) * 1000)
        actual_prompt = int(resp.prompt_tokens) if resp.prompt_tokens else prompt_tokens
        completion = int(resp.completion_tokens or 0)
        total_tokens = actual_prompt + completion
        cost = resp.cost_usd if resp.cost_usd is not None else estimate_cost(resolution.model_alias, actual_prompt, completion)
        max_tokens = policy_snapshot.max_tokens_per_call
        meta_patch = {
            "fallback": bool(resp.fallback_used),
            "provider_model": resp.model_name,
            "base_model_tier": resolution.base_model_tier,
            "override_tier": resolution.override,
            "actual_prompt_tokens": actual_prompt,
        }
        if total_tokens > max_tokens:
            # DB CHECK(agent_runs_token_cap_chk: prompt+completion ≤ 8000) 를 넘김 —
            # 원시 토큰 수는 metadata 에 남기고 기록 컬럼은 상한 안으로 잘라 실패로 정산한다.
            rec_prompt = min(actual_prompt, max_tokens)
            rec_completion = max(0, max_tokens - rec_prompt)
            db.settle_run_failure(
                run_id, status="failed", error_code="token_cap_breached",
                error_message=f"prompt+completion {total_tokens} > {max_tokens}",
                prompt_tokens=rec_prompt, completion_tokens=rec_completion, cost_usd=cost,
                latency_ms=latency_ms, finished_at=now,
                metadata_patch={**meta_patch, "token_cap_breached": True,
                                "raw_prompt_tokens": actual_prompt, "raw_completion_tokens": completion},
            )
            after = _agent_after(db, agent_id, agent_row)
            status_after = after.get("status")
            auto_stopped = before_status == "active" and status_after == "stopped"
            _emit(audit, events, "run.token_cap_breached",
                  summary=f"{resident.name} 응답 토큰 상한 초과 — {total_tokens} > {max_tokens}",
                  actor_type="worker", actor_agent_id=agent_id, entity_type="agent_runs", entity_id=run_id,
                  severity="critical", details={"prompt_tokens": actual_prompt, "completion_tokens": completion,
                                                "max_tokens_per_call": max_tokens})
            return base(called=True, status="failed", run_id=run_id, content=resp.content,
                        prompt_tokens=actual_prompt, completion_tokens=completion,
                        cost_usd=cost, reserved_usd=reserved_usd, latency_ms=latency_ms,
                        provider_request_id=resp.provider_request_id, fallback_used=bool(resp.fallback_used),
                        token_cap_breached=True, error_code="token_cap_breached",
                        auto_stopped=auto_stopped, agent_status_after=status_after,
                        consecutive_errors_after=after.get("consecutive_errors"),
                        detail={"max_tokens_per_call": max_tokens})

        db.settle_run_success(
            run_id, prompt_tokens=actual_prompt, completion_tokens=completion, cost_usd=cost,
            reserved_cost_usd=cost, latency_ms=latency_ms, provider_request_id=resp.provider_request_id,
            metadata_patch=meta_patch, finished_at=now,
        )
        after = _agent_after(db, agent_id, agent_row)
        _emit(audit, events, "run.succeeded", summary=f"{resident.name} 호출 성공 — {resolution.model_alias} ${cost}",
              actor_type="worker", actor_agent_id=agent_id, entity_type="agent_runs", entity_id=run_id,
              severity="info", details={"model_alias": resolution.model_alias, "model_tier": resolution.model_tier,
                                        "prompt_tokens": actual_prompt, "completion_tokens": completion,
                                        "cost_usd": float(cost), "fallback": bool(resp.fallback_used),
                                        "mission_id": mission_id, "turn_no": turn_no})
        return base(called=True, status="succeeded", run_id=run_id, content=resp.content,
                    prompt_tokens=actual_prompt, completion_tokens=completion, cost_usd=cost,
                    reserved_usd=reserved_usd, latency_ms=latency_ms,
                    provider_request_id=resp.provider_request_id, fallback_used=bool(resp.fallback_used),
                    agent_status_after=after.get("status"),
                    consecutive_errors_after=after.get("consecutive_errors"),
                    detail={"max_output_tokens": alloc.max_output_tokens,
                            "total_max_tokens": alloc.total_max_tokens,
                            "timeout_sec": timeout_sec, "router_timeout_sec": router_timeout_sec,
                            "effective_prompt_tokens": alloc.effective_prompt_tokens})

    # ── 로컬 모드 (BudgetGuard 메모리 미러) ───────────────────────────────
    if guard is None:
        raise ValueError("DB 없는 로컬 모드에서는 guard(BudgetGuard)가 필요합니다")
    state = agent_state or AgentState(
        resident.resident_no, resident.name, resident.model_alias, resident.model_tier,
        resident.max_output_tokens,
    )
    before_status = state.status
    plan = guard.prepare_call(
        state, trigger, prompt_tokens=prompt_tokens, requested_max_output=requested,
        model_alias=resolution.model_alias, model_tier=resolution.model_tier,
        turn_no=turn_no, now=now,
    )
    if not plan.allowed:
        reason = plan.reason or "blocked"
        status = plan.blocked_run_status or "blocked_policy"
        if reason in ("daily_budget_exhausted", "monthly_budget_exhausted"):
            guard.on_budget_blocked(reason)
        action = _blocked_audit_action(reason, status)
        _emit(audit, events, action, summary=f"{resident.name} 호출 차단 — {reason}",
              actor_type="worker", actor_agent_id=state.resident_no, entity_type=None, entity_id=None,
              severity="warning", details={"reason": reason, "trigger": trigger, "turn_no": turn_no})
        if reason in ("daily_budget_exhausted", "monthly_budget_exhausted", "pacing_guard"):
            events.append("run.blocked_budget")
        return base(status=status, blocked_reason=reason, reserved_usd=plan.reserved_usd,
                    prompt_tokens=plan.prompt_tokens, detail={"plan_detail": plan.detail,
                                                              "gate": "local_guard"})
    if cap is not None and plan.reserved_usd > cap:
        _emit(audit, events, "run.blocked_policy",
              summary=f"{resident.name} 호출 차단 — max_usd_cap_exceeded (예약 ${plan.reserved_usd} > 상한 ${cap})",
              actor_type="worker", entity_type=None, entity_id=None, severity="warning",
              details={"reason": "max_usd_cap_exceeded", "reserved_usd": float(plan.reserved_usd),
                       "max_usd_cap": float(cap)})
        return base(status="blocked_policy", blocked_reason="max_usd_cap_exceeded",
                    reserved_usd=plan.reserved_usd, prompt_tokens=prompt_tokens,
                    detail={"reserved_usd": float(plan.reserved_usd), "max_usd_cap": float(cap),
                            "max_output_tokens": plan.max_output_tokens})

    run_id = guard.reserve(plan, now=now)
    t0 = clock()
    try:
        resp = backend.complete(
            plan.model_alias, messages, max_tokens=plan.max_output_tokens,
            temperature=temp, timeout_sec=plan.router_timeout_sec,
        )
    except LLMTimeoutError as exc:
        latency_ms = int((clock() - t0) * 1000)
        fs = guard.settle_failure(state, plan, run_id=run_id, status="timeout", error_code="timeout", now=now)
        _emit(audit, events, "run.timeout", summary=f"{resident.name} 호출 타임아웃 — {plan.timeout_sec}초",
              actor_type="worker", entity_type=None, entity_id=str(run_id), severity="warning",
              details={"error": str(exc)[:300], "timeout_sec": plan.timeout_sec, "local_mode": True})
        return base(called=True, status="timeout", run_id=str(run_id), cost_usd=fs.cost_usd,
                    prompt_tokens=plan.prompt_tokens, completion_tokens=0, latency_ms=latency_ms,
                    reserved_usd=plan.reserved_usd, error_code="timeout", error_message=str(exc)[:500],
                    auto_stopped=fs.auto_stopped, agent_status_after=fs.agent_status,
                    consecutive_errors_after=fs.consecutive_errors,
                    detail={"timeout_sec": plan.timeout_sec, "router_timeout_sec": plan.router_timeout_sec,
                            "retryable": True, "local_mode": True})
    except LLMProviderError as exc:
        latency_ms = int((clock() - t0) * 1000)
        fs = guard.settle_failure(state, plan, run_id=run_id, status="failed", error_code=exc.code, now=now)
        _emit(audit, events, "run.failed", summary=f"{resident.name} 호출 실패 — {exc.code}",
              actor_type="worker", entity_type=None, entity_id=str(run_id), severity="error",
              details={"error_code": exc.code, "error": str(exc)[:300],
                       "retryable": bool(exc.retryable), "local_mode": True})
        return base(called=True, status="failed", run_id=str(run_id), cost_usd=fs.cost_usd,
                    prompt_tokens=plan.prompt_tokens, completion_tokens=0, latency_ms=latency_ms,
                    reserved_usd=plan.reserved_usd, error_code=exc.code or "provider_error",
                    error_message=str(exc)[:500], auto_stopped=fs.auto_stopped,
                    agent_status_after=fs.agent_status, consecutive_errors_after=fs.consecutive_errors,
                    detail={"retryable": bool(exc.retryable), "local_mode": True})

    latency_ms = int((clock() - t0) * 1000)
    completion = int(resp.completion_tokens or 0)
    max_tokens = guard.policy.max_tokens_per_call
    if plan.prompt_tokens + completion > max_tokens:
        cost = estimate_cost(plan.model_alias, plan.prompt_tokens, completion)
        fs = guard.settle_failure(state, plan, run_id=run_id, status="failed",
                                  error_code="token_cap_breached", cost_usd=cost, now=now)
        _emit(audit, events, "run.token_cap_breached",
              summary=f"{resident.name} 응답 토큰 상한 초과 — {plan.prompt_tokens + completion} > {max_tokens}",
              actor_type="worker", entity_type=None, entity_id=str(run_id), severity="critical",
              details={"prompt_tokens": plan.prompt_tokens, "completion_tokens": completion,
                       "max_tokens_per_call": max_tokens, "local_mode": True})
        return base(called=True, status="failed", run_id=str(run_id), content=resp.content,
                    prompt_tokens=plan.prompt_tokens, completion_tokens=completion, cost_usd=cost,
                    reserved_usd=plan.reserved_usd, latency_ms=latency_ms,
                    provider_request_id=resp.provider_request_id, fallback_used=bool(resp.fallback_used),
                    token_cap_breached=True, error_code="token_cap_breached",
                    auto_stopped=fs.auto_stopped, agent_status_after=fs.agent_status,
                    consecutive_errors_after=fs.consecutive_errors,
                    detail={"max_tokens_per_call": max_tokens, "local_mode": True})

    settlement = guard.settle_success(state, plan, run_id=run_id, completion_tokens=completion, now=now)
    _emit(audit, events, "run.succeeded",
          summary=f"{resident.name} 호출 성공 — {plan.model_alias} ${settlement.cost_usd}",
          actor_type="worker", entity_type=None, entity_id=str(run_id), severity="info",
          details={"model_alias": plan.model_alias, "model_tier": plan.model_tier,
                   "prompt_tokens": plan.prompt_tokens, "completion_tokens": completion,
                   "cost_usd": float(settlement.cost_usd), "override_tier": plan.override_tier,
                   "turn_no": turn_no, "local_mode": True})
    return base(called=True, status="succeeded", run_id=str(run_id), content=resp.content,
                prompt_tokens=plan.prompt_tokens, completion_tokens=completion, cost_usd=settlement.cost_usd,
                reserved_usd=plan.reserved_usd, latency_ms=latency_ms,
                provider_request_id=resp.provider_request_id, fallback_used=bool(resp.fallback_used),
                agent_status_after=state.status,
                consecutive_errors_after=state.consecutive_errors,
                detail={"max_output_tokens": plan.max_output_tokens, "total_max_tokens": plan.total_max_tokens,
                        "timeout_sec": plan.timeout_sec, "router_timeout_sec": plan.router_timeout_sec,
                        "effective_prompt_tokens": plan.effective_prompt_tokens, "local_mode": True})
