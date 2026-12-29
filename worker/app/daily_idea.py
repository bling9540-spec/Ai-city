"""AI CITY — 매일 신규 사업 아이디어 미션 프로필 ('daily_idea').

1호 파일럿(AEO/GEO) 고정 프롬프트(prompts.TURN_DIRECTIVES · prompts.OUTPUT_SCHEMAS)를
건드리지 않고, 같은 5명·6턴 그래프(misson_graph)를 새 주제로 돌리기 위한 프로필 표다.

  T1 도윤  미션 분해 → 새 사업 아이디어 후보 3개·추천 1개·업무 분배
  T2 하루  시장조사 → 수요·지불 이유·경쟁·대체재·채널·데이터 공백
  T3 모아  상품·컨셉 설계 → 상품명·라인업·가격안·차별화·제외
  T4 세라  재무·손익 검증(레드팀) → findings·단위 경제성·3시나리오·BEP·리스크
  T5 도윤  통합 → 새 사업 아이디어 기획서·제안서 + 승인 요청 (추천 의견·수익 근거·핵심 질문 1개)
  T6 케이  30일 실행 체크리스트·수동 입력 양식·판매 카피·초기 유입 테스트

각 턴 산출물에는 주민 각자의 '자기 생각(추천 의견)'을 남긴다:
  T1 doyun_opinion · T2 haru_opinion · T3 moa_opinion · T4 sera_opinion · T6 kai_opinion
  → T5 가 recommendation · revenue_rationale · key_question 으로 통합한다.
"""
from __future__ import annotations

