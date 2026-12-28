"""AI CITY Phase 1 v1.1 상시 워커 — Phase 2 연동(Supabase DB·Auth·감사·LiteLLM 가드 호출·6턴 미션) +
3단계 로컬 기능(임베딩 장기 기억 검색·Storage 아티팩트·수동 매출·지출 actuals API) 포함.

자격증명이 없으면 dry-run 만 동작한다(실호출 경로는 503 + 부족한 환경변수 이름 안내).
"""

__version__ = "0.3.0"
