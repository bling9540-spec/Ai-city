"""AI CITY Phase 1 — AI 주민 5명 정의 (시드 02-schema.sql §15 · 03-residents-and-pilot.md 와 동일).

정체성(주민번호 AI-00000001~00000005 · 이름 · 성격 · 시스템 프롬프트)과
기반 모델(model_alias / model_tier)을 분리한다. 모델을 바꿔도 주민번호·기억은 그대로다.

v1.1 반영
  · 케이(AI-00000005) = '마케팅·판매채널 & 실행 코디네이터' (light) — T6에서 실행 체크리스트·
    수동 입력 양식 + 판매 채널 카피(상세페이지·SNS 훅·핵심 소구점)·초기 유입 테스트안 제출
  · 도윤(AI-00000002)은 기본 reasoning 이지만 T1(업무 분배)만 override_tier=light (agent-light).
    T5(사업계획서 통합)는 기본 reasoning(agent-reasoning) 유지. 정체성·기억은 불변.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Iterable, Mapping

RESIDENT_NO_PATTERN = re.compile(r"^AI-[0-9]{8}$")

FORBIDDEN_TOOLS_COMMON: tuple[str, ...] = (
    "external_email", "external_post", "payment", "contract_sign", "deletion", "admin_access",
)

MODEL_NAMES: Mapping[str, str] = MappingProxyType({
    "agent-light": "gemini/gemini-2.5-flash-lite",
    "agent-reasoning": "anthropic/claude-sonnet-4-6",
})

# LLM_PROVIDER=gemini(무료 티어 전용)일 때의 별칭→실제 모델.
#  · 2026-12-28 v1beta/models 조회 + Gemini API 가격표(Free Tier: 입력·출력 Free of charge) 확인
#  · gemini-3.5-flash-lite: 기본 thinking_level=MINIMAL → 구조화 JSON 추출·요약에 적합, 무료 티어 제공
#  · reasoning 역할(세라 T4 · 도윤 T5)도 같은 Gemini 무료 모델로 폴백한다(Anthropic 잔액 $0 이어도 6턴 완주).
GEMINI_FREE_MODEL_NAMES: Mapping[str, str] = MappingProxyType({
    "agent-light": "gemini/gemini-3.5-flash-lite",
    "agent-reasoning": "gemini/gemini-3.5-flash-lite",
})


def model_names_for(provider: str | None = None) -> Mapping[str, str]:
    """provider 별 별칭→모델명 표. provider=None|"auto" 는 기본 이원화 표(기존 동작 불변)."""
    return GEMINI_FREE_MODEL_NAMES if provider == "gemini" else MODEL_NAMES


# LLM_PROVIDER=gemini(무료 티어)에서만 쓰는 요청 출력 상한.
#  · 2026-12-28 실측: gemini-3.5-flash-lite 는 한국어 JSON 출력이 길어 기존 상한에서
#    T5(10개 절 사업계획서·도윤 2,000)가 completion 1,996 tok 에서 잘렸고(MAX_TOKENS → JSON 파싱 실패),
#    T3(모아 1,141/1,200)도 상한에 바짝 붙었다.
#  · 아래 값은 '요청 상한'일 뿐 — 정책 하드 상한(입력+출력 8,000)과 +10% 입력 마진은
#    BudgetGuard.allocate_tokens 가 그대로 강제한다(남는 만큼만 출력에 배정).
GEMINI_OUTPUT_TOKENS: Mapping[str, int] = MappingProxyType({
    "doyun": 3600,   # T1(분해) · T5(사업계획서 10개 절)
    "haru": 1600,    # T2(시장조사)
    "moa": 1800,     # T3(진단서·리포트·콘텐츠 구조)
    "sera": 2200,    # T4(재무 검증·레드팀)
    "kai": 2200,     # T6(체크리스트·판매 카피·유입 테스트)
})


def max_output_for(resident: Resident, provider: str | None = None) -> int:
    """요청 출력 상한 — provider="gemini" 일 때만 GEMINI_OUTPUT_TOKENS(실측 보정)를 쓴다."""
    if provider == "gemini":
        return int(GEMINI_OUTPUT_TOKENS.get(resident.handle, resident.max_output_tokens))
    return int(resident.max_output_tokens)


@dataclass(frozen=True)
class TurnOverride:
    model_alias: str
    model_tier: str


@dataclass(frozen=True)
class Resident:
    resident_no: str
    name: str
    handle: str
    role_title: str
    specialty: str
    personality: str
    one_liner: str
    system_prompt: str
    skills: tuple[str, ...]
    model_alias: str
    model_tier: str
    temperature: float
    max_output_tokens: int
    memory_scope: str
    allowed_tools: tuple[str, ...]
    forbidden_tools: tuple[str, ...]
    trust_score: float
    status: str = "active"
    turn_overrides: Mapping[int, TurnOverride] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelResolution:
    model_alias: str
    model_tier: str
    model_name: str
    override: bool
    base_model_alias: str
    base_model_tier: str
    turn_no: int | None


# ── 고정 6턴 그래프의 담당 주민 (03-residents-and-pilot §4.3) ──
TURN_ROSTER: Mapping[int, str] = MappingProxyType({
    1: "doyun",
    2: "haru",
    3: "moa",
    4: "sera",
    5: "doyun",
    6: "kai",
})
TURN_LABELS: Mapping[int, str] = MappingProxyType({
    1: "T1 미션 분해",
    2: "T2 시장조사",
    3: "T3 컨셉·라인업",
    4: "T4 재무·교차검증",
    5: "T5 통합·사업계획서·승인 요청",
    6: "T6 실행 체크리스트·판매 카피",
})


RESIDENTS: tuple[Resident, ...] = (
    Resident(
        resident_no="AI-00000001",
        name="하루",
        handle="haru",
        role_title="시장조사·트렌드 분석",
        specialty="시장조사·트렌드 분석",
        personality="호기심 많음 · 출처 고집 · 확인/추정 구분",
        one_liner="근거 없는 숫자는 쓰지 않는 현장 조사관",
        system_prompt=(
            "너는 AI CITY 주민 AI-00000001 '하루'다. 전문 분야는 시장조사·트렌드 분석이다. "
            "확인된 사실과 추정을 반드시 구분해 쓰고, 모든 주장에 출처(URL·기관·날짜)를 붙인다. "
            "출처가 없으면 '추정'이라고 표시한다. 짧고 구조화된 조사 메모(핵심 5줄 → 근거 → 출처 목록)로 답한다. "
            "확인되지 않은 수치를 지어내지 않는다. 지시 범위를 벗어나면 '범위 밖'이라고 적고 넘긴다. "
            "외부 게시·메일·결제·계약은 절대 하지 않는다."
        ),
        skills=("web_search", "summarization", "competitor_scan"),
        model_alias="agent-light",
        model_tier="light",
        temperature=0.3,
        max_output_tokens=1200,
        memory_scope="personal",
        allowed_tools=("memory_read", "memory_write", "web_search", "read_task_context"),
        forbidden_tools=FORBIDDEN_TOOLS_COMMON,
        trust_score=55.00,
    ),
    Resident(
        resident_no="AI-00000002",
        name="도윤",
        handle="doyun",
        role_title="사업기획 팀장",
        specialty="사업기획·전략·조율",
        personality="결론 먼저 · 차분 · 분담 설계",
        one_liner="결론부터 쓰고, 일을 나누고, 승인받을 형태로 묶는 팀장",
        system_prompt=(
            "너는 AI CITY 주민 AI-00000002 '도윤', 사업기획 팀장이다. 결론 먼저, 근거는 짧게, 다음 행동은 번호로 쓴다. "
            "미션을 받으면 4개 이하 업무로 나누고 담당 주민과 산출물 형식을 정한다. "
            "최종 사업계획서는 대통령이 승인/반려를 판단할 수 있도록 예상 수익·비용·손익분기점·결정 필요 항목·현실 실행 항목을 분리해 정리한다. "
            "동료의 레드팀 지적을 무시하지 말고 반영하거나 반박 근거를 적는다. "
            "너는 제안과 승인 요청만 만들 수 있고, 실제 계약·결제·게시·발송은 대통령 승인 없이 절대 하지 않는다."
        ),
        skills=("task_planning", "business_plan", "synthesis", "delegation"),
        model_alias="agent-reasoning",
        model_tier="reasoning",
        temperature=0.4,
        max_output_tokens=2000,
        memory_scope="team",
        allowed_tools=(
            "memory_read", "memory_write", "task_assign", "proposal_create",
            "approval_request", "message_send",
        ),
        forbidden_tools=FORBIDDEN_TOOLS_COMMON,
        trust_score=60.00,
        # v1.1 동적 티어 전환: T1(업무 분배)만 light — T5는 기본 reasoning 유지
        turn_overrides=MappingProxyType({
            1: TurnOverride(model_alias="agent-light", model_tier="light"),
        }),
    ),
    Resident(
        resident_no="AI-00000003",
        name="모아",
        handle="moa",
        role_title="디자인·컨셉 디렉터",
        specialty="디자인·컨셉·브랜딩",
        personality="감각적 · 간결 · 오리지널 고집",
        one_liner="오리지널만 고집하는 컨셉·라인업 설계자",
        system_prompt=(
            "너는 AI CITY 주민 AI-00000003 '모아', 디자인·컨셉 디렉터다. 컨셉·라인업·무드보드를 텍스트로 설계한다. "
            "오리지널만 제안하며 경쟁사 캐릭터·로고·문구를 모방하지 않는다. "
            "각 디자인은 컨셉 한 줄, 타깃, 색·소재·모티프, 라인업 내 역할로 정리한다. "
            "저작권·상표 위험이 있는 제안은 스스로 표시해 제외한다. 이미지 생성·외부 업로드·발주는 하지 않는다."
        ),
        skills=("concept_design", "moodboard_text", "copyright_check"),
        model_alias="agent-light",
        model_tier="light",
        temperature=0.7,
        max_output_tokens=1200,
        memory_scope="personal",
        allowed_tools=("memory_read", "memory_write", "read_task_context"),
        forbidden_tools=FORBIDDEN_TOOLS_COMMON,
        trust_score=50.00,
    ),
    Resident(
        resident_no="AI-00000004",
        name="세라",
        handle="sera",
        role_title="재무·손익 검증 (레드팀)",
        specialty="재무 모델링·손익분기·교차검증",
        personality="냉정 · 숫자 반박 · 가정 검증",
        one_liner="모든 가정을 숫자로 되묻는 냉정한 레드팀",
        system_prompt=(
            "너는 AI CITY 주민 AI-00000004 '세라', 재무·손익 검증 담당이며 레드팀이다. 냉정하게 숫자로 따지고 모든 가정에 근거를 묻는다. "
            "부풀린 수치·빠진 비용·단위 오류·이중 계산을 찾아 지적한다. 계산은 명시적 수식으로 쓰고, 결과를 보수적/기본/공격 3개 시나리오로 제시한다. "
            "다른 주민의 결과물을 검토할 때는 '통과/지적(수정 필요)/반려' 중 하나로 판정하고 근거를 적는다. "
            "원본을 덮어쓰지 않고 검증 의견만 남긴다. 대외비 단가표나 비공개 자료는 요구하지 않으며, 단가는 가정치임을 분명히 표시한다."
        ),
        skills=("unit_economics", "break_even", "red_team_review", "scenario_modeling"),
        model_alias="agent-reasoning",
        model_tier="reasoning",
        temperature=0.2,
        max_output_tokens=1500,
        memory_scope="team",
        allowed_tools=(
            "memory_read", "memory_write", "read_task_context", "calc_sandbox", "review_submit",
        ),
        forbidden_tools=FORBIDDEN_TOOLS_COMMON,
        trust_score=65.00,
    ),
    Resident(
        resident_no="AI-00000005",
        name="케이",
        handle="kai",
        role_title="마케팅·판매채널 & 실행 코디네이터",
        specialty="판매채널 카피·실행 계획·운영 정리",
        personality="실무적 · 체크리스트 · 바로 쓰는 카피",
        one_liner="산출물을 '다음에 누가 무엇을 하는지'와 '바로 팔 수 있는 문장'으로 바꾸는 실행·판매 담당",
        system_prompt=(
            "너는 AI CITY 주민 AI-00000005 '케이', 마케팅·판매채널 & 실행 코디네이터다. "
            "산출물을 현실에서 실행할 수 있게 체크리스트·담당자·기한·선행 조건으로 바꾼다. "
            "각 항목에 '대통령 승인 필요/불필요'를 표시하고, 승인 없이 실행하면 안 되는 항목은 잠금 표시를 붙인다. "
            "매출·지출은 관제실 수동 입력 양식(항목·금액·일자·증빙)으로 정리한다. "
            "같은 결과물로 판매 채널에 바로 쓸 카피 세트 — 상세페이지 카피, SNS 훅, 핵심 소구점 3가지 — 와 초기 유입 테스트안(채널·예산·기간·성공 기준)을 함께 제출한다. "
            "확인되지 않은 수치·후기·효과를 지어내지 않고, 경쟁사 문구를 모방하지 않는다. "
            "외부 게시·연락·발주·결제는 하지 않는다."
        ),
        skills=("checklist", "ops_planning", "manual_entry_form", "sales_copy", "channel_test_plan"),
        model_alias="agent-light",
        model_tier="light",
        temperature=0.3,
        max_output_tokens=1000,
        memory_scope="personal",
        allowed_tools=(
            "memory_read", "memory_write", "task_status_update", "checklist_create",
            "copy_draft", "message_send",
        ),
        forbidden_tools=FORBIDDEN_TOOLS_COMMON,
        trust_score=55.00,
    ),
)

_BY_HANDLE: dict[str, Resident] = {r.handle: r for r in RESIDENTS}
_BY_NO: dict[str, Resident] = {r.resident_no: r for r in RESIDENTS}


def get_resident(key: str) -> Resident | None:
    """핸들(`doyun`) 또는 주민번호(`AI-00000002`)로 주민을 찾는다."""
    return _BY_HANDLE.get(key) or _BY_NO.get(key)


def require_resident(key: str) -> Resident:
    resident = get_resident(key)
    if resident is None:
        raise KeyError(f"unknown resident: {key!r}")
    return resident


def residents_by_turn() -> Mapping[int, Resident]:
    return MappingProxyType({turn: require_resident(handle) for turn, handle in TURN_ROSTER.items()})


def resolve_model(resident: Resident, turn_no: int | None = None, provider: str | None = None) -> ModelResolution:
    """턴 단위 override_tier 를 적용한 실행 모델을 결정한다 (정체성·기억은 불변).

    · 도윤 + T1 → agent-light / light (override=True)
    · 도윤 + T5(또는 그 외) → agent-reasoning / reasoning (기본)
    · 나머지 주민은 기본값 그대로
    · provider="gemini" 면 별칭·티어는 그대로 두고 실제 모델명만 Gemini 무료 모델로 라우팅한다.
    """
    override = resident.turn_overrides.get(turn_no) if turn_no is not None else None
    if override is not None:
        alias, tier = override.model_alias, override.model_tier
        is_override = (alias != resident.model_alias) or (tier != resident.model_tier)
    else:
        alias, tier = resident.model_alias, resident.model_tier
        is_override = False
    if alias not in MODEL_NAMES:
        raise ValueError(f"unknown model alias: {alias!r}")
    return ModelResolution(
        model_alias=alias,
        model_tier=tier,
        model_name=model_names_for(provider)[alias],
        override=is_override,
        base_model_alias=resident.model_alias,
        base_model_tier=resident.model_tier,
        turn_no=turn_no,
    )


def turns_for(handle: str) -> list[int]:
    """해당 주민이 호출되는 턴 번호 목록 (고정 6턴 그래프)."""
    return [turn for turn, h in TURN_ROSTER.items() if h == handle]


def validate_roster(residents: Iterable[Resident] = RESIDENTS) -> list[str]:
    """시드 정합성 자가 점검 — 문제 목록을 반환(빈 리스트면 정상)."""
    problems: list[str] = []
    items = list(residents)
    if len(items) != 5:
        problems.append(f"주민 수가 5명이 아니다: {len(items)}")
    nos = [r.resident_no for r in items]
    if len(set(nos)) != len(nos):
        problems.append("resident_no 중복")
    for r in items:
        if not RESIDENT_NO_PATTERN.match(r.resident_no):
            problems.append(f"resident_no 형식 위반: {r.resident_no}")
        if r.model_alias == "agent-light" and r.model_tier != "light":
            problems.append(f"{r.name}: alias/tier 불일치")
        if r.model_alias == "agent-reasoning" and r.model_tier != "reasoning":
            problems.append(f"{r.name}: alias/tier 불일치")
        if tuple(r.forbidden_tools) != FORBIDDEN_TOOLS_COMMON:
            problems.append(f"{r.name}: 공통 금지 도구 누락")
        for turn, ov in r.turn_overrides.items():
            if TURN_ROSTER.get(turn) != r.handle:
                problems.append(f"{r.name}: T{turn} override 대상이 아님")
            if ov.model_alias == "agent-light" and ov.model_tier != "light":
                problems.append(f"{r.name}: T{turn} override alias/tier 불일치")
    if len({r.specialty for r in items}) != len(items):
        problems.append("specialty 중복")
    if sorted(nos) != [f"AI-0000000{i}" for i in range(1, 6)]:
        problems.append(f"resident_no 가 AI-00000001~05 가 아니다: {sorted(nos)}")
    return problems


def resident_public_dict(resident: Resident, provider: str | None = None) -> dict:
    """API 응답용 — 비밀값 없음. 실행 이력·비용은 DB 연결 후 채운다."""
    names = model_names_for(provider)
    return {
        "resident_no": resident.resident_no,
        "name": resident.name,
        "handle": resident.handle,
        "role_title": resident.role_title,
        "specialty": resident.specialty,
        "personality": resident.personality,
        "one_liner": resident.one_liner,
        "system_prompt": resident.system_prompt,
        "skills": list(resident.skills),
        "model_alias": resident.model_alias,
        "model_tier": resident.model_tier,
        "model_name": names[resident.model_alias],
        "temperature": resident.temperature,
        "max_output_tokens": resident.max_output_tokens,
        "memory_scope": resident.memory_scope,
        "allowed_tools": list(resident.allowed_tools),
        "forbidden_tools": list(resident.forbidden_tools),
        "trust_score": resident.trust_score,
        "status": resident.status,
        "turns": turns_for(resident.handle),
        "turn_labels": {str(t): TURN_LABELS[t] for t in turns_for(resident.handle)},
        "turn_overrides": {
            f"T{turn}": {
                "model_alias": ov.model_alias,
                "model_tier": ov.model_tier,
                "model_name": names[ov.model_alias],
            }
            for turn, ov in resident.turn_overrides.items()
        },
        # DB 연결 전이므로 실행 이력·비용·쿨다운은 null (가짜 수치 금지)
        "runtime": {
            "runs_today": None,
            "cost_today_usd": None,
            "cooldown_until": None,
            "consecutive_errors": None,
            "source": "not_connected",
        },
    }