# ── [5] 턴별 지시 (daily_idea) ────────────────────────────────────────────────
DAILY_IDEA_TURN_DIRECTIVES: dict[int, str] = {
    1: (
        "이번 턴은 T1 '미션 분해'다. 대통령 지시문을 읽고 ① 지금까지 다룬 주제(제외 목록)와 겹치지 않는 "
        "새 수익형 사업 아이디어 후보 3개를 발굴하라. 각 후보에 이름·한 줄 컨셉·돈을 내는 고객·수익 구조"
        "(월 구독/건당/수수료)·왜 지금 가능한지를 적고, 돈(수익성)·쉬움(초기 자본·첫 매출 기간)·적합도"
        "(대통령 자산 활용)를 각 1~5점으로 매겨라. ② 그중 1개를 추천으로 고르고 추천 이유를 적어라. "
        "③ 추천 아이디어를 T2 하루(시장조사: 수요·경쟁·대체재·수익 근거), T3 모아(상품·가격·브랜드·채널 컨셉), "
        "T4 세라(재무·손익·레드팀 검증), T5 도윤(기획서·제안서·승인 요청), T6 케이(30일 실행 체크리스트·카피·유입 테스트)에 "
        "4개 이하 업무로 나눠라. ④ shared_brief_md에 목표·아이디어 조건·제외 목록·공개 전제·용어와 "
        "T2가 검증할 핵심 질문 5개를 모든 주민이 볼 수 있게 정리하라. ⑤ doyun_opinion에 네 생각"
        "(이 아이디어에 찬성하는 이유, 가장 큰 기회와 가장 큰 위험, 추천 조건)을 3~4문장으로 적어라. "
        "대외비 단가표·실제 견적가는 받지 않았으니 요구하지 말고 '가정'으로만 다뤄라."
    ),
    2: (
        "이번 턴은 T2 '시장조사·수요 근거'다. T1이 고른 추천 아이디어에 대해 ① 시장 규모·성장 힌트 "
        "② 타깃 고객이 실제로 돈을 쓰는 지점(지불 이유·예산·대체재 비용) ③ 경쟁·대체재 3~5개(이름·가격대·포지셔닝) "
        "④ 검색 키워드와 고객이 모이는 채널 ⑤ 기회·위협 ⑥ 데이터 공백을 정리하라. "
        "이 환경에는 웹 검색 도구가 연결돼 있지 않으니, 공개적으로 널리 알려진 사실만 [확인], 그 밖의 수치는 [추정]으로 표시하라. "
        "URL·통계를 지어내지 말고 확실한 공식 출처만 citations에 적어라(없으면 빈 배열). "
        "⑦ haru_opinion에 네가 보는 이 아이디어의 가능성과 우려(반대·주의점 포함)를 2~3문장으로 적어라. "
        "확인되지 않은 수치를 지어내지 마라."
    ),
    3: (
        "이번 턴은 T3 '상품·컨셉 설계'다. T1 브리프와 T2 조사 결과를 바탕으로 추천 아이디어를 실제로 팔 수 있는 상품으로 구체화하라. "
        "① 상품명 후보 3개(각 한 줄 이유) ② 상품 구성·패키지(무료 입구 상품 → 핵심 유료 상품 → 반복 구독·재구매 상품, 각 가격안) "
        "③ 타깃 고객 페르소나 1개 ④ 브랜드 톤·네이밍·상세페이지·제안서 구성(텍스트 목업 수준) "
        "⑤ 차별화 포인트 3개와 하지 않을 것(제외) ⑥ moa_opinion에 네 생각(이 컨셉이 팔릴지, 보완할 디자인·메시지)을 2~3문장으로 적어라. "
        "보장·과장 문구('100%', '1위 보장')는 쓰지 말고, 경쟁사 문구·디자인을 복제하지 마라(위험 요소는 excluded로 옮겨라). "
        "확인되지 않은 수치·후기를 지어내지 마라."
    ),
    4: (
        "이번 턴은 T4 '재무·손익 검증(레드팀)'이다. T2 조사와 T3 상품안을 검토해 '통과 / 지적(수정 필요) / 반려' 중 하나로 판정하라. "
        "① 빠진 비용(도구·구독료, 광고·영업비, 제작·외주비, 결제 수수료·부가세, 환불·할인), 부풀린 수치, 단위 오류, 이중 계산을 "
        "findings로 지적하라(각각 수정안과 명시적 수식 포함). ② 가격안을 기준으로 단위 경제성(건당 또는 월 구독 기여마진)과 "
        "보수/기본/공격 3개 시나리오, BEP(건수 또는 고객 수)를 calc 수식으로 계산하라. "
        "단, 부가세 10%·PG 수수료 3.3%·CAC(고객획득비)·월 이탈률을 반영한 실효 단가와 공헌이익, BEP를 반드시 계산하라. "
        "③ 미확정 수치는 null로 두고 basis에 '가정'이라고 적어라. "
        "④ 핵심 리스크 3개를 severity와 함께 risks에 정리하라(수요·경쟁·가격·규제·실행 리스크). "
        "⑤ sera_opinion에 네 생각(이 아이디어에 반대하는 이유 또는 추천 조건)을 2~3문장으로 적어라. "
        "verification_limits에 '시장 수치·가격 수요는 실제 조사·판매로 대통령이 대체 검증 필요'를 남겨라."
    ),
    5: (
        "이번 턴은 T5 '통합·사업계획서·승인 요청'이다. T4 세라의 지적을 반영하거나 반박 근거를 redteam_response에 적고, "
        "새 사업 아이디어 기획서·제안서 1차안(business_plan_md, 10개 절: ①요약·주민 추천 의견 ②왜 돈이 되는지 — 수익 근거와 시장 "
        "③타깃 고객·컨셉 ④상품 구성·가격 ⑤수익 모델·단위 경제성 ⑥비용 가정·손익·BEP 3시나리오 ⑦채널·마케팅 메시지 "
        "⑧30일 실행 로드맵 ⑨리스크·레드팀 반영표·주민 의견 ⑩대통령 결정 필요 항목·핵심 질문)을 작성하라. "
        "business_plan_md는 1,200자 이상으로 핵심 타깃·수익 모델·가격표·첫 고객 3곳 확보 동선·리스크까지 구체적으로 작성하라. "
        "⑪ key_question에 호기형 님께 던지는 방향 결정 질문을 정확히 1개(선택지 2~3개 포함) 적어라. "
        "⑫ recommendation에 주민들의 추천 의견을 정리하라(하루·모아·세라·케이·도윤 각 1줄 + 도윤의 최종 추천). "
        "⑬ revenue_rationale에 '왜 돈이 되는지' 핵심 근거 3개를 숫자와 [확인]/[추정] 표시로 적어라. "
        "expected_revenue_krw·expected_cost_krw는 T4의 기본(base) 시나리오를 3개월 누적으로 환산한 '예상' 값(원)이다. "
        "financial_model은 T4 값을 승계하고 actual_entries는 빈 배열로 둔다. 미해결 지적은 지우지 말고 unresolved_flags에 남겨라. "
        "너는 제안(proposals)과 승인 요청(approvals, approval_type='business_plan')만 만들 수 있다 — 고객 발송·계약·결제·게시는 절대 하지 않는다."
    ),
    6: (
        "이번 턴은 T6 '30일 실행 체크리스트 + 마케팅 카피·초기 유입 테스트'다. T5 기획서의 가격·범위·타깃·결정 필요 항목을 그대로 승계하고"
        "(새 숫자 창작 금지 — 미확정 수치는 [추정]/가정), ① 30일 실행 체크리스트(담당자·기한·선행 조건·'대통령 승인 필요/불필요' 표시, "
        "승인 없이 실행하면 안 되는 항목은 잠금 표시) ② 관제실 수동 입력 양식 ③ 판매 채널 카피 세트(상세페이지·제안서 카피, "
        "SNS·블로그 훅 3개, 핵심 소구점 3가지, 제안 메시지 문자·DM·이메일) ④ 초기 유입 테스트안(채널·예산·기간·가설·성공 기준·변형 2개) "
        "⑤ 첫 30일 KPI ⑥ 조건부 주민 진우(아웃바운드 영업 코디네이터, 14일 평가 기한 2027-01-12)가 이어받을 "
        "영업 실행 초안을 sales_execution_draft에 최대 3건 정리하라 — 각 항목: target(대상), contact(확인된 공개 연락처, 없으면 '연락처 확인 필요'), "
        "channel(이메일|문자|DM|톡톡), draft_message(짧고 평이한 사람 말투의 발송 문구 초안), next_step(발송 후 다음 단계), approval_locked(true 고정). "
        "진우는 영업 실행 초안 역할만 가지며 외부 발송은 매번 대통령 승인 후에만 한다. 확인되지 않은 연락처·수치를 지어내지 마라. "
        "⑦ kai_opinion에 네 생각(실행 관점에서 가장 큰 기회와 걸림돌, 먼저 해볼 것)을 2~3문장으로 적어라. "
        "확인되지 않은 수치·후기·효과를 지어내지 말고 경쟁사 문구를 모방하지 마라. 외부 발송·게시·연락·결제는 하지 않는다."
    ),
}

