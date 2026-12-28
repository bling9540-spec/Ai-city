"""AI CITY Phase 1 — 예산·토큰·턴·쿨다운·오류·Kill Switch 가드 (로컬 뼈대).

기준 문서: docs/ai-city-phase1/01-architecture.md §3(호출 흐름), §4(비용), §5(안전장치)
           docs/ai-city-phase1/02-schema.sql  (fn_check_run_allowed / v_budget_status / CHECK 제약)

이 모듈은 DB·LLM에 연결하지 않는다. DB의 `system_policies` · `agent_runs` 원장 · `fn_check_run_allowed`
판정을 메모리에서 그대로 미러링해, 실제 호출 전 게이트를 지금 검증할 수 있게 한다.
DB 연동 단계에서 `BudgetGuard` 의 각 check_* 는 `fn_check_run_allowed` RPC 결과와 같은 의미를 갖는다.

호출 1건의 순서 (guarded_llm_call 의사코드와 동일)
  1. 트리거 화이트리스트      TRIGGERS = {schedule, external_issue, president_mission}
  2. 정책 스위치              kill_switch / external_issue_enabled / schedule_enabled / autonomy_paused
  3. 주민 상태·연속 오류      status == active, consecutive_errors < max_consecutive_errors
  4. 쿨다운(자율 호출만)      cooldown_until > now → blocked_cooldown (대통령 미션은 턴 상한으로 제어)
  5. 토큰 상한 분배           입력(+10% 마진) + 출력 ≤ max_tokens_per_call(8,000)
  6. 예산 게이트              일/월 하드 상한(예약액 포함) · 자율 트리거는 월 균등 페이싱 소프트 가드
  7. 예약(reserve) → 정산(settle)  · 실패 3회 → 자동 정지(circuit breaker) · 성공 시 쿨다운 30분 설정
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable
from zoneinfo import ZoneInfo

from .config import Settings

KST = ZoneInfo("Asia/Seoul")

# ── 절대 상한 (DB CHECK 와 동일 값) ──
TRIGGERS = frozenset({"schedule", "external_issue", "president_mission"})
ABSOLUTE_MAX_TOKENS_PER_CALL = 8000
ABSOLUTE_MAX_TURNS_PER_SESSION = 6
ABSOLUTE_MAX_TIMEOUT_SEC = 60          # 워커 asyncio.wait_for 상한 (CALL_TIMEOUT_SEC 기본 60)
ROUTER_TIMEOUT_MARGIN_SEC = 5          # LiteLLM Router timeout = 60 - 5 = 55s
MIN_OUTPUT_TOKENS = 200
PROMPT_TOKEN_SAFETY_MARGIN = Decimal("1.10")  # 입력 토큰 +10% 안전 마진
PLAN_USD_PER_MISSION = Decimal("0.12")         # v1.1 계획 단가

# agent_runs.status 중 예산 집계에서 제외하는 상태 (v_budget_status 와 동일)
LEDGER_EXCLUDED_STATUSES = frozenset(
    {"blocked_budget", "blocked_policy", "blocked_cooldown", "blocked_loop", "cancelled"}
)
LEDGER_ACTIVE_RESERVATION_STATUSES = frozenset({"queued", "running"})

USD_QUANT = Decimal("0.000001")


class PolicyViolation(Exception):
    """허용되지 않은 호출 경로·트리거 시도."""


class TokenCapBreached(RuntimeError):
    """응답 후 입력+출력이 8,000 토큰을 넘어 DB CHECK 에 걸릴 상황 (critical 감사 대상)."""


# ────────────────────────────────────────────────────────────────────────
# 모델 단가표 (문서 01-architecture §4.1 · 2026-12-26 기준, USD / 1M tokens)
# ────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ModelPricing:
    alias: str
    model_name: str
    input_usd_per_1m: Decimal
    output_usd_per_1m: Decimal


PRICING: dict[str, ModelPricing] = {
    "agent-light": ModelPricing(
        alias="agent-light",
        model_name="gemini/gemini-2.5-flash-lite",
        input_usd_per_1m=Decimal("0.10"),
        output_usd_per_1m=Decimal("0.40"),
    ),
    "agent-reasoning": ModelPricing(
        alias="agent-reasoning",
        model_name="anthropic/claude-sonnet-4-6",
        input_usd_per_1m=Decimal("3.00"),
        output_usd_per_1m=Decimal("15.00"),
    ),
}

# 폴백 단가(피크 기준, 참고용 — 비용 계획은 주력 모델 기준)
FALLBACK_PRICING: dict[str, ModelPricing] = {
    "agent-light": ModelPricing(
        alias="agent-light",
        model_name="deepseek/deepseek-flash",
        input_usd_per_1m=Decimal("0.30"),
        output_usd_per_1m=Decimal("1.20"),
    ),
    "agent-reasoning": ModelPricing(
        alias="agent-reasoning",
        model_name="deepseek/deepseek-v4-pro",
        input_usd_per_1m=Decimal("1.32"),
        output_usd_per_1m=Decimal("3.96"),
    ),
}

ALIAS_TIER = {
    "agent-light": "light",
    "agent-reasoning": "reasoning",
}


def estimate_cost(model_alias: str, prompt_tokens: int, completion_tokens: int) -> Decimal:
    """호출 1건 비용 추정 (USD, 소수 6자리 반올림). 단가표에 없는 별칭이면 ValueError."""
    if prompt_tokens < 0 or completion_tokens < 0:
        raise ValueError("토큰 수는 0 이상이어야 합니다")
    pricing = PRICING.get(model_alias)
    if pricing is None:
        raise ValueError(f"단가표에 없는 model_alias: {model_alias!r}")
    cost = (
        Decimal(prompt_tokens) * pricing.input_usd_per_1m
        + Decimal(completion_tokens) * pricing.output_usd_per_1m
    ) / Decimal(1_000_000)
    return cost.quantize(USD_QUANT, rounding=ROUND_HALF_UP)


def effective_prompt_tokens(prompt_tokens: int) -> int:
    """입력 토큰 +10% 안전 마진 (올림)."""
    if prompt_tokens <= 0:
        return 0
    return int(math.ceil(Decimal(prompt_tokens) * PROMPT_TOKEN_SAFETY_MARGIN))


# ────────────────────────────────────────────────────────────────────────
# KST 시간 경계 (v_budget_status 와 동일: 일/월 경계는 Asia/Seoul)
# ────────────────────────────────────────────────────────────────────────

def kst_day_start(now: datetime) -> datetime:
    local = now.astimezone(KST)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def kst_month_start(now: datetime) -> datetime:
    local = now.astimezone(KST)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def days_left_in_month_kst(now: datetime) -> int:
    """남은 일수(올림, 최소 1) — fn_check_run_allowed 의 days_left 와 같은 식."""
    local = now.astimezone(KST)
    if local.month == 12:
        next_month = local.replace(year=local.year + 1, month=1, day=1,
                                   hour=0, minute=0, second=0, microsecond=0)
    else:
        next_month = local.replace(month=local.month + 1, day=1,
                                   hour=0, minute=0, second=0, microsecond=0)
    seconds = (next_month - local).total_seconds()
    return max(1, math.ceil(seconds / 86400.0))


def blocked_run_status(reason: str | None) -> str:
    """가드 차단 사유 → agent_runs.status (DB CHECK 값)."""
    if reason in ("daily_budget_exhausted", "monthly_budget_exhausted", "pacing_guard"):
        return "blocked_budget"
    if reason == "cooldown":
        return "blocked_cooldown"
    if reason in ("turn_cap",):
        return "blocked_loop"
    return "blocked_policy"


# ────────────────────────────────────────────────────────────────────────
# 정책 · 주민 상태 · 원장
# ────────────────────────────────────────────────────────────────────────

@dataclass
class Policy:
    """system_policies (id=1) 로컬 미러. validate() 는 DB CHECK 와 같은 범위."""
    daily_budget_usd: Decimal = Decimal("1.00")
    monthly_budget_usd: Decimal = Decimal("20.00")
    max_tokens_per_call: int = 8000
    timeout_seconds: int = 60
    max_turns_per_session: int = 6
    cooldown_minutes: int = 30
    max_consecutive_errors: int = 3
    kill_switch_active: bool = False
    autonomy_paused: bool = False
    budget_pacing_enabled: bool = True
    external_issue_enabled: bool = False
    schedule_enabled: bool = True
    search_enabled: bool = True
    search_daily_query_limit: int = 12

    def __post_init__(self) -> None:
        self.daily_budget_usd = Decimal(self.daily_budget_usd)
        self.monthly_budget_usd = Decimal(self.monthly_budget_usd)
        self.validate()

    def validate(self) -> None:
        if self.daily_budget_usd < 0:
            raise ValueError("daily_budget_usd must be >= 0")
        if self.monthly_budget_usd < 0:
            raise ValueError("monthly_budget_usd must be >= 0")
        if not (500 <= self.max_tokens_per_call <= 8000):
            raise ValueError("max_tokens_per_call must be 500..8000 (DB CHECK)")
        if not (5 <= self.timeout_seconds <= 120):
            raise ValueError("timeout_seconds must be 5..120 (DB CHECK)")
        if not (1 <= self.max_turns_per_session <= ABSOLUTE_MAX_TURNS_PER_SESSION):
            raise ValueError("max_turns_per_session must be 1..6 (DB CHECK)")
        if self.cooldown_minutes < 0:
            raise ValueError("cooldown_minutes must be >= 0")
        if not (1 <= self.max_consecutive_errors <= 10):
            raise ValueError("max_consecutive_errors must be 1..10 (DB CHECK)")
        if self.search_daily_query_limit < 0:
            raise ValueError("search_daily_query_limit must be >= 0")

    @classmethod
    def from_settings(cls, settings: Settings, *, kill_switch_active: bool = False) -> "Policy":
        return cls(
            daily_budget_usd=settings.daily_budget_usd,
            monthly_budget_usd=settings.monthly_budget_usd,
            max_tokens_per_call=settings.max_tokens_per_call,
            timeout_seconds=settings.call_timeout_sec,
            max_turns_per_session=settings.max_mission_turns,
            cooldown_minutes=settings.resident_cooldown_min,
            max_consecutive_errors=settings.max_consecutive_errors,
            kill_switch_active=kill_switch_active,
        )

    def to_dict(self) -> dict:
        return {
            "daily_budget_usd": float(self.daily_budget_usd),
            "monthly_budget_usd": float(self.monthly_budget_usd),
            "max_tokens_per_call": self.max_tokens_per_call,
            "timeout_seconds": self.timeout_seconds,
            "max_turns_per_session": self.max_turns_per_session,
            "cooldown_minutes": self.cooldown_minutes,
            "max_consecutive_errors": self.max_consecutive_errors,
            "kill_switch_active": self.kill_switch_active,
            "autonomy_paused": self.autonomy_paused,
            "budget_pacing_enabled": self.budget_pacing_enabled,
            "external_issue_enabled": self.external_issue_enabled,
            "schedule_enabled": self.schedule_enabled,
            "search_enabled": self.search_enabled,
            "search_daily_query_limit": self.search_daily_query_limit,
        }


@dataclass
class AgentState:
    """ai_agents 행의 실행 관련 필드 + 실행 시점 모델(턴 override 반영 값) 로컬 미러."""
    resident_no: str
    name: str
    model_alias: str
    model_tier: str
    max_output_tokens: int
    status: str = "active"
    consecutive_errors: int = 0
    cooldown_until: datetime | None = None
    last_run_at: datetime | None = None


@dataclass
class LedgerEntry:
    run_id: int
    at: datetime                 # aware datetime (UTC 저장)
    agent: str | None
    status: str                  # queued / running / succeeded / failed / timeout / killed / ...
    amount_usd: Decimal          # queued·running 이면 예약액, 정산 후엔 실제 비용
    meta: dict = field(default_factory=dict)


class InMemoryLedger:
    """agent_runs 원장 로컬 미러. 예약(queued) → 정산(succeeded/failed/timeout) 흐름을 그대로 흉내낸다."""

    def __init__(self, entries: Iterable[LedgerEntry] | None = None) -> None:
        self._entries: list[LedgerEntry] = list(entries or [])
        self._next_id = 1 + max((e.run_id for e in self._entries), default=0)

    # ── 테스트/시뮬레이션용 기존 지출 주입 ──
    @classmethod
    def with_opening_balances(
        cls,
        *,
        now: datetime,
        today_spent_usd: Decimal = Decimal("0"),
        month_spent_usd: Decimal = Decimal("0"),
    ) -> "InMemoryLedger":
        """오늘·이번 달 이미 누적된 지출을 원장 항목으로 넣어 둔 원장을 만든다.
        (month_spent_usd 는 오늘 지출을 포함한 이번 달 누적이다.)"""
        today_spent_usd = Decimal(today_spent_usd)
        month_spent_usd = Decimal(month_spent_usd)
        if today_spent_usd < 0 or month_spent_usd < 0:
            raise ValueError("지출 금액은 0 이상이어야 합니다")
        if month_spent_usd < today_spent_usd:
            raise ValueError("month_spent_usd 는 today_spent_usd 를 포함하므로 더 작을 수 없습니다")
        ledger = cls()
        earlier = month_spent_usd - today_spent_usd
        if earlier > 0:
            day_start = kst_day_start(now).astimezone(timezone.utc)
            month_start = kst_month_start(now).astimezone(timezone.utc)
            now_utc = now.astimezone(timezone.utc)
            if month_start >= day_start:
                # 매월 1일에는 '오늘 이전의 이번 달 지출' 구간이 없다
                raise ValueError(
                    "월초(KST 1일)에는 today_spent_usd 와 month_spent_usd 를 분리할 수 없습니다 — "
                    "today_spent_usd=month_spent_usd 로 넣으세요"
                )
            at_earlier = max(month_start, min(now_utc - timedelta(days=1), day_start - timedelta(seconds=1)))
            ledger._entries.append(
                LedgerEntry(run_id=ledger._alloc_id(), at=at_earlier, agent=None,
                            status="succeeded", amount_usd=earlier, meta={"opening": True})
            )
        if today_spent_usd > 0:
            ledger._entries.append(
                LedgerEntry(run_id=ledger._alloc_id(), at=now.astimezone(timezone.utc), agent=None,
                            status="succeeded", amount_usd=today_spent_usd, meta={"opening": True})
            )
        return ledger

    def _alloc_id(self) -> int:
        rid = self._next_id
        self._next_id += 1
        return rid

    # ── 예약·정산 ──
    def reserve(self, at: datetime, reserved_usd: Decimal, agent: str | None = None, meta: dict | None = None) -> int:
        entry = LedgerEntry(
            run_id=self._alloc_id(), at=at.astimezone(timezone.utc), agent=agent,
            status="queued", amount_usd=Decimal(reserved_usd), meta=dict(meta or {}),
        )
        self._entries.append(entry)
        return entry.run_id

    def mark_running(self, run_id: int) -> None:
        self._entry(run_id).status = "running"

    def settle(self, run_id: int, amount_usd: Decimal, status: str, at: datetime | None = None) -> None:
        entry = self._entry(run_id)
        entry.amount_usd = Decimal(amount_usd)
        entry.status = status
        if at is not None:
            entry.at = at.astimezone(timezone.utc)

    def _entry(self, run_id: int) -> LedgerEntry:
        for e in self._entries:
            if e.run_id == run_id:
                return e
        raise KeyError(f"run_id not found: {run_id}")

    # ── 집계 (v_budget_status 와 같은 규칙) ──
    def today_spend(self, now: datetime) -> Decimal:
        start = kst_day_start(now).astimezone(timezone.utc)
        return self._sum(e for e in self._entries
                         if e.status not in LEDGER_EXCLUDED_STATUSES and e.at >= start)

    def month_spend(self, now: datetime) -> Decimal:
        start = kst_month_start(now).astimezone(timezone.utc)
        return self._sum(e for e in self._entries
                         if e.status not in LEDGER_EXCLUDED_STATUSES and e.at >= start)

    def today_run_count(self, now: datetime) -> int:
        start = kst_day_start(now).astimezone(timezone.utc)
        return sum(1 for e in self._entries
                   if e.status not in LEDGER_EXCLUDED_STATUSES and e.at >= start)

    @staticmethod
    def _sum(entries: Iterable[LedgerEntry]) -> Decimal:
        total = Decimal("0")
        for e in entries:
            total += e.amount_usd
        return total

    def entries(self) -> list[LedgerEntry]:
        return list(self._entries)


# ────────────────────────────────────────────────────────────────────────
# 판정 결과
# ────────────────────────────────────────────────────────────────────────

@dataclass
class GuardDecision:
    allowed: bool
    reason: str | None = None
    detail: dict = field(default_factory=dict)


@dataclass
class TokenAllocation:
    allowed: bool
    reason: str | None = None
    prompt_tokens: int = 0
    effective_prompt_tokens: int = 0
    max_output_tokens: int = 0
    total_max_tokens: int = 0
    needs_compaction: bool = False
    detail: dict = field(default_factory=dict)


@dataclass
class CallPlan:
    allowed: bool
    reason: str | None = None
    detail: dict = field(default_factory=dict)
    trigger: str | None = None
    turn_no: int | None = None
    resident_no: str | None = None
    agent_name: str | None = None
    model_alias: str | None = None
    model_tier: str | None = None
    model_name: str | None = None
    override_tier: bool = False
    base_model_alias: str | None = None
    base_model_tier: str | None = None
    prompt_tokens: int = 0
    effective_prompt_tokens: int = 0
    max_output_tokens: int = 0
    total_max_tokens: int = 0
    reserved_usd: Decimal = Decimal("0")
    typical_completion_tokens: int | None = None
    typical_usd: Decimal | None = None
    timeout_sec: int = 60
    router_timeout_sec: int = 55
    blocked_run_status: str | None = None


@dataclass
class RunSettlement:
    run_id: int
    status: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    model_alias: str
    model_tier: str
    override_tier: bool
    cooldown_until: datetime | None
    token_cap_breached: bool = False


@dataclass
class FailureSettlement:
    run_id: int
    status: str
    error_code: str | None
    cost_usd: Decimal
    consecutive_errors: int
    auto_stopped: bool
    agent_status: str


# ────────────────────────────────────────────────────────────────────────
# 가드 본체
# ────────────────────────────────────────────────────────────────────────

class BudgetGuard:
    def __init__(
        self,
        policy: Policy,
        ledger: InMemoryLedger | None = None,
        *,
        call_timeout_sec: int = ABSOLUTE_MAX_TIMEOUT_SEC,
    ) -> None:
        if not (5 <= call_timeout_sec <= 120):
            raise ValueError("call_timeout_sec must be 5..120")
        self.policy = policy
        self.ledger = ledger or InMemoryLedger()
        self.call_timeout_sec = call_timeout_sec

    # ── 1. 트리거 화이트리스트 ──
    @staticmethod
    def check_trigger(trigger: str) -> None:
        if trigger not in TRIGGERS:
            raise PolicyViolation(
                f"trigger_not_allowed: {trigger!r} — LLM 호출은 {sorted(TRIGGERS)} 3가지 트리거로만"
            )

    # ── 2. 정책 스위치 (Kill Switch · 자율 일시정지 · 트리거 ON/OFF) ──
    def check_policy_switches(self, trigger: str) -> GuardDecision:
        self.check_trigger(trigger)
        p = self.policy
        if p.kill_switch_active:
            return GuardDecision(False, "kill_switch", {"severity": "critical"})
        if trigger == "external_issue" and not p.external_issue_enabled:
            return GuardDecision(False, "external_issue_disabled")
        if trigger == "schedule" and not p.schedule_enabled:
            return GuardDecision(False, "schedule_disabled")
        if p.autonomy_paused and trigger != "president_mission":
            return GuardDecision(False, "autonomy_paused")
        return GuardDecision(True)

    # ── 3. 주민 상태 · 연속 오류 ──
    def check_agent(self, agent: AgentState) -> GuardDecision:
        p = self.policy
        if agent.status != "active":
            return GuardDecision(False, f"agent_{agent.status}",
                                 {"agent_status": agent.status,
                                  "consecutive_errors": agent.consecutive_errors})
        if agent.consecutive_errors >= p.max_consecutive_errors:
            return GuardDecision(False, "consecutive_errors",
                                 {"consecutive_errors": agent.consecutive_errors,
                                  "max_consecutive_errors": p.max_consecutive_errors})
        return GuardDecision(True)

    # ── 4. 쿨다운 (자율 호출에만 적용) ──
    def check_cooldown(self, agent: AgentState, trigger: str, now: datetime) -> GuardDecision:
        self.check_trigger(trigger)
        if trigger == "president_mission":
            # 대통령 미션 세션 내부 턴은 쿨다운 대신 턴 상한(≤6)으로 제어
            return GuardDecision(True, detail={"cooldown_exempt": "president_mission"})
        if agent.cooldown_until is not None and agent.cooldown_until > now:
            remaining = (agent.cooldown_until - now).total_seconds()
            return GuardDecision(False, "cooldown",
                                 {"cooldown_until": agent.cooldown_until.isoformat(),
                                  "remaining_sec": int(math.ceil(remaining))})
        return GuardDecision(True)

    # ── 5. 턴 상한 (≤ 6) ──
    def check_turn(self, turn_count: int, max_turns: int | None = None, next_turn_no: int | None = None) -> GuardDecision:
        cap = min(
            max_turns if max_turns is not None else self.policy.max_turns_per_session,
            self.policy.max_turns_per_session,
            ABSOLUTE_MAX_TURNS_PER_SESSION,
        )
        if turn_count >= cap:
            return GuardDecision(False, "turn_cap",
                                 {"turn_count": turn_count, "max_turns": cap})
        if next_turn_no is not None and next_turn_no > cap:
            return GuardDecision(False, "turn_cap",
                                 {"next_turn_no": next_turn_no, "max_turns": cap})
        return GuardDecision(True, detail={"turn_count": turn_count, "max_turns": cap})

    # ── 6. 토큰 상한 분배 (입력 +10% 마진 + 출력 ≤ 8,000) ──
    def allocate_tokens(self, prompt_tokens: int, requested_max_output: int) -> TokenAllocation:
        p = self.policy
        if prompt_tokens < 0:
            raise ValueError("prompt_tokens must be >= 0")
        if requested_max_output < 0:
            raise ValueError("requested_max_output must be >= 0")
        eff_prompt = effective_prompt_tokens(prompt_tokens)
        remaining = p.max_tokens_per_call - eff_prompt
        if remaining < MIN_OUTPUT_TOKENS:
            # 입력이 너무 길다 → 컨텍스트 압축(compaction) 후 재시도해야 함
            return TokenAllocation(
                allowed=False, reason="token_cap", prompt_tokens=prompt_tokens,
                effective_prompt_tokens=eff_prompt, max_output_tokens=0,
                total_max_tokens=eff_prompt, needs_compaction=True,
                detail={"max_tokens_per_call": p.max_tokens_per_call,
                        "remaining_for_output": remaining,
                        "min_output_tokens": MIN_OUTPUT_TOKENS},
            )
        max_output = min(requested_max_output, remaining, ABSOLUTE_MAX_TOKENS_PER_CALL)
        if max_output < MIN_OUTPUT_TOKENS:
            return TokenAllocation(
                allowed=False, reason="token_cap", prompt_tokens=prompt_tokens,
                effective_prompt_tokens=eff_prompt, max_output_tokens=max_output,
                total_max_tokens=eff_prompt + max(0, max_output), needs_compaction=True,
                detail={"requested_max_output": requested_max_output,
                        "clamped_max_output": max_output,
                        "min_output_tokens": MIN_OUTPUT_TOKENS},
            )
        return TokenAllocation(
            allowed=True,
            prompt_tokens=prompt_tokens,
            effective_prompt_tokens=eff_prompt,
            max_output_tokens=max_output,
            total_max_tokens=eff_prompt + max_output,
            detail={"requested_max_output": requested_max_output,
                    "clamped": max_output < requested_max_output},
        )

    # ── 7. 예산 게이트 (일/월 하드 상한 + 자율 트리거 페이싱 소프트 가드) ──
    def check_budget(self, trigger: str, reserve_usd: Decimal, now: datetime) -> GuardDecision:
        self.check_trigger(trigger)
        p = self.policy
        reserve_usd = Decimal(reserve_usd)
        today_spend = self.ledger.today_spend(now)
        month_spend = self.ledger.month_spend(now)
        daily_remaining = p.daily_budget_usd - today_spend
        monthly_remaining = p.monthly_budget_usd - month_spend
        days_left = days_left_in_month_kst(now)
        pacing_remaining = (monthly_remaining / Decimal(days_left)).quantize(USD_QUANT, rounding=ROUND_HALF_UP)

        base_detail = {
            "today_spend_usd": float(today_spend),
            "month_spend_usd": float(month_spend),
            "daily_remaining_usd": float(daily_remaining),
            "monthly_remaining_usd": float(monthly_remaining),
            "reserve_usd": float(reserve_usd),
            "pacing_remaining_usd": float(pacing_remaining),
            "days_left_in_month_kst": days_left,
        }
        if monthly_remaining <= 0:
            return GuardDecision(False, "monthly_budget_exhausted", base_detail)
        if daily_remaining <= 0:
            return GuardDecision(False, "daily_budget_exhausted", base_detail)
        # 예약(최악 비용)까지 포함해 하드 상한을 넘으면 차단
        if reserve_usd > monthly_remaining:
            return GuardDecision(False, "monthly_budget_exhausted", base_detail)
        if reserve_usd > daily_remaining:
            return GuardDecision(False, "daily_budget_exhausted", base_detail)
        # 자율 트리거는 월 균등 페이싱 소프트 가드 (대통령 미션은 하드 상한까지 허용)
        if p.budget_pacing_enabled and trigger != "president_mission" and reserve_usd > pacing_remaining:
            return GuardDecision(False, "pacing_guard", base_detail)
        return GuardDecision(True, detail=base_detail)

    def on_budget_blocked(self, reason: str) -> None:
        """일/월 상한 도달 시 자율 실행 일시정지 (01-architecture §4.5 4단계)."""
        if reason in ("daily_budget_exhausted", "monthly_budget_exhausted"):
            self.policy.autonomy_paused = True

    # ── 통합: 호출 직전 게이트 ──
    def prepare_call(
        self,
        agent: AgentState,
        trigger: str,
        *,
        prompt_tokens: int,
        requested_max_output: int,
        model_alias: str | None = None,
        model_tier: str | None = None,
        turn_no: int | None = None,
        typical_completion_tokens: int | None = None,
        now: datetime | None = None,
    ) -> CallPlan:
        """호출 1건의 모든 게이트를 순서대로 판정한다. 허용되면 reserve() → 호출 → settle_*() 로 이어진다."""
        now = now or datetime.now(timezone.utc)
        self.check_trigger(trigger)  # 허용되지 않은 트리거는 예외
        use_alias = model_alias or agent.model_alias
        use_tier = model_tier or agent.model_tier
        override = (use_alias != agent.model_alias) or (use_tier != agent.model_tier)
        pricing = PRICING.get(use_alias)
        timeout_sec = min(self.policy.timeout_seconds, self.call_timeout_sec, ABSOLUTE_MAX_TIMEOUT_SEC)
        router_timeout_sec = max(5, timeout_sec - ROUTER_TIMEOUT_MARGIN_SEC)

        common = dict(
            trigger=trigger, turn_no=turn_no, resident_no=agent.resident_no, agent_name=agent.name,
            model_alias=use_alias, model_tier=use_tier,
            model_name=pricing.model_name if pricing else None,
            override_tier=override, base_model_alias=agent.model_alias, base_model_tier=agent.model_tier,
            prompt_tokens=prompt_tokens, timeout_sec=timeout_sec, router_timeout_sec=router_timeout_sec,
        )

        def blocked(decision: GuardDecision) -> CallPlan:
            detail = dict(decision.detail)
            detail.update({"auto_pause_on_budget": blocked_run_status(decision.reason) == "blocked_budget"})
            return CallPlan(allowed=False, reason=decision.reason, detail=detail,
                            blocked_run_status=blocked_run_status(decision.reason), **common)

        if pricing is None:
            return blocked(GuardDecision(False, "unknown_model_alias", {"model_alias": use_alias}))
        if ALIAS_TIER.get(use_alias) != use_tier:
            return blocked(GuardDecision(False, "model_alias_tier_mismatch",
                                         {"model_alias": use_alias, "model_tier": use_tier}))

        # 2~4. 정책 스위치 → 주민 상태·오류 → 쿨다운
        for decision in (
            self.check_policy_switches(trigger),
            self.check_agent(agent),
            self.check_cooldown(agent, trigger, now),
        ):
            if not decision.allowed:
                return blocked(decision)

        # 5. 토큰 상한 분배
        alloc = self.allocate_tokens(prompt_tokens, requested_max_output)
        if not alloc.allowed:
            return blocked(GuardDecision(False, alloc.reason or "token_cap", alloc.detail))

        # 6. 예약 비용(최악: 입력 마진 + 허용 출력 상한) → 예산 게이트
        reserved_usd = estimate_cost(use_alias, alloc.effective_prompt_tokens, alloc.max_output_tokens)
        decision = self.check_budget(trigger, reserved_usd, now)
        if not decision.allowed:
            return blocked(decision)

        typical_usd = None
        if typical_completion_tokens is not None:
            typical_usd = estimate_cost(use_alias, prompt_tokens, typical_completion_tokens)

        detail = dict(decision.detail)
        detail.update({
            "max_tokens_per_call": self.policy.max_tokens_per_call,
            "requested_max_output": requested_max_output,
            "clamped_max_output": alloc.max_output_tokens,
            "prompt_safety_margin": float(PROMPT_TOKEN_SAFETY_MARGIN),
            "override_tier": override,
            "base_model_tier": agent.model_tier,
            "base_model_alias": agent.model_alias,
        })
        return CallPlan(
            allowed=True, detail=detail, reserved_usd=reserved_usd,
            typical_completion_tokens=typical_completion_tokens, typical_usd=typical_usd,
            effective_prompt_tokens=alloc.effective_prompt_tokens,
            max_output_tokens=alloc.max_output_tokens,
            total_max_tokens=alloc.total_max_tokens,
            **common,
        )

    # ── 예약 → 정산 ──
    def reserve(self, plan: CallPlan, now: datetime | None = None) -> int:
        if not plan.allowed:
            raise PolicyViolation(f"차단된 호출은 예약할 수 없습니다: {plan.reason}")
        now = now or datetime.now(timezone.utc)
        meta = {
            "trigger": plan.trigger, "turn_no": plan.turn_no,
            "model_alias": plan.model_alias, "model_tier": plan.model_tier,
            "override_tier": plan.override_tier, "base_model_tier": plan.base_model_tier,
        }
        return self.ledger.reserve(now, plan.reserved_usd, agent=plan.resident_no, meta=meta)

    def settle_success(
        self,
        agent: AgentState,
        plan: CallPlan,
        *,
        run_id: int,
        completion_tokens: int,
        now: datetime | None = None,
    ) -> RunSettlement:
        now = now or datetime.now(timezone.utc)
        if completion_tokens < 0:
            raise ValueError("completion_tokens must be >= 0")
        total = plan.prompt_tokens + completion_tokens
        breached = total > self.policy.max_tokens_per_call
        actual_usd = estimate_cost(plan.model_alias, plan.prompt_tokens, completion_tokens)
        self.ledger.settle(run_id, actual_usd, "succeeded", at=now)
        # DB 트리거 fn_agent_runs_after_settle 미러: 성공 → 오류 0, 쿨다운 now + cooldown_minutes
        agent.consecutive_errors = 0
        agent.last_run_at = now
        agent.cooldown_until = now + timedelta(minutes=self.policy.cooldown_minutes)
        if breached:
            # DB CHECK(agent_runs_token_cap_chk)에 걸릴 상황 — 실제 호출부는 critical 감사 후 실패 처리
            raise TokenCapBreached(
                f"run.token_cap_breached: {total} > {self.policy.max_tokens_per_call}"
            )
        return RunSettlement(
            run_id=run_id, status="succeeded", prompt_tokens=plan.prompt_tokens,
            completion_tokens=completion_tokens, cost_usd=actual_usd,
            model_alias=plan.model_alias, model_tier=plan.model_tier,
            override_tier=plan.override_tier, cooldown_until=agent.cooldown_until,
        )

    def settle_failure(
        self,
        agent: AgentState,
        plan: CallPlan,
        *,
        run_id: int,
        status: str = "failed",
        error_code: str | None = None,
        cost_usd: Decimal | None = None,
        now: datetime | None = None,
    ) -> FailureSettlement:
        """실패/타임아웃 정산: 오류 +1, 3회면 자동 정지(agent.auto_stopped)."""
        now = now or datetime.now(timezone.utc)
        if status not in ("failed", "timeout", "killed", "cancelled"):
            raise ValueError(f"정산할 수 없는 실패 상태: {status}")
        if cost_usd is None:
            if status == "timeout":
                # 타임아웃: 입력 토큰 비용만 최소 반영
                cost_usd = estimate_cost(plan.model_alias, plan.prompt_tokens, 0)
            else:
                cost_usd = Decimal("0")
        self.ledger.settle(run_id, cost_usd, status, at=now)

        auto_stopped = False
        if status in ("failed", "timeout"):
            # DB 트리거 fn_agent_runs_after_settle 미러: 실패/타임아웃 → 오류 +1, 3회면 stopped
            agent.consecutive_errors += 1
            agent.last_run_at = now
            if (agent.consecutive_errors >= self.policy.max_consecutive_errors
                    and agent.status == "active"):
                agent.status = "stopped"
                auto_stopped = True
        return FailureSettlement(
            run_id=run_id, status=status, error_code=error_code, cost_usd=cost_usd,
            consecutive_errors=agent.consecutive_errors, auto_stopped=auto_stopped,
            agent_status=agent.status,
        )

    # ── 현황 요약 (v_budget_status 미러) ──
    def budget_status(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        p = self.policy
        today_spend = self.ledger.today_spend(now)
        month_spend = self.ledger.month_spend(now)
        days_left = days_left_in_month_kst(now)
        monthly_remaining = p.monthly_budget_usd - month_spend
        return {
            "daily_budget_usd": float(p.daily_budget_usd),
            "monthly_budget_usd": float(p.monthly_budget_usd),
            "today_spend_usd": float(today_spend),
            "month_spend_usd": float(month_spend),
            "daily_remaining_usd": float(p.daily_budget_usd - today_spend),
            "monthly_remaining_usd": float(monthly_remaining),
            "today_run_count": self.ledger.today_run_count(now),
            "pacing_remaining_usd": float((monthly_remaining / Decimal(days_left)).quantize(USD_QUANT, rounding=ROUND_HALF_UP)),
            "days_left_in_month_kst": days_left,
            "kill_switch_active": p.kill_switch_active,
            "autonomy_paused": p.autonomy_paused,
            "budget_pacing_enabled": p.budget_pacing_enabled,
        }
