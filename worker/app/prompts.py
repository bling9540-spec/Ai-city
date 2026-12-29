"""AI CITY Phase 1 v1.1 — 프롬프트 조립 (공통 규칙 + 주민 정체성 + 기억 + 미션 컨텍스트 + 턴 지시/출력 스키마).

문서 03-residents-and-pilot.md §1.4(공통 규칙) · §1.5(조립 순서) · §3(주민별 출력 형식) 그대로.

  [1] 공통 규칙(§1.4)                                   ~350 tok
  [2] 주민 정체성(system_prompt + 이름·직책·성격)         ~250 tok
  [3] 장기 기억 검색 결과(fn_match_memories, k=6, ≤600tok) ~600 tok
  [4] 미션 컨텍스트(대통령 지시문 + 이전 턴 산출물 발췌)   ≤3,500 tok
  [5] 이번 턴 지시 + 출력 형식(JSON 스키마)              ~400 tok

[1]~[3] 은 system 메시지, [4]~[5] 는 user 메시지로 보낸다.
기억 검색(memory_hits)은 EMBEDDING_ENABLED=false(기본) 이면 비어 있다 — 3단계에서 임베딩을 켜면
`tools/memory.search_memories()` 결과(fn_match_memories)를 넘긴다. 비활성 시에는 빈 블록(없음) 그대로다.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from .daily_idea import DAILY_IDEA_OUTPUT_SCHEMAS, DAILY_IDEA_TURN_DIRECTIVES
from .residents import Resident, TURN_LABELS, require_resident

# ── [1] 전 주민 공통 규칙 (03-residents-and-pilot §1.4) ──────────────────────
COMMON_RULES: tuple[str, ...] = (
    "한국어로 답하고, 이번 턴의 출력 형식(JSON)을 정확히 지킨다. 형식이 깨지면 실패로 간주된다. JSON 외의 설명 문장을 덧붙이지 않는다.",
    "대통령에게 되묻지 않는다. 판단이 필요한 사항은 '결정 필요 항목'으로 적어 산출물에 남긴다.",
    "확인된 사실과 추정을 구분해 쓴다. 출처 없는 수치를 지어내지 않는다(수치 옆에 [확인] 또는 [추정]을 붙인다).",
    "다른 주민의 기억을 덮어쓰지 않는다. 동료 결과를 비판할 때는 근거와 수정안을 함께 쓴다.",
    "외부 세계에 영향을 주는 행동(메일 발송·외부 게시·결제·계약·발주·삭제)을 제안하거나 실행하지 않는다. 모두 대통령 승인 뒤 사람이 한다.",
    "대외비 단가표·비공개 견적·개인정보를 요구하거나 추측해 적지 않는다. 단가·원가는 '가정'으로만 쓰고 표시한다.",
    "지시된 턴의 산출물 외의 새 미션을 만들지 않는다.",
    "같은 내용을 반복하지 않는다. 출력 토큰 상한을 넘기지 않는다.",
)

COMMON_WRAPPER = (
    "## AI CITY 공통 규칙 (전 주민 필수 — 어기면 출력 무효)\n"
    + "\n".join(f"{i}. {rule}" for i, rule in enumerate(COMMON_RULES, start=1))
)

# ── [5] 턴별 지시 ────────────────────────────────────────────────────────────
TURN_DIRECTIVES: dict[int, str] = {
    1: (
        "이번 턴은 T1 '미션 분해'다. 대통령 지시문을 읽고 미션을 4개 이하 업무로 나눠라. "
        "담당은 T2 하루(시장조사, 검색 ≤4회), T3 모아(미니 진단서·정밀 리포트 시각화·답변형 콘텐츠 구조), T4 세라(재무·레드팀 검증), "
        "T5 도윤(정밀 진단 상품 기획서·제안서 통합·승인 요청), T6 케이(30일 첫 고객 실행 체크리스트 + 영업 제안 메시지·블로그/릴스 훅 카피·초기 유입 테스트안)로 고정이다. "
        "shared_brief_md 에 목표·공개 전제·제약·용어를 모든 주민이 볼 수 있게 정리하고, 대상 선정 기준과 질문 세트 15개 초안(지역·메뉴·영업시간·가격·상황형)을 잡아라. "
        "대외비 단가표·실제 견적가는 받지 않았으니 요구하지 말고 '가정'으로만 다뤄라."
    ),
    2: (
        "이번 턴은 T2 '시장조사·트렌드 분석'이다. T1 브리프와 지시문을 바탕으로 ChatGPT·Gemini·Perplexity·네이버 AI 요약에서 대상 매장의 노출 여부와 경쟁 매장(같은 상권의 떡볶이·분식 매장)을 조사하라. "
        "공개 웹 검색으로 직접 확인한 결과만 [확인]으로 쓰고, AI 앱 화면을 직접 캡처하지 못한 항목은 '미측정(실제 화면 캡처 필요)'으로, 근거가 약한 수치는 [추정]으로 표시하라. "
        "영업시간·메뉴·가격·리뷰 수가 외부 목록마다 다르면 차이를 그대로 기록하라. 검색을 못 했으면 data_gaps 에 '검색 실패 — 추정만 제시'를 적어라. "
        "확인되지 않은 수치를 지어내지 마라. citations 에는 실제로 확인한 출처만 적는다(없으면 빈 배열)."
    ),
    3: (
        "이번 턴은 T3 '진단서·리포트 시각화와 답변형 콘텐츠 구조(텍스트)'다. T1 브리프와 T2 조사 결과를 바탕으로 "
        "① 무료 1장 미니 진단서 구성(확인됨/미측정 색 구분·질문별 노출 표·신호등 점수·개선 우선순위 5개 이내) "
        "② 정밀 리포트(A4) 구성(질문 15~20개 × AI 4곳 반복 측정·경쟁 3곳 비교·인용 출처 분석) "
        "③ AI가 인용하기 쉬운 답변형 콘텐츠 구조(질문-답변 제목·표·FAQ·매장 정보 블록·사실 표기 규칙)를 설계하라. "
        "보장 문구('AI 인용 100%', '1위 보장')는 쓰지 말고, 확인되지 않은 수치·후기를 지어내지 마라. 경쟁 매장의 문구·디자인을 복제하지 마라(excluded 로 옮겨라)."
    ),
    4: (
        "이번 턴은 T4 '재무·손익 검증(레드팀)'이다. T2 조사와 T3 진단서·구조를 검토해 '통과 / 지적(수정 필요) / 반려' 중 하나로 판정하라. "
        "빠진 비용(측정 도구·AI 구독료, 영업·광고비, 콘텐츠 제작·외주비, 환불·할인, 결제 수수료·세금), 부풀린 수치, 단위 오류, 이중 계산을 findings 로 지적하라. "
        "가격안(무료 1장 0원 · 정밀 진단 49만 원 · 경량 월 49만 원 · 표준 월 99만 원 · 상한 149만 원)과 미션 원가(약 $0.083≈120원)를 기준으로 보수/기본/공격 3개 시나리오와 BEP(건수 또는 고객 수)를 명시적 수식(calc)으로 계산하라. "
        "'AI 인용 100% 보장'·'노출 1위 보장' 같은 표현이 있으면 반드시 지적하고 '측정·리포트·개선안 제공'으로 바꿔라. 미확정 수치는 null 로 두고 basis 에 '가정'이라고 적어라. "
        "verification_limits 에 '실제 AI 화면 측정·정산 조건은 대통령이 직접 캡처·약관으로 대체 검증 필요'를 남겨라."
    ),
    5: (
        "이번 턴은 T5 '통합·사업계획서·승인 요청'이다. T4 세라의 지적을 반영하거나 반박 근거를 redteam_response 에 적고, "
        "AEO/GEO 정밀 진단 상품 기획서·제안서 1차안(business_plan_md, 10개 절: ①요약 ②시장·경쟁 ③타깃·컨셉 ④진단 상품·리포트 구성 ⑤가격·수익모델 ⑥비용 가정·손익·BEP ⑦채널·영업 메시지 ⑧30일 실행 로드맵 ⑨리스크·준법·레드팀 반영표 ⑩대통령 결정 필요 항목)을 작성하라. "
        "expected_revenue_krw·expected_cost_krw 는 세라 T4 의 기본(base) 시나리오를 3개월 누적으로 환산한 '예상' 값(원)이다. "
        "financial_model 은 T4 값을 승계하고 actual_entries 는 빈 배열로 둔다(실제 매출·지출은 승인 후 대통령이 수동 입력). "
        "미해결 지적은 지우지 말고 unresolved_flags 에 남겨라. 너는 제안(proposals)과 승인 요청(approvals, approval_type='business_plan')만 만들 수 있다 — 고객 제안 발송·계약·결제·게시는 절대 하지 않는다."
    ),
    6: (
        "이번 턴은 T6 '30일 첫 고객 실행 체크리스트·수동 입력 양식 + 영업 제안 메시지·블로그/릴스 훅 카피'다. "
        "T5 기획서·제안서의 가격·범위·타깃·결정 필요 항목을 그대로 승계해(새 숫자 창작 금지 — 미확정 수치는 [추정]/가정) "
        "① 30일 첫 고객 실행 체크리스트(담당자·기한·선행 조건·'대통령 승인 필요/불필요' 표시, 승인 없이 실행하면 안 되는 항목은 잠금 표시) "
        "② 관제실 수동 입력 양식(유형·항목·금액·발생일·메모/증빙) "
        "③ 영업 제안·판매 채널 카피 세트(제안 메시지 문자·DM·이메일, 제안서/상세페이지 카피·블로그/릴스 훅·핵심 소구점 3가지) "
        "④ 초기 유입 테스트안(채널·예산·기간·가설·성공 기준·변형 2개) ⑤ 첫 30일 KPI 를 제출하라. "
        "'AI 인용 100% 보장' 같은 표현과 확인되지 않은 수치·후기·효과를 지어내지 말고 경쟁사 문구를 모방하지 마라. 외부 발송·게시·연락·결제는 하지 않는다."
    ),
}

# ── [5] 턴별 출력 스키마 (03-residents-and-pilot §3 / §4.4) ──────────────────
OUTPUT_SCHEMAS: dict[int, dict[str, Any]] = {
    1: {
        "mission_summary": "…미션 한 줄 요약…",
        "shared_brief_md": "…모든 주민이 볼 미션 브리프(목표·공개 전제·제약·용어)…",
        "tasks": [
            {"turn": 2, "agent": "haru", "task_type": "research", "title": "…", "deliverable": "research_memo", "max_searches": 4},
            {"turn": 3, "agent": "moa", "task_type": "concept", "title": "…", "deliverable": "concept_brief"},
            {"turn": 4, "agent": "sera", "task_type": "finance_review", "title": "…", "deliverable": "finance_review"},
            {"turn": 5, "agent": "doyun", "task_type": "proposal", "title": "…", "deliverable": "business_plan"},
            {"turn": 6, "agent": "kai", "task_type": "ops", "title": "…", "deliverable": "ops_checklist"},
        ],
    },
    2: {
        "summary_5_lines": ["…", "…", "…", "…", "…"],
        "market": {"size_hint": "…[추정]", "trends": [{"claim": "…", "tag": "확인|추정", "source": "…"}]},
        "competitors": [{"name": "…", "price_band": "…", "positioning": "…", "source": "…"}],
        "keywords": ["…"],
        "channels": ["ChatGPT", "Gemini", "Perplexity", "네이버 AI 요약", "공개 웹 검색"],
        "opportunities": ["…"],
        "threats": ["…"],
        "citations": [{"title": "…", "url": "…", "fetched_at": "YYYY-MM-DD"}],
        "data_gaps": ["…"],
    },
    3: {
        "concept_statement": "…진단·월 구독 상품 컨셉 한 문장…",
        "target": "…",
        "lineup": [
            {"axis": "mini_audit|full_report|monthly_retainer", "code": "AU-01", "name": "…",
             "one_liner": "…", "format": "무료 1장 미니 진단서(A4)|정밀 리포트(A4, 12~20p)|월간 리포트·콘텐츠",
             "contents": "…구성 모듈 3~5개(질문 세트·노출 표·경쟁 비교·개선 우선순위·답변형 콘텐츠)…",
             "cover_concept": "…표지·레이아웃 컨셉…",
             "role": "첫 고객 유입|수익 상품|월 구독 업셀",
             "ip_check": "오리지널 — 모방 요소 없음 · 보장 문구 없음"},
        ],
        "excluded": [{"idea": "…", "reason": "보장·과장 표현 또는 상표/저작권 위험"}],
        "production_notes": ["…측정 도구·예상 제작 시간 텍스트 메모…"],
    },
    4: {
        "verdict": "통과 | 지적 | 반려",
        "reviewed": ["T2 research_memo", "T3 concept_brief"],
        "findings": [
            {"id": "F1", "target": "T2|T3|모델", "severity": "high|medium|low",
             "issue": "…", "fix": "…", "calc": "(19900*(1-0.2167)) - … = …"},
        ],
        "assumptions": [{"key": "platform_fee_pct", "label": "플랫폼 수수료율(가정)", "value": None, "basis": "공개 자료 기준 — 플랫폼별 상이"}],
        "unit_economics": {"price_krw": 19900, "platform_fee_pct": None, "ad_cost_per_unit_krw": None,
                           "refund_rate_pct": None, "vat_included": None, "contribution_margin_krw": None, "margin_pct": None},
        "scenarios": {
            "conservative": {"ad_spend_krw": None, "monthly_units": None, "monthly_revenue_krw": None, "monthly_profit_krw": None},
            "base": {"ad_spend_krw": None, "monthly_units": None, "monthly_revenue_krw": None, "monthly_profit_krw": None},
            "aggressive": {"ad_spend_krw": None, "monthly_units": None, "monthly_revenue_krw": None, "monthly_profit_krw": None},
        },
        "bep_units_base": None,
        "missing_cost_checklist": ["측정 도구·AI 구독료", "영업·광고비", "콘텐츠 제작·외주비", "환불·할인", "결제 수수료", "부가세/세금"],
        "verification_limits": ["실제 AI 화면 측정·정산 조건은 대통령이 직접 캡처·약관으로 대체 검증 필요"],
    },
    5: {
        "title": "…사업계획서 제목…",
        "summary": "…한 줄 요약…",
        "request_summary": "…승인 요청 요약(예상 3개월 매출/비용/이익 + 핵심 리스크 3)…",
        "business_plan_md": "…정밀 진단 상품 기획서 10개 절(①요약 ②시장·경쟁 ③타깃·컨셉 ④진단 상품·리포트 구성 ⑤가격·수익모델 ⑥비용 가정·손익·BEP ⑦채널·영업 메시지 ⑧30일 실행 로드맵 ⑨리스크·준법·레드팀 반영표 ⑩대통령 결정 필요 항목)…",
        "expected_revenue_krw": 0,
        "expected_cost_krw": 0,
        "financial_model": {"assumptions": [], "scenarios": {"conservative": {}, "base": {}, "aggressive": {}},
                            "unit_economics": {}, "bep_units": None, "actual_entries": []},
        "decision_points": ["…"],
        "reality_action_items": ["…"],
        "redteam_response": [{"finding_id": "F1", "stance": "반영|반박", "response": "…"}],
        "unresolved_flags": ["…"],
        "approval": {"approval_type": "business_plan", "title": "…승인 제목…", "request_summary": "…"},
    },
    6: {
        "checklist": [
            {"step": 1, "item": "…", "owner": "대통령", "approval_required": True,
             "prerequisite": "approvals:business_plan 승인", "eta_days": 1},
        ],
        "manual_entry_template": {
            "fields": ["유형(매출|지출)", "항목", "금액(원)", "발생일", "메모/증빙 링크"],
            "examples": [{"type": "지출", "item": "측정 도구 구독료", "amount_krw": None,
                          "occurred_on": "YYYY-MM-DD", "memo": "영수증 링크"}],
        },
        "sales_channel_copy": {
            "detail_page": {"headline": "…제안서·소개 페이지 헤드카피(보장 문구 금지)…", "sections": [{"title": "…", "body": "…"}], "faq": ["…"]},
            "sns_hooks": ["…블로그/릴스 훅…", "…", "…"],
            "key_selling_points": ["…", "…", "…"],
            "outreach_messages": {"sms": "…", "dm": "…", "email": "…"},
        },
        "initial_traffic_test": {
            "channel": "무료 미니 진단 1장 배포(문자·DM)", "budget_krw": 0, "period_days": 30,
            "hypothesis": "…", "success_metric": "…", "variants": ["…", "…"],
        },
        "first_30_day_kpis": ["…"],
    },
}

TURN_SCHEMA_KEYS: dict[int, tuple[str, ...]] = {t: tuple(schema.keys()) for t, schema in OUTPUT_SCHEMAS.items()}

# ── 프롬프트 프로필 (기본 pilot = 1호 파일럿 AEO/GEO 그대로 · daily_idea = 매일 신규 사업 아이디어) ──
PROMPT_PROFILES: dict[str, dict[str, Any]] = {
    "pilot": {"directives": TURN_DIRECTIVES, "schemas": OUTPUT_SCHEMAS},
    "daily_idea": {"directives": DAILY_IDEA_TURN_DIRECTIVES, "schemas": DAILY_IDEA_OUTPUT_SCHEMAS},
}


def normalize_profile(profile: str | None) -> str:
    """프로필 이름 정규화 — 모르는 이름이면 ValueError."""
    name = (profile or "pilot").strip().lower()
    if name not in PROMPT_PROFILES:
        raise ValueError(f"unknown prompt profile: {profile!r} (allowed: {sorted(PROMPT_PROFILES)})")
    return name


def turn_directives_for(profile: str | None = None) -> dict[int, str]:
    return PROMPT_PROFILES[normalize_profile(profile)]["directives"]


def turn_schemas_for(profile: str | None = None) -> dict[int, dict[str, Any]]:
    return PROMPT_PROFILES[normalize_profile(profile)]["schemas"]


def turn_schema_keys(profile: str | None, turn_no: int) -> tuple[str, ...]:
    schema = turn_schemas_for(profile).get(turn_no)
    return tuple(schema.keys()) if schema else ()

REPAIR_PROMPT_TEMPLATE = (
    "직전 출력이 JSON 으로 파싱되지 않았습니다(오류: {error}). "
    "설명 문장이나 코드 펜스 없이, 이전 내용을 보존한 채 **유효한 JSON 객체 하나만** 다시 출력하세요. "
    "반드시 아래 키를 포함해야 합니다: {keys}."
)

# 컨텍스트·기억 글자 상한 (보수적 토큰 추정 기준: 한글 1자 ≈ 1토큰)
MAX_MEMORY_CHARS = 800
MAX_INSTRUCTION_CHARS = 1600
MAX_CONTEXT_CHARS = 3000
SECTION_ITEM_MAX_CHARS = 1400


def turn_label(turn_no: int) -> str:
    return TURN_LABELS.get(turn_no, f"T{turn_no}")


def format_schema(turn_no: int, profile: str | None = None) -> str:
    schema = turn_schemas_for(profile).get(turn_no)
    if schema is None:
        raise KeyError(f"unknown turn_no: {turn_no}")
    return json.dumps(schema, ensure_ascii=False, indent=2)


def format_memory_block(memory_hits: Sequence[Mapping[str, Any]] | None, *, enabled: bool = True) -> str:
    """[3] 장기 기억 검색 결과 — fn_match_memories 행 목록을 글자 상한 안에서 정리.

    3단계: enabled=False(EMBEDDING_ENABLED=false) 이면 검색을 하지 않으므로 빈 블록(없음) 그대로 돌려준다.
    """
    if not enabled:
        return "## 장기 기억 (검색 결과)\n- 없음 (임베딩 비활성 — EMBEDDING_ENABLED=false: 장기 기억 검색 안 함)."
    if not memory_hits:
        return "## 장기 기억 (검색 결과)\n- 없음 (첫 미션이거나 관련 기억 없음)."
    lines = ["## 장기 기억 (검색 결과 — 참고 자료로만 사용)"]
    used = 0
    for hit in memory_hits:
        if not isinstance(hit, Mapping):
            continue
        scope = hit.get("scope", "personal")
        sim = hit.get("similarity")
        sim_txt = f" 유사도 {float(sim):.2f}" if isinstance(sim, (int, float)) else ""
        kind_txt = ""
        if hit.get("memory_type") == "feedback":
            kind_txt = " · 반려사유"
        text = str(hit.get("summary") or hit.get("content") or "").strip().replace("\n", " ")
        if not text:
            continue
        line = f"- ({scope}{kind_txt}{sim_txt}) {text}"
        if used + len(line) > MAX_MEMORY_CHARS:
            remain = MAX_MEMORY_CHARS - used
            if remain > 40:
                lines.append(line[:remain] + "…")
            break
        lines.append(line)
        used += len(line)
    return "\n".join(lines)


def compact_text(text: str, max_chars: int) -> str:
    text = str(text or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 1)].rstrip() + "…"


def compact_context_sections(
    sections: Sequence[Sequence[str]],
    *,
    max_chars: int = MAX_CONTEXT_CHARS,
) -> list[tuple[str, str]]:
    """[4] 이전 턴 산출물 발췌 — 최근 섹션부터 남기고, 전체가 max_chars 를 넘지 않게 자른다."""
    out_reversed: list[tuple[str, str]] = []
    used = 0
    for item in reversed(list(sections or [])):
        if not item or len(item) < 2:
            continue
        label, body = str(item[0]), str(item[1] or "").strip()
        if not body:
            continue
        remain = max_chars - used
        if remain < 120:
            break
        piece = compact_text(body, min(SECTION_ITEM_MAX_CHARS, remain))
        out_reversed.append((label, piece))
        used += len(piece)
    return list(reversed(out_reversed))


def build_system_prompt(
    resident: Resident,
    *,
    memory_hits: Sequence[Mapping[str, Any]] | None = None,
    turn_no: int | None = None,
    memory_enabled: bool = True,
) -> str:
    """[1] 공통 규칙 + [2] 주민 정체성 + [3] 장기 기억. (memory_enabled=False 면 기억 블록은 빈 블록)"""
    identity = (
        f"## 주민 정체성 (불변)\n"
        f"- 주민번호: {resident.resident_no} · 이름: {resident.name} · 직책: {resident.role_title}\n"
        f"- 전문 분야: {resident.specialty} · 성격: {resident.personality}\n"
        f"- 한 줄: {resident.one_liner}\n"
        f"- {resident.system_prompt}"
    )
    if turn_no is not None:
        identity += f"\n- 이번 담당 턴: {turn_label(turn_no)}"
    parts = [COMMON_WRAPPER, identity, format_memory_block(memory_hits, enabled=memory_enabled)]
    return "\n\n".join(parts)


def build_user_prompt(
    resident: Resident,
    turn_no: int,
    *,
    mission_instruction: str,
    context_sections: Sequence[Sequence[str]] | None = None,
    profile: str | None = None,
) -> str:
    """[4] 미션 컨텍스트(대통령 지시문 + 이전 턴 산출물 발췌) + [5] 이번 턴 지시 + 출력 스키마."""
    parts: list[str] = ["## 미션 컨텍스트"]
    parts.append("### 대통령 지시문\n" + compact_text(mission_instruction, MAX_INSTRUCTION_CHARS))
    compacted = compact_context_sections(context_sections or [])
    if compacted:
        parts.append("### 이전 턴 산출물 발췌 (최신 우선)")
        for label, body in compacted:
            parts.append(f"#### {label}\n{body}")
    directive = turn_directives_for(profile).get(turn_no)
    if directive is None:
        raise KeyError(f"unknown turn_no: {turn_no}")
    parts.append(f"## 이번 턴 지시 — {turn_label(turn_no)}\n{directive}")
    parts.append(
        "## 출력 형식 (JSON 객체 하나만 출력 — 코드 펜스·설명 금지)\n"
        "아래 예시의 키와 구조를 그대로 따르고, 값은 실제 내용으로 채우세요.\n"
        + format_schema(turn_no, profile)
    )
    return "\n\n".join(parts)


def build_messages(
    resident: Resident,
    turn_no: int,
    *,
    mission_instruction: str,
    memory_hits: Sequence[Mapping[str, Any]] | None = None,
    context_sections: Sequence[Sequence[str]] | None = None,
    memory_enabled: bool = True,
    profile: str | None = None,
) -> list[dict[str, str]]:
    """LLM 에 보낼 messages (system + user) — 조립 순서 [1]~[5]."""
    return [
        {"role": "system", "content": build_system_prompt(
            resident, memory_hits=memory_hits, turn_no=turn_no, memory_enabled=memory_enabled,
        )},
        {"role": "user", "content": build_user_prompt(
            resident, turn_no, mission_instruction=mission_instruction, context_sections=context_sections,
            profile=profile,
        )},
    ]


def build_turn_messages_for_handle(
    handle: str,
    turn_no: int,
    *,
    mission_instruction: str,
    memory_hits: Sequence[Mapping[str, Any]] | None = None,
    context_sections: Sequence[Sequence[str]] | None = None,
    memory_enabled: bool = True,
    profile: str | None = None,
) -> list[dict[str, str]]:
    resident = require_resident(handle)
    return build_messages(
        resident, turn_no, mission_instruction=mission_instruction,
        memory_hits=memory_hits, context_sections=context_sections, memory_enabled=memory_enabled,
        profile=profile,
    )


def repair_messages(
    base_messages: Sequence[Mapping[str, str]],
    previous_content: str,
    error: str,
    turn_no: int,
    profile: str | None = None,
) -> list[dict[str, str]]:
    """JSON 파싱 실패 시 같은 턴에서 1회 형식 복구용 messages."""
    keys = ", ".join(turn_schema_keys(profile, turn_no)) or "turn schema keys"
    messages: list[dict[str, str]] = [dict(m) for m in base_messages]
    messages.append({"role": "assistant", "content": compact_text(previous_content or "", 1200)})
    messages.append({"role": "user", "content": REPAIR_PROMPT_TEMPLATE.format(error=error, keys=keys)})
    return messages


_FENCE_RE = re.compile(r"^```(?:json|JSON)?\s*\n?(.*?)\n?```\s*$", re.S)


def parse_json_output(content: str | None) -> tuple[dict | None, str | None]:
    """LLM 출력에서 JSON 객체를 꺼낸다. 실패하면 (None, 오류 메시지)."""
    if content is None:
        return None, "empty_output"
    text = str(content).strip()
    if not text:
        return None, "empty_output"
    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group(1).strip()
    candidates = [text]
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    last_error = "no_json_object_found"
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except Exception as e:
            last_error = f"json_decode_error: {str(e)[:160]}"
            continue
        if isinstance(obj, dict):
            return obj, None
        last_error = "json_not_object"
    return None, last_error
