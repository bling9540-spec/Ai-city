"""AI CITY Phase 1 v1.3 — 1호 파일럿 미션(AI 검색 노출(AEO/GEO) 진단 → 월 구독) = 고정 6턴 그래프 실행기 (T1~T6).

  T1 도윤 (agent-light · override_tier)  미션 분해 → 대상 선정·질문 세트 15개·tasks 행 + shared_brief
  T2 하루 (agent-light)                  ChatGPT·Gemini·Perplexity·네이버 AI 요약 노출·경쟁 매장 조사 → research_memo + citations
  T3 모아 (agent-light)                  무료 1장 미니 진단서·정밀 리포트(A4) 시각화 & 답변형 콘텐츠 구조 → concept_brief
  T4 세라 (agent-reasoning)              표본 교차검증(레드팀)·결과 보장 금지 준법 체크 + 가격·BEP → review
  T5 도윤 (agent-reasoning)              정밀 진단 상품 기획서·제안서 → proposals(submitted) + approvals(pending, business_plan)
  T6 케이 (agent-light)                  30일 첫 고객 체크리스트·수동 양식 + 영업 제안 메시지·블로그/릴스 훅 카피 → closed

  · LIVE 실행(실 LLM·실 DB)은 `run_mission_live()` — guarded_llm_call() 6회, 모든 호출이 가드를 통과해야 한다.
  · DRY-RUN 은 `plan_mission_dry_run()` — LLM 0회, DB 쓰기 0회. 가드 판정·토큰/비용 추정·프롬프트 조립만 보여 준다
    (가짜 대화·가짜 산출물을 만들지 않는다).
  · 어떤 경로도 7번째 턴을 만들지 못한다 (conversations.max_turns ≤ 6 + DB 트리거 fn_messages_turn_guard).
  · 턴당 재시도는 최대 1회(같은 turn_no 로 새 agent_runs 행) · JSON 파싱 실패는 같은 턴에서 형식 복구 1회.
  · 3단계(로컬 기능): EMBEDDING_ENABLED=true 일 때만 턴마다 장기 기억을 검색(fn_match_memories)하고
    (기본 false — RPC 0회, 기억 블록은 빈 블록), 성공한 턴 산출물을 Storage `artifacts` 에 업로드한다
    (ARTIFACT_UPLOAD_ENABLED · Storage 미연결/실패 시 예정 경로만 기록하고 미션은 계속).
    승인 반려 시에는 사유를 팀 기억(feedback)에 저장한다.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from .audit import AuditLogger
from .config import Settings
from .db import (
    APPROVAL_TYPES,
    TASK_TYPES,
    SupabaseDB,
)
from .llm_client import (
    LLMBackend,
    LLMCallResult,
    estimate_prompt_tokens,
    guarded_llm_call,
)
from .pilot_runner import (
    PILOT_INSTRUCTION,
    PILOT_TITLE,
    TURN_PLAN,
    DryRunOptions,
    run_pilot_dry_run,
)
from .prompts import (
    TURN_SCHEMA_KEYS,
    build_messages,
    compact_text,
    normalize_profile,
    parse_json_output,
    repair_messages,
    turn_label,
    turn_schema_keys,
)
from .residents import (
    JINWOO_HANDLE,
    TURN_ROSTER,
    Resident,
    max_output_for,
    require_resident,
    resolve_model,
)
from .tools.artifacts import ArtifactError, artifact_planned_path, upload_artifact
from .tools.memory import search_memories, save_feedback_memory

# ── 고정 6턴 그래프 정의 (03-residents-and-pilot §4.3) ──────────────────────

class MissionError(Exception):
    def __init__(self, message: str, *, code: str = "mission_error", status_code: int = 409,
                 detail: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.detail = detail

    def to_dict(self) -> dict:
        return {"code": self.code, "message": str(self), "detail": self.detail}


TURN_SPECS: tuple[dict[str, Any], ...] = (
    {"turn_no": 1, "handle": "doyun", "task_type": "mission", "deliverable": "task_assignment",
     "message_type": "task_assignment", "title": "미션 분해 → 대상 선정·질문 세트 15개·업무 분배", "artifact": "T1-task-assignment.md"},
    {"turn_no": 2, "handle": "haru", "task_type": "research", "deliverable": "research_memo",
     "message_type": "result", "title": "ChatGPT·Gemini·Perplexity·네이버 AI 요약 노출·경쟁 매장 조사 (검색 ≤4회)", "artifact": "T2-research.md"},
    {"turn_no": 3, "handle": "moa", "task_type": "concept", "deliverable": "concept_brief",
     "message_type": "result", "title": "무료 1장 미니 진단서·정밀 리포트(A4) 시각화 & 답변형 콘텐츠 구조", "artifact": "T3-concept.md"},
    {"turn_no": 4, "handle": "sera", "task_type": "finance_review", "deliverable": "finance_review",
     "message_type": "review", "title": "표본 교차검증·'결과 보장 금지' 준법 체크 + 가격·BEP (레드팀)", "artifact": "T4-finance-review.md"},
    {"turn_no": 5, "handle": "doyun", "task_type": "proposal", "deliverable": "business_plan",
     "message_type": "proposal_link", "title": "수정 반영 → AEO/GEO 정밀 진단 상품 기획서·제안서 + 승인 요청", "artifact": "T5-business-plan.md"},
    {"turn_no": 6, "handle": "kai", "task_type": "ops", "deliverable": "ops_checklist",
     "message_type": "result", "title": "30일 첫 고객 실행 체크리스트·수동 입력 양식 + 영업 제안 메시지·블로그/릴스 훅 카피",
     "artifact": "T6-ops-checklist.md"},
)
TURN_SPEC_BY_NO: dict[int, dict[str, Any]] = {int(s["turn_no"]): s for s in TURN_SPECS}
MAX_TURNS_ABSOLUTE = 6

# 매일 신규 사업 아이디어 미션(profile='daily_idea')의 턴 제목·산출물 — 담당 주민·턴 번호는 동일
DAILY_IDEA_TURN_SPECS: tuple[dict[str, Any], ...] = (
    {"turn_no": 1, "handle": "doyun", "task_type": "mission", "deliverable": "task_assignment",
     "message_type": "task_assignment", "title": "미션 분해 → 새 사업 아이디어 후보 3개·추천 1개·업무 분배", "artifact": "T1-task-assignment.md"},
    {"turn_no": 2, "handle": "haru", "task_type": "research", "deliverable": "research_memo",
     "message_type": "result", "title": "시장조사 — 수요·지불 이유·경쟁·대체재·채널·데이터 공백", "artifact": "T2-research.md"},
    {"turn_no": 3, "handle": "moa", "task_type": "concept", "deliverable": "concept_brief",
     "message_type": "result", "title": "상품·컨셉 설계 — 상품명·라인업·가격안·차별화·제외", "artifact": "T3-concept.md"},
    {"turn_no": 4, "handle": "sera", "task_type": "finance_review", "deliverable": "finance_review",
     "message_type": "review", "title": "재무·손익 검증(레드팀) — findings·단위 경제성·3시나리오·BEP·리스크", "artifact": "T4-finance-review.md"},
    {"turn_no": 5, "handle": "doyun", "task_type": "proposal", "deliverable": "business_plan",
     "message_type": "proposal_link", "title": "통합 → 새 사업 아이디어 기획서·제안서 + 승인 요청", "artifact": "T5-business-plan.md"},
    {"turn_no": 6, "handle": "kai", "task_type": "ops", "deliverable": "ops_checklist",
     "message_type": "result", "title": "30일 실행 체크리스트·수동 입력 양식·판매 카피·초기 유입 테스트",
     "artifact": "T6-ops-checklist.md"},
)
TURN_SPECS_BY_PROFILE: dict[str, tuple[dict[str, Any], ...]] = {
    "pilot": TURN_SPECS,
    "daily_idea": DAILY_IDEA_TURN_SPECS,
}


def _turn_spec(profile: str, turn_no: int) -> dict[str, Any]:
    for spec in TURN_SPECS_BY_PROFILE[normalize_profile(profile)]:
        if int(spec["turn_no"]) == int(turn_no):
            return spec
    raise MissionError(f"7번째 턴은 존재하지 않습니다 (turn_no={turn_no})", code="turn_cap", status_code=422)


def _spec(turn_no: int) -> dict[str, Any]:
    spec = TURN_SPEC_BY_NO.get(turn_no)
    if spec is None:
        raise MissionError(f"7번째 턴은 존재하지 않습니다 (turn_no={turn_no})", code="turn_cap", status_code=422)
    return spec


def _usd(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _dec(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if value is None or value == "":
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal("0")


def _now_iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat()


# ────────────────────────────────────────────────────────────────────────
# DRY-RUN (LLM 0회 · DB 쓰기 0회)
# ────────────────────────────────────────────────────────────────────────

def plan_mission_dry_run(
    settings: Settings | None = None,
    *,
    instruction: str | None = None,
    title: str | None = None,
    profile: str | None = None,
    today_spent_usd: Decimal | float | str = 0,
    month_spent_usd: Decimal | float | str | None = None,
    kill_switch_active: bool = False,
    already_completed_turns: int = 0,
    now: datetime | None = None,
) -> dict:
    """1호 파일럿 6턴 dry-run — 가드 판정·비용 추정(pilot_runner) + 턴별 프롬프트 조립 미리보기."""
    settings = settings or Settings.from_env()
    profile = normalize_profile(profile)
    specs = TURN_SPECS_BY_PROFILE[profile]
    instruction_text = instruction or PILOT_INSTRUCTION
    title_text = title or PILOT_TITLE
    month_val = today_spent_usd if month_spent_usd is None else month_spent_usd
    options = DryRunOptions(
        today_spent_usd=Decimal(str(today_spent_usd)),
        month_spent_usd=Decimal(str(month_val)),
        kill_switch_active=bool(kill_switch_active),
        already_completed_turns=int(already_completed_turns),
    )
    report = run_pilot_dry_run(settings, options, now=now)
    report["mode"] = "mission_dry_run"
    report["pilot"]["title"] = title_text
    report["pilot"]["instruction_md"] = instruction_text
    report["notice"] = (
        "가짜 대화·가짜 산출물은 만들지 않습니다. 6턴 파이프라인의 가드 판정·토큰/비용 추정과 "
        "턴별 프롬프트 조립 결과만 보여 줍니다 (LLM 호출 0회, DB 쓰기 0회). live 실행은 "
        "POST /missions/run {\"live\": true, \"dry_run\": false} + 대통령 JWT 가 필요합니다."
    )

    placeholders: list[tuple[str, str]] = []
    for rec, plan_turn, spec in zip(report["turns"], TURN_PLAN, specs):
        resident = require_resident(plan_turn.agent_handle)
        resolution = resolve_model(resident, plan_turn.turn_no, provider=settings.llm_provider)
        context = list(placeholders)
        messages = build_messages(
            resident, plan_turn.turn_no, mission_instruction=instruction_text,
            memory_hits=None, context_sections=context,
            memory_enabled=bool(settings.embedding_enabled),
            profile=profile,
        )
        system_text = messages[0]["content"]
        user_text = messages[1]["content"]
        rec["prompt_assembly"] = {
            "system_chars": len(system_text),
            "user_chars": len(user_text),
            "estimated_prompt_tokens": estimate_prompt_tokens(messages),
            "typical_prompt_tokens": plan_turn.typical_prompt_tokens,
            "schema_keys": list(turn_schema_keys(profile, plan_turn.turn_no)),
            "deliverable": spec["deliverable"],
            "model_alias": resolution.model_alias,
            "model_tier": resolution.model_tier,
            "override_tier": resolution.override,
            "artifact_name": spec["artifact"],
        }
        # 다음 턴 프리뷰용 자리표시자 (실제 내용 아님 — 글자 수만 비슷하게 자리만 잡는다)
        placeholders.append((f"T{plan_turn.turn_no} {resident.name} — {spec['title']} (실행 시 생성)", "…"))
    report["prompt_build_version"] = "v1.1"
    report["profile"] = profile
    return report


# ────────────────────────────────────────────────────────────────────────
# LIVE 실행
# ────────────────────────────────────────────────────────────────────────

def _parse_nonneg_int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return max(0, int(Decimal(str(value))))
    except Exception:
        return 0


def _verification_status_from_verdict(verdict: Any, t4_done: bool) -> str:
    if not t4_done:
        return "pending"
    text = str(verdict or "").strip()
    if text.startswith("통과"):
        return "passed"
    if text.startswith("지적"):
        return "flagged"
    if text.startswith("반려"):
        return "failed"
    return "pending"


def _memory_query(title: str, instruction: str) -> str:
    """기억 검색 질의 — 미션 제목 + 지시문 (임베딩 입력 상한 안으로 자름)."""
    return f"{title}\n{instruction}".strip()[:6000]


def _artifact_text(turn_no: int, parsed: Mapping[str, Any] | None, raw: str) -> str:
    """아티팩트 파일 내용 — T5 는 사업계획서 본문(business_plan_md), 그 외는 모델 원문 그대로."""
    if turn_no == 5 and parsed and isinstance(parsed.get("business_plan_md"), str) and parsed["business_plan_md"].strip():
        return parsed["business_plan_md"].strip() + "\n"
    return raw or ""


def _maybe_upload_artifact(
    db: SupabaseDB,
    settings: Settings,
    audit: AuditLogger,
    *,
    mission_id: str,
    turn_no: int,
    filename: str,
    content_text: str,
    now: datetime,
) -> dict:
    """3단계 — 턴 산출물을 Storage 비공개 버킷 artifacts 에 업로드 (실패해도 미션은 계속)."""
    if not getattr(settings, "artifact_upload_enabled", True):
        try:
            planned = artifact_planned_path(mission_id, filename)
        except ArtifactError:
            planned = None
        return {"uploaded": False, "reason": "upload_disabled", "planned_path": planned,
                "artifact_path": None, "error": None}
    try:
        result = upload_artifact(db, mission_id, filename, content_text, audit=audit, now=now)
    except ArtifactError as e:
        try:
            planned = artifact_planned_path(mission_id, filename)
        except ArtifactError:
            planned = None
        return {"uploaded": False, "reason": "upload_failed", "planned_path": planned,
                "artifact_path": None, "error": str(e)[:300]}
    info = result.to_dict()
    info["turn_no"] = turn_no
    return info


def _maybe_queue_jinwoo_sales_draft(
    db: SupabaseDB,
    audit: AuditLogger,
    *,
    profile: str,
    parsed: Mapping[str, Any],
    agents: Mapping[str, Mapping[str, Any]],
    mission_id: str,
    parent_task_id: str | None,
    creator_agent_id: str | None,
    now: datetime,
) -> dict | None:
    """daily_idea T6 → 조건부 주민 진우(아웃바운드 영업 코디네이터)에게 '영업 실행 초안' 업무를 대기열로 잠근다.

    · 진우는 고정 6턴 그래프(TURN_ROSTER) 밖의 조건부 주민이다 — 새 턴·새 LLM 호출 없이, T6가 만든
      영업 실행 초안(sales_execution_draft)을 진우 앞으로 넘기는 tasks 행 1개만 추가한다.
    · ai_agents 에 진우(handle=jinwoo) 행이 없거나 active 가 아니면(예: 테스트 페이크 DB·5인 체제) 아무것도 하지 않는다.
    · 외부 발송은 하지 않는다 — 대통령 승인(can_execute_reality=false) 전 '발송 잠금' 상태의 초안 업무만 만든다.
    """
    if profile != "daily_idea":
        return None
    jinwoo = agents.get(JINWOO_HANDLE)
    if not jinwoo or str(jinwoo.get("status") or "active") != "active":
        return None
    draft = parsed.get("sales_execution_draft")
    draft_items = [dict(d) for d in draft if isinstance(d, Mapping)] if isinstance(draft, list) else []
    copy_block = parsed.get("sales_channel_copy") if isinstance(parsed.get("sales_channel_copy"), Mapping) else {}
    outreach = copy_block.get("outreach_messages") if isinstance(copy_block.get("outreach_messages"), Mapping) else {}
    task = db.create_task(
        mission_id=mission_id, task_type="ops",
        title="진우 — 타깃별 영업 실행 초안 (대통령 승인 전 발송 잠금)",
        description=("daily_idea T6 영업 실행 초안. 외부 발송·연락은 대통령 승인(can_execute_reality=false) 후에만 실행한다."),
        assigned_agent_id=jinwoo.get("id"), created_by_agent_id=creator_agent_id,
        status="queued", priority=2, turn_no=None, parent_task_id=parent_task_id,
        input_data={
            "source_turn": 6,
            "approval_locked": True,
            "can_execute_reality": False,
            "sales_execution_draft": draft_items[:3],
            "outreach_messages": dict(outreach) if outreach else {},
        },
    )
    audit.log(
        "task.assigned",
        summary="진우 — 타깃별 영업 실행 초안 업무 연결 (대통령 승인 전 발송 잠금)",
        actor_type="worker", actor_agent_id=jinwoo.get("id"),
        entity_type="tasks", entity_id=task.get("id"), severity="info",
        details={"mission_id": mission_id, "agent": JINWOO_HANDLE, "approval_locked": True,
                 "draft_count": len(draft_items)},
        occurred_at=now,
    )
    return task


def _submit_proposal_from_t5(
    db: SupabaseDB,
    audit: AuditLogger,
    *,
    parsed: Mapping[str, Any],
    raw_content: str,
    agents: Mapping[str, Mapping[str, Any]],
    mission_id: str,
    conversation_id: str,
    t4_done: bool,
    t4_verdict: Any,
    redteam_findings_count: int,
    now: datetime,
    artifact_path: str | None = None,
    default_title: str = "AI 검색 노출(AEO/GEO) 정밀 진단 상품 기획서·제안서 (1차안)",
) -> tuple[dict, dict]:
    """T5 출력 → proposals(status=submitted) + approvals(status=pending, business_plan)."""
    doyun = agents["doyun"]
    sera = agents.get("sera")
    content_md = str(parsed.get("business_plan_md") or "").strip() or raw_content
    proposal_title = str(parsed.get("title") or default_title)[:200]
    summary = str(parsed.get("summary") or "")
    expected_revenue_krw = _parse_nonneg_int(parsed.get("expected_revenue_krw"))
    expected_cost_krw = _parse_nonneg_int(parsed.get("expected_cost_krw"))
    fm_in = parsed.get("financial_model")
    fm: dict[str, Any] = dict(fm_in) if isinstance(fm_in, Mapping) else {}
    fm.setdefault("assumptions", [])
    fm.setdefault("scenarios", {"conservative": {}, "base": {}, "aggressive": {}})
    fm.setdefault("unit_economics", {})
    fm.setdefault("bep_units", None)
    fm["actual_entries"] = []  # 실제 매출·지출은 승인 후 대통령이 관제실에서 수동 입력
    verification_status = _verification_status_from_verdict(t4_verdict, t4_done)
    verification_notes = (
        f"세라(T4) 판정: {t4_verdict or '미확인'} · finding {redteam_findings_count}건 · "
        "단가는 전부 가정치 — 실제 견적으로 대체 검증 필요"
    )
    reality_items = [str(x) for x in (parsed.get("reality_action_items") or []) if str(x).strip()]
    reality_text = "; ".join(reality_items) or None
    decision_points = [str(x) for x in (parsed.get("decision_points") or []) if str(x).strip()]
    unresolved = [str(x) for x in (parsed.get("unresolved_flags") or []) if str(x).strip()]
    contributors = [agents[h]["id"] for h in ("haru", "moa", "sera", "doyun") if h in agents and agents[h].get("id")]

    proposal = db.create_proposal(
        mission_id=mission_id,
        conversation_id=conversation_id,
        title=proposal_title,
        content_md=content_md,
        summary=summary,
        proposal_type="business_plan",
        proposed_by_agent_id=doyun.get("id"),
        contributor_agent_ids=contributors,
        expected_revenue_krw=expected_revenue_krw,
        virtual_revenue_credit=0,
        expected_cost_krw=expected_cost_krw,
        financial_model=fm,
        risk_notes="; ".join(unresolved) or None,
        verification_notes=verification_notes,
        verified_by_agent_id=(sera or {}).get("id") if t4_done else None,
        verification_status=verification_status,
        reality_action_required=reality_text,
        status="submitted",
        submitted_at=now,
        artifact_path=artifact_path,
    )
    audit.log(
        "proposal.submitted",
        summary=f"사업계획서 제출 — {proposal_title}",
        actor_type="agent", actor_agent_id=doyun.get("id"),
        entity_type="proposals", entity_id=proposal.get("id"),
        severity="info",
        details={"mission_id": mission_id, "expected_revenue_krw": expected_revenue_krw,
                 "expected_cost_krw": expected_cost_krw, "verification_status": verification_status,
                 "artifact_path": proposal.get("artifact_path")},
        occurred_at=now,
    )

    approval_spec = parsed.get("approval") if isinstance(parsed.get("approval"), Mapping) else {}
    approval_type = str(approval_spec.get("approval_type") or "business_plan")
    if approval_type not in APPROVAL_TYPES:
        approval_type = "business_plan"
    request_summary = str(
        approval_spec.get("request_summary") or parsed.get("request_summary") or summary
    )
    payload: dict[str, Any] = {
        "scenario": "base",
        "decision_points": decision_points,
        "redteam_findings_count": redteam_findings_count,
        "unresolved_flags": unresolved,
        "reality_action_items": reality_items,
        "t4_verdict": t4_verdict,
    }
    # daily_idea 프로필 — 대통령 요청 3요소(주민 추천 의견 · 수익 근거 · 핵심 질문 1개)를 승인 스냅샷에 보존한다
    key_question = str(parsed.get("key_question") or "").strip()
    if key_question:
        payload["key_question"] = key_question
    if parsed.get("recommendation"):
        payload["recommendation"] = parsed.get("recommendation")
    if parsed.get("revenue_rationale"):
        payload["revenue_rationale"] = parsed.get("revenue_rationale")
    approval = db.create_approval(
        proposal_id=proposal["id"],
        mission_id=mission_id,
        title=str(approval_spec.get("title") or f"{proposal_title} 승인")[:200],
        request_summary=request_summary,
        approval_type=approval_type,
        requested_by_agent_id=doyun.get("id"),
        expected_revenue_krw=expected_revenue_krw,
        virtual_revenue_credit=0,
        expected_cost_krw=expected_cost_krw,
        payload=payload,
        expires_in_hours=72,
        now=now,
    )
    audit.log(
        "approval.requested",
        summary=f"승인 요청 — {approval.get('title')}",
        actor_type="agent", actor_agent_id=doyun.get("id"),
        entity_type="approvals", entity_id=approval.get("id"),
        severity="warning",
        details={"proposal_id": proposal.get("id"), "approval_type": approval_type,
                 "expected_revenue_krw": expected_revenue_krw, "expected_cost_krw": expected_cost_krw,
                 "unresolved_flags": unresolved},
        occurred_at=now,
    )
    return proposal, approval


def run_mission_live(
    *,
    settings: Settings,
    db: SupabaseDB,
    backend: LLMBackend,
    president: Any,
    instruction: str | None = None,
    title: str | None = None,
    profile: str | None = None,
    mission_id: str | None = None,
    max_usd: Decimal | float | str | None = None,
    audit: AuditLogger | None = None,
    now: datetime | None = None,
    memory_hits: Sequence[Mapping[str, Any]] | None = None,
    max_retries: int = 1,
    clock: Callable[[], float] | None = None,
    embedding_client: Any | None = None,
) -> dict:
    """1호 파일럿 6턴 실전 실행 — T1~T6 → proposals(submitted) + approvals(pending).

    각 턴은 guarded_llm_call() 을 통과해야만 한다(예산·정책·토큰·킬스위치·쿨다운·오류 차단).
    차단·실패 시 미션은 그 지점에서 멈추고 stop_reason 을 남긴다 — 건너뛰거나 가짜로 채우지 않는다.
    3단계: 설정에 따라 ① 임베딩 장기 기억 검색(EMBEDDING_ENABLED=false 이면 RPC 0회 · 빈 블록)과
    ② 산출물 Storage artifacts 업로드(ARTIFACT_UPLOAD_ENABLED · 실패해도 미션은 계속)를 곁들인다.
    """
    user_id = getattr(president, "user_id", None)
    if not user_id:
        raise MissionError("대통령 사용자 id 가 없습니다", code="president_required", status_code=401)
    if db is None:
        raise MissionError("DB 가 연결되지 않았습니다", code="db_not_configured", status_code=503)
    now = now or datetime.now(timezone.utc)
    profile = normalize_profile(profile)
    turn_specs = TURN_SPECS_BY_PROFILE[profile]
    default_t5_title = (
        "새 사업 아이디어 사업계획서 (1차안)" if profile == "daily_idea"
        else "AI 검색 노출(AEO/GEO) 정밀 진단 상품 기획서·제안서 (1차안)"
    )
    instruction_text = instruction or PILOT_INSTRUCTION
    title_text = (title or PILOT_TITLE)[:200]
    mission_id = mission_id or str(uuid4())
    audit = audit or AuditLogger(db)
    clock = clock or time.perf_counter
    remaining_cap: Decimal | None = _dec(max_usd) if max_usd is not None else None
    max_retries = max(0, min(int(max_retries), 1))  # 턴당 재시도는 최대 1회 (문서 §5.4)

    # ── 0. 주민 5명 시드 확인 ──
    agents_rows = db.list_agents()
    agents: dict[str, dict] = {str(r.get("handle")): r for r in agents_rows if isinstance(r, Mapping) and r.get("handle")}
    missing_agents = [h for h in sorted(set(TURN_ROSTER.values())) if h not in agents]
    if missing_agents:
        raise MissionError(
            "ai_agents 에 AI 주민 5명 시드가 없습니다 — supabase/migrations/0001_phase1_init.sql 의 시드(§15)를 확인하세요.",
            code="agents_not_seeded", status_code=409, detail={"missing": missing_agents},
        )
    policy_row = db.get_policy_row()
    max_turns = min(int(policy_row.get("max_turns_per_session") or 6), int(settings.max_mission_turns), MAX_TURNS_ABSOLUTE)

    # ── 1. 대화방 · 대통령 지시 메시지 · 미션 task ──
    conversation = db.create_conversation(
        mission_id=mission_id,
        title=title_text,
        created_by_user_id=user_id,
        max_turns=max_turns,
        kind="mission",
        metadata={"pilot": True, "instruction_chars": len(instruction_text)},
    )
    conversation_id = conversation["id"]
    audit.log(
        "mission.created",
        summary=f"미션 지시 — {title_text}",
        actor_type="president", actor_user_id=user_id,
        entity_type="conversations", entity_id=conversation_id,
        severity="info", details={"mission_id": mission_id, "max_turns": max_turns},
        occurred_at=now,
    )
    president_msg = db.insert_message(
        conversation_id, sender_type="president", sender_user_id=user_id,
        message_type="chat", turn_no=0, content=instruction_text,
    )
    mission_task = db.create_task(
        mission_id=mission_id, task_type="mission", title=title_text,
        description=compact_text(instruction_text, 2000),
        assigned_agent_id=agents["doyun"].get("id"), status="in_progress",
        priority=1, turn_no=1, input_data={"instruction_chars": len(instruction_text)},
    )
    audit.log(
        "task.assigned",
        summary=f"미션 업무 배정 — {title_text}",
        actor_type="worker", actor_agent_id=agents["doyun"].get("id"),
        entity_type="tasks", entity_id=mission_task["id"], severity="info",
        details={"mission_id": mission_id, "turn_no": 1, "agent": "doyun"},
        occurred_at=now,
    )
    task_by_turn: dict[int, str] = {1: mission_task["id"]}

    # ── 2. T1~T6 루프 ──
    context_sections: list[tuple[str, str]] = []
    turn_records: list[dict[str, Any]] = []
    total_cost = Decimal("0")
    total_prompt_tokens = 0
    total_completion_tokens = 0
    llm_calls = 0
    stop_reason: str | None = None
    failed_turn: int | None = None
    proposal: dict | None = None
    approval: dict | None = None
    t4_done = False
    t4_verdict: Any = None
    redteam_findings_count = 0
    turns_completed = 0

    for spec in turn_specs:
        turn_no = int(spec["turn_no"])
        if turn_no > max_turns:
            stop_reason = "turn_cap"
            break
        resident: Resident = require_resident(str(spec["handle"]))
        resolution = resolve_model(resident, turn_no, provider=settings.llm_provider)
        agent_row = agents[str(spec["handle"])]

        # 이번 턴 task (T1 = 미션 task, T2~T6 = T1 이 만든 sub-task, 없으면 생성)
        task_id = task_by_turn.get(turn_no)
        if task_id is None:
            created = db.create_task(
                mission_id=mission_id, task_type=str(spec["task_type"]), title=str(spec["title"]),
                description=f"T{turn_no} — T1 분해 목록에 없어 실행 시 생성", assigned_agent_id=agent_row.get("id"),
                created_by_agent_id=agents["doyun"].get("id"), status="queued", turn_no=turn_no,
                parent_task_id=mission_task["id"],
            )
            task_id = created["id"]
            task_by_turn[turn_no] = task_id
            audit.log("task.assigned", summary=f"T{turn_no} 업무 생성 — {spec['title']}",
                      actor_type="worker", actor_agent_id=agent_row.get("id"), entity_type="tasks",
                      entity_id=task_id, severity="info",
                      details={"mission_id": mission_id, "turn_no": turn_no, "agent": str(spec["handle"])},
                      occurred_at=now)
        try:
            db.update_task(task_id, {"status": "in_progress", "started_at": _now_iso(now)})
        except Exception:
            pass

        # ── 3단계: 임베딩 장기 기억 검색 (EMBEDDING_ENABLED=false 이면 조용히 [] · RPC 0회) ──
        if memory_hits is not None:
            turn_memory_hits: Sequence[Mapping[str, Any]] | None = memory_hits
            memory_info = {"enabled": bool(settings.embedding_enabled), "source": "provided",
                           "hits": len(memory_hits or [])}
        else:
            turn_memory_hits = search_memories(
                db, str(agent_row.get("id") or ""), _memory_query(title_text, instruction_text),
                top_k=5, settings=settings, audit=audit, embedding_client=embedding_client,
            )
            memory_info = {"enabled": bool(settings.embedding_enabled), "source": "fn_match_memories",
                           "hits": len(turn_memory_hits)}

        base_messages = build_messages(
            resident, turn_no, mission_instruction=instruction_text,
            memory_hits=turn_memory_hits, context_sections=context_sections,
            memory_enabled=bool(settings.embedding_enabled) or memory_hits is not None,
            profile=profile,
        )
        messages_for_call = base_messages
        repair_used = False
        attempt_no = 0
        final: LLMCallResult | None = None
        parsed: dict | None = None
        parse_error: str | None = None
        turn_blocked_or_failed = False

        while True:
            # ── 가드 호출 (+ 재시도 최대 1회) ──
            attempts_for_this_message = 0
            call_result: LLMCallResult | None = None
            while True:
                attempt_no += 1
                attempts_for_this_message += 1
                cap_for_call = remaining_cap if remaining_cap is not None else None
                call_result = guarded_llm_call(
                    resident=resident, turn_no=turn_no, messages=messages_for_call,
                    trigger="president_mission", db=db, agent_row=agent_row, backend=backend,
                    audit=audit, requested_max_output=max_output_for(resident, settings.llm_provider),
                    temperature=resident.temperature, run_type="mission_turn",
                    mission_id=mission_id, conversation_id=conversation_id, task_id=task_id,
                    max_usd_cap=cap_for_call, now=now, clock=clock,
                    provider=settings.llm_provider,
                )
                if call_result.called:
                    llm_calls += 1
                if call_result.ok:
                    break
                if call_result.blocked:
                    break
                if call_result.retryable and attempts_for_this_message <= max_retries:
                    continue
                break
            final = call_result

            if not call_result.ok:
                turn_blocked_or_failed = True
                stop_reason = call_result.blocked_reason or call_result.error_code or call_result.status
                failed_turn = turn_no
                break

            # ── JSON 파싱 (+ 형식 복구 1회, 같은 턴) ──
            parsed, parse_error = parse_json_output(call_result.content)
            if parsed is not None:
                break
            if not repair_used:
                repair_used = True
                messages_for_call = repair_messages(base_messages, call_result.content or "", parse_error or "", turn_no, profile=profile)
                continue
            break

        assert final is not None  # noqa: S101 — 루프가 최소 1회 돈다
        if final.ok and parsed is None:
            # 형식 복구까지 실패 — 산출물 계약(JSON)을 못 지켰으므로 이 턴을 실패로 본다 (가짜로 채우지 않는다)
            turn_blocked_or_failed = True
            stop_reason = "invalid_json_output"
            failed_turn = turn_no
        # 비용·토큰 합산 (호출이 있었으면 항상 합산)
        if final.cost_usd is not None:
            total_cost += final.cost_usd
            if remaining_cap is not None:
                remaining_cap = max(Decimal("0"), remaining_cap - final.cost_usd)
        total_prompt_tokens += int(final.prompt_tokens or 0)
        total_completion_tokens += int(final.completion_tokens or 0)

        rec: dict[str, Any] = {
            "turn_no": turn_no,
            "label": turn_label(turn_no),
            "title": str(spec["title"]),
            "agent": {"resident_no": resident.resident_no, "name": resident.name, "handle": resident.handle,
                      "role_title": resident.role_title},
            "model_alias": resolution.model_alias,
            "model_tier": resolution.model_tier,
            "model_name": resolution.model_name,
            "override_tier": resolution.override,
            "status": final.status,
            "blocked_reason": final.blocked_reason,
            "error_code": final.error_code,
            "run_id": final.run_id,
            "prompt_tokens": final.prompt_tokens,
            "completion_tokens": final.completion_tokens,
            "cost_usd": _usd(final.cost_usd),
            "latency_ms": final.latency_ms,
            "fallback_used": final.fallback_used,
            "attempts": attempt_no,
            "json_repair_used": repair_used,
            "json_parse_error": parse_error if parsed is None else None,
            "message_id": None,
            "task_id": task_id,
            "memory_hits": memory_info["hits"],
            "memory": memory_info,
        }
        if final.ok and parsed is None:
            rec["status"] = "failed"
            rec["error_code"] = "invalid_json_output"

        if turn_blocked_or_failed:
            # 미션 중단 — task 상태 기록 + 감사는 guarded_llm_call 이 이미 남겼다
            task_status = "blocked" if (final.blocked or final.blocked_reason) else "failed"
            try:
                db.update_task(task_id, {"status": task_status, "error_count": 1})
            except Exception:
                pass
            rec["detail"] = final.detail
            turn_records.append(rec)
            break

        # ── 성공: 메시지 저장 ──
        citations = []
        if turn_no == 2 and parsed and isinstance(parsed.get("citations"), list):
            for c in parsed["citations"]:
                if isinstance(c, Mapping) and (c.get("url") or c.get("title")):
                    citations.append({"title": str(c.get("title") or ""), "url": str(c.get("url") or ""),
                                      "fetched_at": str(c.get("fetched_at") or "")})
        msg = db.insert_message(
            conversation_id, sender_type="agent", sender_agent_id=agent_row.get("id"),
            message_type=str(spec["message_type"]), turn_no=turn_no, content=final.content or "",
            citations=citations, token_count=final.completion_tokens, run_id=final.run_id, task_id=task_id,
        )
        rec["message_id"] = msg.get("id")
        # ── 3단계: Storage artifacts 업로드 (T1~T6 · T5 는 사업계획서 본문) ──
        artifact_info = _maybe_upload_artifact(
            db, settings, audit, mission_id=mission_id, turn_no=turn_no,
            filename=str(spec["artifact"]),
            content_text=_artifact_text(turn_no, parsed, final.content or ""),
            now=now,
        )
        rec["artifact"] = artifact_info
        task_update: dict[str, Any] = {
            "status": "done", "output": final.content or "", "completed_at": _now_iso(now),
        }
        if artifact_info.get("uploaded") and artifact_info.get("artifact_path"):
            # 업로드에 실제로 성공했을 때만 artifact_path 를 적는다 — 없는 경로를 적지 않는다
            task_update["artifact_path"] = artifact_info["artifact_path"]
        try:
            db.update_task(task_id, task_update)
        except Exception:
            pass

        content_text = final.content or ""
        context_sections.append((f"T{turn_no} {resident.name} — {spec['title']}", content_text))
        turns_completed = turn_no

        # ── 턴별 DB 효과 ──
        if turn_no == 1 and parsed:
            brief = str(parsed.get("shared_brief_md") or "").strip()
            if brief:
                context_sections.append(("T1 공유 브리프 (모든 주민 참고)", brief))
            items = parsed.get("tasks") if isinstance(parsed.get("tasks"), list) else []
            created_turns: list[int] = []
            for item in items[:5]:
                if not isinstance(item, Mapping):
                    continue
                try:
                    t_no = int(item.get("turn"))
                except Exception:
                    continue
                if t_no < 2 or t_no > max_turns or t_no in task_by_turn:
                    continue
                handle = str(item.get("agent") or TURN_ROSTER.get(t_no, ""))
                assigned = agents.get(handle) or agents.get(TURN_ROSTER.get(t_no, ""))
                t_type = str(item.get("task_type") or "general")
                if t_type not in TASK_TYPES:
                    t_type = "general"
                sub = db.create_task(
                    mission_id=mission_id, task_type=t_type,
                    title=str(item.get("title") or f"T{t_no} 업무")[:200],
                    description=str(item.get("deliverable") or ""),
                    assigned_agent_id=(assigned or {}).get("id"),
                    created_by_agent_id=agents["doyun"].get("id"),
                    status="queued", priority=3, turn_no=t_no, parent_task_id=mission_task["id"],
                    input_data={"deliverable": item.get("deliverable"), "max_searches": item.get("max_searches"),
                                "from_turn": 1},
                )
                task_by_turn[t_no] = sub["id"]
                created_turns.append(t_no)
                audit.log("task.assigned", summary=f"T{t_no} 업무 배정 — {sub.get('title')}",
                          actor_type="agent", actor_agent_id=agents["doyun"].get("id"),
                          entity_type="tasks", entity_id=sub.get("id"), severity="info",
                          details={"mission_id": mission_id, "turn_no": t_no, "agent": handle},
                          occurred_at=now)
            rec["subtasks_created_turns"] = created_turns
            if isinstance(parsed.get("mission_summary"), str):
                rec["mission_summary"] = parsed["mission_summary"]

        elif turn_no == 4 and parsed:
            t4_done = True
            t4_verdict = parsed.get("verdict")
            findings = parsed.get("findings")
            redteam_findings_count = len(findings) if isinstance(findings, list) else 0
            rec["verdict"] = t4_verdict
            rec["findings_count"] = redteam_findings_count
            rec["scenarios_present"] = sorted((parsed.get("scenarios") or {}).keys()) if isinstance(parsed.get("scenarios"), Mapping) else []

        elif turn_no == 5 and parsed:
            proposal, approval = _submit_proposal_from_t5(
                db, audit, parsed=parsed, raw_content=content_text, agents=agents,
                mission_id=mission_id, conversation_id=conversation_id,
                t4_done=t4_done, t4_verdict=t4_verdict, redteam_findings_count=redteam_findings_count,
                now=now,
                artifact_path=(artifact_info.get("artifact_path") if artifact_info.get("uploaded") else None),
                default_title=default_t5_title,
            )
            rec["proposal_id"] = proposal.get("id")
            rec["approval_id"] = approval.get("id")

        elif turn_no == 6 and parsed:
            copy_block = parsed.get("sales_channel_copy") if isinstance(parsed.get("sales_channel_copy"), Mapping) else {}
            rec["sales_copy_keys"] = sorted(copy_block.keys())
            rec["traffic_test_present"] = isinstance(parsed.get("initial_traffic_test"), Mapping)
            rec["checklist_count"] = len(parsed.get("checklist") or []) if isinstance(parsed.get("checklist"), list) else 0
            rec["context_key_saved"] = "sales_channel_copy" in parsed or "initial_traffic_test" in parsed
            # 조건부 주민 진우 — T6 영업 실행 초안을 진우 앞 업무(tasks)로 연결 (승인 전 발송 잠금, 새 턴·LLM 호출 0)
            draft = parsed.get("sales_execution_draft")
            rec["sales_execution_draft_count"] = len(draft) if isinstance(draft, list) else 0
            try:
                jinwoo_task = _maybe_queue_jinwoo_sales_draft(
                    db, audit, profile=profile, parsed=parsed, agents=agents,
                    mission_id=mission_id, parent_task_id=mission_task["id"],
                    creator_agent_id=agents["kai"].get("id") or agents["doyun"].get("id"),
                    now=now,
                )
            except Exception as e:  # 진우 업무 연결 실패가 이미 만든 제안·승인 요청을 막지 않는다
                jinwoo_task = None
                rec["jinwoo_task_error"] = str(e)[:200]
            if jinwoo_task:
                rec["jinwoo_task_id"] = jinwoo_task.get("id")
                rec["jinwoo_agent_id"] = agents[JINWOO_HANDLE].get("id")

        turn_records.append(rec)

        # 6턴 완료 또는 제안 제출 후 대화방 closed (문서 §3.2)
        if turn_no == max_turns:
            break

    # ── 3. 마무리 ──
    completed_all = stop_reason is None and turns_completed >= min(max_turns, len(turn_specs))
    try:
        db.close_conversation(conversation_id, status="closed")
    except Exception:
        pass

    final_task_status: str
    if stop_reason is not None:
        final_task_status = "failed"
    elif approval is not None:
        final_task_status = "awaiting_approval"
    else:
        final_task_status = "done"
    try:
        update_values: dict[str, Any] = {"status": final_task_status}
        if stop_reason is None:
            update_values["completed_at"] = _now_iso(now)
        db.update_task(mission_task["id"], update_values)
    except Exception:
        pass

    if stop_reason is None:
        audit.log(
            "mission.completed",
            summary=f"미션 완료 — {title_text} (6/{max_turns}턴 · ${total_cost})",
            actor_type="worker", entity_type="conversations", entity_id=conversation_id,
            severity="info",
            details={"mission_id": mission_id, "turns_completed": turns_completed,
                     "total_cost_usd": float(total_cost), "proposal_id": (proposal or {}).get("id"),
                     "approval_id": (approval or {}).get("id")},
            occurred_at=now,
        )
    elif failed_turn is not None:
        # 실패 보고 시스템 메시지 (대통령 피드에 남긴다 — 문서 §4.7)
        try:
            db.insert_message(
                conversation_id, sender_type="system", message_type="system_event",
                turn_no=0, content=f"미션이 T{failed_turn} 에서 중단되었습니다 — 사유: {stop_reason}",
            )
        except Exception:
            pass

    return {
        "mode": "live",
        "live": True,
        "profile": profile,
        "llm_called": llm_calls > 0,
        "llm_calls": llm_calls,
        "db_connected": True,
        "generated_at": _now_iso(now),
        "mission_id": mission_id,
        "conversation_id": conversation_id,
        "mission_task_id": mission_task["id"],
        "president_message_id": president_msg.get("id"),
        "title": title_text,
        "max_turns": max_turns,
        "turns": turn_records,
        "summary": {
            "turns_completed": sum(1 for r in turn_records if r["status"] == "succeeded"),
            "turns_attempted": len(turn_records),
            "stop_reason": stop_reason,
            "failed_turn": failed_turn,
            "completed_all_turns": completed_all,
            "total_cost_usd": float(total_cost),
            "total_prompt_tokens": total_prompt_tokens,
            "total_completion_tokens": total_completion_tokens,
            "max_usd_cap": _usd(_dec(max_usd)) if max_usd is not None else None,
            "remaining_cap_usd": _usd(remaining_cap) if remaining_cap is not None else None,
            "proposal_id": (proposal or {}).get("id"),
            "approval_id": (approval or {}).get("id"),
            "approval_status": (approval or {}).get("status"),
            "t4_verdict": t4_verdict,
        },
        "proposal": proposal,
        "approval": approval,
        "audit_events": audit.actions(),
        "note": "모든 턴은 guarded_llm_call() 가드를 통과한 실제 LLM 호출 결과만 저장했습니다. 현실 실행(계약·발주·게시·결제)은 대통령이 사람으로 진행합니다.",
    }


# ────────────────────────────────────────────────────────────────────────
# 승인/반려 게이트
# ────────────────────────────────────────────────────────────────────────

def decide_approval(
    db: SupabaseDB,
    approval_id: str,
    *,
    decision: str,
    president: Any,
    reason: str | None = None,
    now: datetime | None = None,
    settings: Settings | None = None,
    audit: AuditLogger | None = None,
    embedding_client: Any | None = None,
) -> dict:
    """대통령 승인/반려 — approvals.status 갱신(결정 후 불변).

    같은 UPDATE 로 DB 트리거 fn_approvals_after_decision 이
      · proposals.status 를 approved/rejected 로 동기화하고
      · audit_logs('approval.approved' | 'approval.rejected') 를 남긴다.
    트리거가 없는 환경(구버전)에서도 일관되게 남도록, 아직 동기화되지 않았으면 워커가 한 번 더 반영한다.

    3단계: 반려(rejected)된 경우 사유를 팀 기억(feedback)으로 저장한다 —
      `tools.memory.save_feedback_memory()` (EMBEDDING_ENABLED=false 면 텍스트만, 임베딩 실패여도 결정은 그대로).
    """
    user_id = getattr(president, "user_id", None)
    if not user_id:
        raise MissionError("대통령 사용자 id 가 없습니다", code="president_required", status_code=401)
    now = now or datetime.now(timezone.utc)
    approval = db.decide_approval(approval_id, decision=decision, user_id=user_id, reason=reason, now=now)
    normalized = approval.get("status")
    proposal = db.get_proposal(approval["proposal_id"]) if approval.get("proposal_id") else None
    if proposal is not None and normalized in ("approved", "rejected") and proposal.get("status") != normalized:
        try:
            proposal = db.update_proposal(proposal["id"], {
                "status": normalized,
                "decided_at": proposal.get("decided_at") or _now_iso(now),
            })
        except Exception:
            proposal = db.get_proposal(approval["proposal_id"]) or proposal
    can_execute = False
    if proposal is not None:
        try:
            can_execute = bool(db.can_execute_reality(proposal["id"]))
        except Exception:
            can_execute = False

    # ── 3단계: 승인 반려 사유 → 팀 기억(feedback) ──
    feedback_memory: dict | None = None
    if normalized == "rejected":
        agent_id = (proposal or {}).get("proposed_by_agent_id") or approval.get("requested_by_agent_id")
        try:
            feedback_memory = save_feedback_memory(
                db, (proposal or {}).get("id") or approval.get("proposal_id"), agent_id, reason,
                mission_id=(proposal or {}).get("mission_id") or approval.get("mission_id"),
                approval_id=approval.get("id"),
                title=(proposal or {}).get("title") or approval.get("title"),
                actor_user_id=user_id, settings=settings, audit=audit or AuditLogger(db),
                embedding_client=embedding_client, now=now,
            )
        except Exception as e:  # 반려 결정은 이미 저장됐다 — 기억 저장 실패가 결정을 막지 않는다
            feedback_memory = {"saved": False, "reason": "feedback_save_failed", "error": str(e)[:200]}

    audit_events = [f"approval.{normalized}"]
    if feedback_memory is not None and feedback_memory.get("saved"):
        audit_events.append("memory.saved")
    return {
        "approval": approval,
        "proposal": proposal,
        "decision": normalized,
        "decided_by_user_id": user_id,
        "can_execute_reality": can_execute,
        "feedback_memory": feedback_memory,
        "audit_events": audit_events,
        "note": (
            "proposals.status 동기화와 감사 로그(approval.*)는 DB 트리거 fn_approvals_after_decision 이 기록합니다. "
            "can_execute_reality 는 reality_execution 승인이 없으면 false — 현실 실행은 대통령이 사람으로 진행합니다."
            + (" 반려 사유는 ai_memories(feedback·team)에 저장되어 다음 미션의 기억 검색에 참고됩니다."
               if normalized == "rejected" else "")
        ),
    }