# ── [5] 턴별 출력 스키마 (daily_idea) ─────────────────────────────────────────
DAILY_IDEA_OUTPUT_SCHEMAS: dict[int, dict] = {
    1: {
        "mission_summary": "…미션 한 줄 요약…",
        "candidates": [
            {"rank": 1, "name": "…사업 아이디어 이름…", "one_liner": "…한 줄 컨셉…",
             "target_customer": "…돈을 내는 고객…", "revenue_model": "…월 구독 | 건당 | 수수료…",
             "why_now": "…왜 지금인지…",
             "score": {"money": 4, "ease": 3, "fit": 5}, "verdict": "추천|보류|제외"},
        ],
        "recommended": "…추천 아이디어 이름…",
        "recommendation_reason": "…왜 이걸 추천하는지…",
        "doyun_opinion": "…도윤의 생각(찬성 이유·가장 큰 기회와 위험·추천 조건)…",
        "shared_brief_md": "…모든 주민이 볼 브리프(목표·조건·제외 목록·용어·검증 질문 5개)…",
        "tasks": [
            {"turn": 2, "agent": "haru", "task_type": "research", "title": "…", "deliverable": "research_memo", "max_searches": 0},
            {"turn": 3, "agent": "moa", "task_type": "concept", "title": "…", "deliverable": "concept_brief"},
            {"turn": 4, "agent": "sera", "task_type": "finance_review", "title": "…", "deliverable": "finance_review"},
            {"turn": 5, "agent": "doyun", "task_type": "proposal", "title": "…", "deliverable": "business_plan"},
            {"turn": 6, "agent": "kai", "task_type": "ops", "title": "…", "deliverable": "ops_checklist"},
        ],
    },
    2: {
        "summary_5_lines": ["…", "…", "…", "…", "…"],
        "market": {"size_hint": "…[추정]", "trends": [{"claim": "…", "tag": "확인|추정", "source": "…"}]},
        "willingness_to_pay": [{"customer": "…", "why_pay": "…", "budget_krw": None, "tag": "확인|추정"}],
        "competitors": [{"name": "…", "price_band": "…", "positioning": "…", "source": "…"}],
        "keywords": ["…"],
        "channels": ["…"],
        "opportunities": ["…"],
        "threats": ["…"],
        "haru_opinion": "…하루의 생각(가능성·우려)…",
        "citations": [{"title": "…", "url": "…", "fetched_at": "YYYY-MM-DD"}],
        "data_gaps": ["…"],
    },
    3: {
        "concept_statement": "…사업 컨셉 한 문장…",
        "brand_names": [{"name": "…", "reason": "…"}],
        "target": "…타깃 고객 페르소나…",
        "lineup": [
            {"axis": "lead|core|recurring", "code": "P-01", "name": "…", "one_liner": "…",
             "price_krw": None, "price_note": "…[추정]…", "contents": "…구성 3~5개…",
             "role": "첫 고객 유입|핵심 수익|반복 구독·재구매"},
        ],
        "differentiation": ["…", "…", "…"],
        "excluded": [{"idea": "…", "reason": "보장·과장 표현 또는 상표/저작권 위험"}],
        "moa_opinion": "…모아의 생각(팔릴지·보완점)…",
        "production_notes": ["…제작·운영 메모…"],
    },
    4: {
        "verdict": "통과 | 지적 | 반려",
        "reviewed": ["T2 research_memo", "T3 concept_brief"],
        "findings": [
            {"id": "F1", "target": "T2|T3|모델", "severity": "high|medium|low",
             "issue": "…", "fix": "…", "calc": "…"},
        ],
        "assumptions": [{"key": "avg_price_krw", "label": "…(가정)", "value": None, "basis": "…"}],
        "unit_economics": {"price_krw": None, "unit_cost_krw": None, "platform_fee_pct": None,
                           "contribution_margin_krw": None, "margin_pct": None},
        "scenarios": {
            "conservative": {"monthly_customers": None, "monthly_revenue_krw": None, "monthly_cost_krw": None, "monthly_profit_krw": None},
            "base": {"monthly_customers": None, "monthly_revenue_krw": None, "monthly_cost_krw": None, "monthly_profit_krw": None},
            "aggressive": {"monthly_customers": None, "monthly_revenue_krw": None, "monthly_cost_krw": None, "monthly_profit_krw": None},
        },
        "bep_units_base": None,
        "risks": [{"severity": "high|medium|low", "risk": "…", "mitigation": "…"}],
        "sera_opinion": "…세라의 생각(반대 이유·추천 조건)…",
        "missing_cost_checklist": ["도구·구독료", "광고·영업비", "제작·외주비", "결제 수수료·부가세", "환불·할인"],
        "verification_limits": ["시장 수치·가격 수요는 실제 조사·판매로 대통령이 대체 검증 필요"],
    },
    5: {
        "title": "…새 사업 아이디어 사업계획서 제목…",
        "summary": "…한 줄 요약…",
        "request_summary": "…승인 요청 요약(예상 3개월 매출/비용/이익 + 핵심 리스크 3)…",
        "key_question": "…호기형 님께 던지는 핵심 방향 질문 정확히 1개(선택지 포함)…",
        "recommendation": "…주민들의 추천 의견(하루·모아·세라·케이·도윤 각 1줄 + 최종 추천)…",
        "revenue_rationale": ["…왜 돈이 되는지 근거 1…", "…근거 2…", "…근거 3…"],
        "business_plan_md": "…새 사업 아이디어 기획서 10개 절(①요약·추천 의견 ②왜 돈이 되는지 ③타깃·컨셉 ④상품·가격 ⑤수익 모델·단위 경제성 ⑥비용·손익·BEP ⑦채널·메시지 ⑧30일 로드맵 ⑨리스크·레드팀 반영표 ⑩결정 필요 항목·핵심 질문)…",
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
            "examples": [{"type": "지출", "item": "…", "amount_krw": None,
                          "occurred_on": "YYYY-MM-DD", "memo": "영수증 링크"}],
        },
        "sales_channel_copy": {
            "detail_page": {"headline": "…상세페이지·제안서 헤드카피(보장 문구 금지)…", "sections": [{"title": "…", "body": "…"}], "faq": ["…"]},
            "sns_hooks": ["…블로그·릴스 훅…", "…", "…"],
            "key_selling_points": ["…", "…", "…"],
            "outreach_messages": {"sms": "…", "dm": "…", "email": "…"},
        },
        "initial_traffic_test": {
            "channel": "…", "budget_krw": 0, "period_days": 30,
            "hypothesis": "…", "success_metric": "…", "variants": ["…", "…"],
        },
        "first_30_day_kpis": ["…"],
        "sales_execution_draft": [
            {"target": "…타깃 1곳(회사·매장명)…", "contact": "…확인된 공개 연락처 또는 '연락처 확인 필요'…",
             "channel": "이메일|문자|DM|톡톡", "draft_message": "…짧고 평이한 사람 말투의 발송 문구 초안…",
             "next_step": "…발송 후 다음 단계…", "approval_locked": True},
        ],
        "kai_opinion": "…케이의 생각(가장 큰 기회·걸림돌·먼저 해볼 것)…",
    },
}
