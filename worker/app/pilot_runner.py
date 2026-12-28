"""AI CITY Phase 1 — 1호 파일럿(AI 검색 노출(AEO/GEO) 진단 → 월 구독) 6턴 파이프라인 뼈대 · dry-run.

⚠ 가짜 대화 금지
  이 모듈은 LLM·DB에 연결하지 않는다. 어떤 메시지 본문·산출물 내용도 "만들어 내지" 않는다.
  dry-run 은 6턴 파이프라인의
    ① 담당 주민·턴별 모델(도윤 T1 override_tier=light 포함)
    ② 가드레일 판정(트리거·Kill Switch·쿨다운·턴 상한·토큰 상한·일/월 예산·페이싱)
    ③ 턴별 토큰·비용 추정(예약 최악 비용 → 정산 전형 비용)
  만 계산해 보여 준다. 실제 LLM 호출·DB 쓰기는 다음 단계(실 Supabase 연동)에서 붙인다.

기준 문서: docs/ai-city-phase1/03-residents-and-pilot.md §4 (1호 파일럿 미션)
           docs/ai-city-phase1/01-architecture.md §4.3 (턴별 비용)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from .budget_guard import (
    PLAN_USD_PER_MISSION,
    AgentState,
    BudgetGuard,
    CallPlan,
    InMemoryLedger,
    Policy,
)
from .config import Settings
from .residents import (
    TURN_LABELS,
    max_output_for,
    require_resident,
    resolve_model,
)

# ── 03-residents-and-pilot.md §4.2 대통령 1회 지시 — 표준 입력문 (관제실 [미션 지시]에 붙여넣는 문구) ──
PILOT_INSTRUCTION = """[1호 파일럿 미션] AI 검색 노출(AEO/GEO) 진단 → 월 구독 — 정밀 진단 상품 기획서·제안서 1차안 상정

목표: ChatGPT·Gemini·Perplexity·네이버 AI 요약에서 매장·업체가 인용·추천되도록 'AI 검색 노출(AEO/GEO) 진단 → 월 구독' 상품(무료 1장 미니 진단 → 정밀 진단 → 월 관리)의 '정밀 진단 상품 기획서·제안서 1차안'을 만들어 대통령 승인 큐에 올려라.

공개 전제(대통령 제공):
- 사업 모델: 무료 1장 미니 진단(0원) → 정밀 진단 49만 원(질문 15~20개 × AI 4곳 반복 측정·경쟁 3곳 비교·개선 우선순위, A4 리포트) → 경량 월 관리 49만 원 / 표준 월 관리 99만 원(상한 149만 원). 결과(노출 1위) 보장은 금지하고 '측정·리포트·개선안 제공'만 약속한다
- 0호 자가 포트폴리오: 신전떡볶이 안산중앙역점(24시간 운영, 안산 중앙역 도보 4분, 중앙대로 899 롯데프라자 2층). 실제 매출·정산·리뷰 원문은 입력하지 않는다
- 첫 타깃: 안산·수도권 소상공인·중소 브랜드(검색으로 손님이 오는 업종 — 학원·병원·법무·부동산·쇼핑몰·수출 중소기업). 1차 후보 5곳은 대통령이 정한다
- 측정 도구: ChatGPT·Gemini·Perplexity·네이버 AI 요약의 실제 화면 캡처 + 공개 웹 검색 결과. 직접 캡처하지 못한 항목은 '미측정'으로 표기한다

산출물(승인 상정용):
1) 질문 세트 15개와 채널별 노출·경쟁 매장 조사 메모(확인/추정/미측정 구분, 출처 포함)
2) 무료 1장 미니 진단서·정밀 리포트(A4) 구성안 + 답변형 콘텐츠 구조(질문-답변 제목·표·FAQ·매장 정보 블록)
3) 가격·손익 모델 — 미션 원가·측정 도구비·광고비·환불을 반영한 3시나리오와 BEP(진단 49만 · 월 49~149만)
4) 정밀 진단 상품 기획서·제안서 1차안 + 대통령 결정 필요 항목 + 30일 첫 고객 실행 체크리스트
5) 영업 제안 메시지·블로그/릴스 훅 카피 3안
6) approvals: 사업계획서 승인 1건(pending)

