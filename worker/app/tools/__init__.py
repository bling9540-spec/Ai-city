"""AI CITY 3단계 — 워커 도구 모음 (로컬 기능: 장기 기억 임베딩 · Storage 아티팩트).

  · memory.py    — ai_memories 임베딩(EMBEDDING_ENABLED 기본 false) · fn_match_memories 래퍼 · 반려 사유 feedback 저장
  · artifacts.py — Supabase Storage 비공개 버킷 `artifacts` 업로드 · 서명 URL(60초) 발급

외부 패키지(openai · litellm · supabase)는 모두 지연 import — 미설치 환경에서도 이 패키지는 import 된다.
"""
from __future__ import annotations

__all__ = ["memory", "artifacts"]