제약:
- 'AI 인용 100% 보장', '노출 1위 보장' 같은 문구는 금지. 직접 확인하지 않은 AI 화면·수치는 [확인]으로 쓰지 말고 '미측정' 또는 [추정]으로 표기하라.
- 대외비 단가표·실제 공급 견적가·개인정보·실제 매장 밖 외부 고객의 매출·리뷰 원문은 입력하지 않았고 요구하지도 마라.
- 외부 발송·가입·결제·게시는 절대 금지. 승인 후 대통령이 실행한다.
- 최대 6턴. 예산 계획 $0.12(하드 상한은 정책).
"""

PILOT_TITLE = "1호 파일럿: AI 검색 노출(AEO/GEO) 진단 → 월 구독 — 정밀 진단 상품 기획서·제안서 1차안 상정"


@dataclass(frozen=True)
class PilotTurn:
    turn_no: int
    agent_handle: str
    task_type: str            # tasks.task_type CHECK 값
    title: str
    deliverable: str
    message_type: str         # messages.message_type CHECK 값
    typical_prompt_tokens: int
    typical_completion_tokens: int
    searches_max: int = 0
    note: str = ""

    @property
    def label(self) -> str:
        return TURN_LABELS.get(self.turn_no, f"T{self.turn_no}")


# 03-residents-and-pilot.md §4.3 고정 6턴 그래프 (비용·토큰은 §4.3 전형값)
TURN_PLAN: tuple[PilotTurn, ...] = (
    PilotTurn(
        turn_no=1, agent_handle="doyun", task_type="mission",
        title="미션 분해 → 대상 선정·질문 세트 15개·4개 업무 분배", deliverable="task_assignment",
        message_type="task_assignment",
        typical_prompt_tokens=2800, typical_completion_tokens=900,
        note="도윤 T1 override_tier=light (agent-light) · tasks 4건 생성 · shared_brief(team 기억) 저장 · 질문 세트 15개",
    ),
    PilotTurn(
        turn_no=2, agent_handle="haru", task_type="research",
        title="ChatGPT·Gemini·Perplexity·네이버 AI 요약 노출 및 경쟁 매장 조사 (검색 ≤4회)", deliverable="research_memo",
        message_type="result",
        typical_prompt_tokens=3500, typical_completion_tokens=1200, searches_max=4,
        note="web_search ≤4 · 검색 일일 쿼터 12 · citations 저장 · 확인/추정/미측정 구분(AI 화면 미캡처는 미측정)",
    ),
    PilotTurn(
        turn_no=3, agent_handle="moa", task_type="concept",
        title="무료 1장 미니 진단서·정밀 리포트(A4) 시각화 & 답변형 콘텐츠 구조 설계", deliverable="concept_brief",
        message_type="result",
        typical_prompt_tokens=3000, typical_completion_tokens=1000,
        note="미니 진단서 1장·정밀 리포트(A4) 구성 · 답변형 콘텐츠 구조 · 보장 문구·모방 요소 제외",
    ),
    PilotTurn(
        turn_no=4, agent_handle="sera", task_type="finance_review",
        title="표본 교차검증(레드팀)·'결과 보장 금지' 준법 체크 + 가격·BEP(진단 49만·월 49~149만)", deliverable="finance_review",
        message_type="review",
        typical_prompt_tokens=4500, typical_completion_tokens=1400,
        note="calc_sandbox 만 사용 · 대외비 요구 금지 · 미측정/추정 표기 검증 · 수수료·광고비는 '가정'으로 표시",
    ),
    PilotTurn(
        turn_no=5, agent_handle="doyun", task_type="proposal",
        title="수정 반영 → AEO/GEO 정밀 진단 상품 기획서·제안서 + 승인 요청", deliverable="business_plan",
        message_type="proposal_link",
        typical_prompt_tokens=5200, typical_completion_tokens=2000,
        note="도윤 T5 = 기본 reasoning 유지 · proposals(submitted) + approvals(pending) — 제안·승인요청만",
    ),
    PilotTurn(
        turn_no=6, agent_handle="kai", task_type="ops",
        title="30일 첫 고객 실행 체크리스트·수동 입력 양식 + 영업 제안 메시지·블로그/릴스 훅 카피",
        deliverable="ops_checklist", message_type="result",
        typical_prompt_tokens=3000, typical_completion_tokens=900,
        note="30일 실행 체크리스트([승인 필요] 표시) · sales_channel_copy · initial_traffic_test → conversations closed",
    ),
)


@dataclass
class DryRunOptions:
    """dry-run 상황 주입 (기본값: 연결 전 깨끗한 상태 — 지출 0, Kill Switch OFF)."""
    today_spent_usd: Decimal = Decimal("0")
    month_spent_usd: Decimal = Decimal("0")
    kill_switch_active: bool = False
    already_completed_turns: int = 0

    def __post_init__(self) -> None:
        self.today_spent_usd = Decimal(self.today_spent_usd)
        self.month_spent_usd = Decimal(self.month_spent_usd)
        if self.today_spent_usd < 0 or self.month_spent_usd < 0:
            raise ValueError("지출 금액은 0 이상이어야 합니다")
        if self.month_spent_usd < self.today_spent_usd:
            raise ValueError("month_spent_usd 는 today_spent_usd 를 포함하므로 더 작을 수 없습니다")
        if not (0 <= self.already_completed_turns <= 6):
            raise ValueError("already_completed_turns 는 0~6 이어야 합니다")


def _state_from_resident(resident) -> AgentState:
    return AgentState(
        resident_no=resident.resident_no,
        name=resident.name,
        model_alias=resident.model_alias,
        model_tier=resident.model_tier,
        max_output_tokens=resident.max_output_tokens,
    )


def _usd(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value)


def _turn_record(
    turn: PilotTurn,
    *,
    resolution,
    plan: CallPlan | None,
    status: str,
    reason: str | None = None,
    blocked_run_status: str | None = None,
    typical_usd: Decimal | None = None,
    budget_after: dict | None = None,
    detail: dict | None = None,
) -> dict[str, Any]:
    resident = require_resident(turn.agent_handle)
    rec: dict[str, Any] = {
        "turn_no": turn.turn_no,
        "label": turn.label,
        "agent": {
            "resident_no": resident.resident_no,
            "name": resident.name,
            "handle": resident.handle,
            "role_title": resident.role_title,
        },
        "task_type": turn.task_type,
        "title": turn.title,
        "deliverable": turn.deliverable,
        "message_type": turn.message_type,
        "searches_max": turn.searches_max,
        "model_alias": resolution.model_alias,
        "model_tier": resolution.model_tier,
        "model_name": resolution.model_name,
        "override_tier": resolution.override,
        "base_model_tier": resolution.base_model_tier,
        "base_model_alias": resolution.base_model_alias,
        "prompt_tokens": turn.typical_prompt_tokens,
        "typical_completion_tokens": turn.typical_completion_tokens,
        "typical_usd": _usd(typical_usd),
        "status": status,
        "reason": reason,
        "blocked_run_status": blocked_run_status,
        "note": turn.note,
    }
    if plan is not None and plan.allowed:
        rec.update({
            "effective_prompt_tokens": plan.effective_prompt_tokens,
            "max_output_tokens": plan.max_output_tokens,
            "total_max_tokens": plan.total_max_tokens,
            "reserved_usd": _usd(plan.reserved_usd),
            "timeout_sec": plan.timeout_sec,
            "router_timeout_sec": plan.router_timeout_sec,
            "remaining_before_call": {
                "daily_remaining_usd": plan.detail.get("daily_remaining_usd"),
                "monthly_remaining_usd": plan.detail.get("monthly_remaining_usd"),
                "pacing_remaining_usd": plan.detail.get("pacing_remaining_usd"),
            },
        })
    else:
        rec.update({
            "effective_prompt_tokens": None,
            "max_output_tokens": None,
            "total_max_tokens": None,
            "reserved_usd": None,
            "timeout_sec": plan.timeout_sec if plan is not None else None,
            "router_timeout_sec": plan.router_timeout_sec if plan is not None else None,
            "remaining_before_call": None,
        })
    if detail:
        rec["detail"] = detail
    if budget_after is not None:
        rec["budget_after"] = budget_after
    return rec


def run_pilot_dry_run(
    settings: Settings | None = None,
    options: DryRunOptions | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """1호 파일럿 6턴 파이프라인 dry-run — 가드 판정 + 비용·토큰 추정만 수행한다."""
    settings = settings or Settings.from_env()
    options = options or DryRunOptions()
    now = now or datetime.now(timezone.utc)

    policy = Policy.from_settings(settings, kill_switch_active=options.kill_switch_active)
    ledger = InMemoryLedger.with_opening_balances(
        now=now,
        today_spent_usd=options.today_spent_usd,
        month_spent_usd=options.month_spent_usd,
    )
    guard = BudgetGuard(policy, ledger, call_timeout_sec=settings.call_timeout_sec)

    budget_before = guard.budget_status(now)
    states: dict[str, AgentState] = {}
    for turn in TURN_PLAN:
        if turn.agent_handle not in states:
            states[turn.agent_handle] = _state_from_resident(require_resident(turn.agent_handle))

    turn_count = options.already_completed_turns
    max_turns = min(policy.max_turns_per_session, settings.max_mission_turns, 6)

    records: list[dict[str, Any]] = []
    total_typical = Decimal("0")
    total_reserved = Decimal("0")
    total_prompt = 0
    total_completion = 0
    by_resident: dict[str, dict[str, Any]] = {}
    stop_reason: str | None = None
    stopped = turn_count >= max_turns
    if stopped:
        # 세션 턴을 이미 다 쓴 상태 — 어떤 경로도 7번째 턴을 만들지 못한다
        stop_reason = "turn_cap"

    for turn in TURN_PLAN:
        resident = require_resident(turn.agent_handle)
        resolution = resolve_model(resident, turn.turn_no, provider=settings.llm_provider)

        if turn.turn_no <= options.already_completed_turns:
            records.append(_turn_record(
                turn, resolution=resolution, plan=None,
                status="skipped_already_completed", reason="already_completed_turns",
            ))
            continue

        if stopped:
            records.append(_turn_record(
                turn, resolution=resolution, plan=None,
                status="skipped_after_stop", reason=stop_reason,
            ))
            continue

        # ① 턴 상한 (대화방 max_turns ≤ 6)
        turn_decision = guard.check_turn(turn_count, max_turns, next_turn_no=turn.turn_no)
        if not turn_decision.allowed:
            stopped = True
            stop_reason = turn_decision.reason
            records.append(_turn_record(
                turn, resolution=resolution, plan=None, status="blocked",
                reason=turn_decision.reason, blocked_run_status="blocked_loop",
                detail=turn_decision.detail,
            ))
            continue

        # ② 호출 게이트 (트리거 → Kill Switch → 주민 상태 → 쿨다운 → 토큰 → 예산)
        state = states[turn.agent_handle]
        plan = guard.prepare_call(
            state,
            "president_mission",
            prompt_tokens=turn.typical_prompt_tokens,
            requested_max_output=max_output_for(resident, settings.llm_provider),
            model_alias=resolution.model_alias,
            model_tier=resolution.model_tier,
            turn_no=turn.turn_no,
            typical_completion_tokens=turn.typical_completion_tokens,
            now=now,
        )
        if not plan.allowed:
            stopped = True
            stop_reason = plan.reason
            if plan.reason in ("daily_budget_exhausted", "monthly_budget_exhausted"):
                guard.on_budget_blocked(plan.reason)
            records.append(_turn_record(
                turn, resolution=resolution, plan=plan, status="blocked",
                reason=plan.reason, blocked_run_status=plan.blocked_run_status,
                detail=plan.detail, budget_after=guard.budget_status(now),
            ))
            continue

        # ③ 예약 → (실제 LLM 호출 자리는 비워 둠 — 가짜 응답 생성 금지) → 전형 토큰으로 정산
        run_id = guard.reserve(plan, now=now)
        settlement = guard.settle_success(
            state, plan, run_id=run_id,
            completion_tokens=turn.typical_completion_tokens, now=now,
        )
        turn_count = max(turn_count, turn.turn_no)
        total_typical += settlement.cost_usd
        total_reserved += plan.reserved_usd
        total_prompt += plan.prompt_tokens
        total_completion += settlement.completion_tokens
        agg = by_resident.setdefault(resident.name, {
            "resident_no": resident.resident_no,
            "calls": 0, "typical_usd": Decimal("0"),
            "turns": [], "tiers": [],
        })
        agg["calls"] += 1
        agg["typical_usd"] += settlement.cost_usd
        agg["turns"].append(turn.turn_no)
        agg["tiers"].append(resolution.model_tier)

        records.append(_turn_record(
            turn, resolution=resolution, plan=plan, status="dry_run_ok",
            typical_usd=settlement.cost_usd, budget_after=guard.budget_status(now),
        ))

    budget_after = guard.budget_status(now)
    completed = sum(1 for r in records if r["status"] == "dry_run_ok")
    blocked = sum(1 for r in records if r["status"] == "blocked")
    skipped = sum(1 for r in records if r["status"].startswith("skipped"))

    pressure = float(settings.daily_budget_usd / PLAN_USD_PER_MISSION)
    monthly_capacity = float(settings.monthly_budget_usd / PLAN_USD_PER_MISSION)
    by_resident_out = {
        name: {
            "resident_no": v["resident_no"],
            "calls": v["calls"],
            "typical_usd": _usd(v["typical_usd"]),
            "turns": v["turns"],
            "tiers": v["tiers"],
        }
        for name, v in by_resident.items()
    }

    return {
        "mode": "dry_run",
        "notice": (
            "가짜 대화·가짜 산출물은 만들지 않습니다. 이 결과는 6턴 파이프라인의 가드 판정과 "
            "토큰·비용 추정만 보여 줍니다 (LLM 호출 0회, DB 쓰기 0회)."
        ),
        "llm_called": False,
        "db_connected": False,
        "fake_dialogue_generated": False,
        "generated_at": now.astimezone(timezone.utc).isoformat(),
        "pilot": {
            "title": PILOT_TITLE,
            "instruction_md": PILOT_INSTRUCTION,
            "max_turns": max_turns,
            "turn_count_before": options.already_completed_turns,
            "turn_count_after": turn_count,
        },
        "options": {
            "today_spent_usd": float(options.today_spent_usd),
            "month_spent_usd": float(options.month_spent_usd),
            "kill_switch_active": options.kill_switch_active,
            "already_completed_turns": options.already_completed_turns,
        },
        "policy": policy.to_dict(),
        "turns": records,
        "summary": {
            "turns_planned": len(TURN_PLAN),
            "turns_completed": completed,
            "turns_blocked": blocked,
            "turns_skipped": skipped,
            "stop_reason": stop_reason,
            "total_typical_usd": _usd(total_typical),
            "total_reserved_worst_usd": _usd(total_reserved),
            "total_prompt_tokens": total_prompt,
            "total_completion_tokens": total_completion,
            "total_tokens": total_prompt + total_completion,
            "by_resident": by_resident_out,
            "budget_before": budget_before,
            "budget_after": budget_after,
            "plan_unit_usd": float(PLAN_USD_PER_MISSION),
            "daily_missions_est": round(pressure, 1),
            "monthly_missions_est": round(monthly_capacity, 1),
            "search_note": "검색 4회는 Google Search grounding 무료 쿼터 내면 $0, 유료 전환 시 +$0.056 — 이 추정에는 미포함(AI 화면 캡처는 대통령 수동 측정 · 비용 별도 없음)",
            "embedding_note": "임베딩(text-embedding-3-small) ≈ $0.0001 — 이 추정에는 미포함",
        },
        "guard_events": {
            "kill_switch_active": policy.kill_switch_active,
            "autonomy_paused": policy.autonomy_paused,
            "would_audit": _would_audit(stop_reason),
        },
    }


def _would_audit(stop_reason: str | None) -> list[str]:
    """차단 시 실제 워커가 남길 감사 이벤트 이름(문서 01-architecture §5.2) — 기록은 DB 연결 후."""
    if stop_reason is None:
        return ["mission.completed"]
    if stop_reason in ("daily_budget_exhausted", "monthly_budget_exhausted", "pacing_guard"):
        return ["budget.blocked"]
    if stop_reason == "turn_cap":
        return ["turn_cap.blocked", "loop.blocked"]
    if stop_reason == "kill_switch":
        return ["run.blocked_policy", "kill_switch.activated"]
    if stop_reason == "cooldown":
        return ["run.blocked_cooldown"]
    return ["run.blocked_policy"]


def summarize_for_log(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = [
        f"AI CITY 1호 파일럿 dry-run — 완료 {s['turns_completed']}/{s['turns_planned']}턴 · "
        f"중단 사유: {s['stop_reason'] or '없음'}",
    ]
    for t in report["turns"]:
        usd = f"${t['typical_usd']:.6f}" if t["typical_usd"] is not None else "—"
        tier = t["model_tier"] + ("(override)" if t["override_tier"] else "")
        lines.append(
            f"  T{t['turn_no']} {t['agent']['name']:<3} {tier:<15} {t['prompt_tokens']}/{t['typical_completion_tokens']} tok "
            f"{usd:>10} [{t['status']}{' · ' + t['reason'] if t['reason'] else ''}]"
        )
    lines.append(
        f"  합계 전형 ${s['total_typical_usd']:.6f} · 예약 최악 ${s['total_reserved_worst_usd']:.6f} · "
        f"토큰 {s['total_tokens']:,} · 잔여 오늘 ${s['budget_after']['daily_remaining_usd']:.4f} / 월 ${s['budget_after']['monthly_remaining_usd']:.4f}"
    )
    return "\n".join(lines)


if __name__ == "__main__":  # python -m app.pilot_runner
    from .config import load_dotenv_file

    load_dotenv_file()
    report = run_pilot_dry_run()
    print(summarize_for_log(report))
