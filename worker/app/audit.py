"""AI CITY Phase 2 — audit_logs append-only 기록 헬퍼.

- `audit_logs` 는 append-only 다 (DB 트리거 trg_audit_logs_no_update 가 UPDATE/DELETE 를 거부).
  이 헬퍼에는 추가(log)만 있고 수정·삭제 메서드는 의도적으로 없다.
- DB 가 연결돼 있으면(sink=SupabaseDB) 실제 테이블에 insert 한다.
  DB 가 없으면(테스트·dry-run) 메모리 버퍼에만 쌓는다 — 가짜로 DB 에 쓴 척하지 않는다.
- 이벤트 이름은 문서 01-architecture §5.2 최소 목록을 그대로 쓴다.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from .db import AUDIT_ACTOR_TYPES, AUDIT_SEVERITIES, SupabaseDB, jsonable

# 문서 01-architecture §5.2 감사 로그 최소 이벤트 목록
MIN_AUDIT_EVENTS: tuple[str, ...] = (
    "agent.enrolled",
    "mission.created",
    "task.assigned",
    "run.succeeded",
    "run.failed",
    "run.timeout",
    "run.blocked_budget",
    "run.blocked_policy",
    "run.blocked_cooldown",
    "run.blocked_loop",
    "run.token_cap_breached",
    "budget.blocked",
    "turn_cap.blocked",
    "loop.blocked",
    "memory.saved",
    "proposal.submitted",
    "approval.requested",
    "approval.approved",
    "approval.rejected",
    "actuals.recorded",
    "agent.stopped",
    "agent.auto_stopped",
    "agent.resumed",
    "kill_switch.activated",
    "kill_switch.released",
    "policy.updated",
    "blocked.unapproved_external_action",
    "mission.completed",
)

ALLOWED_ACTIONS = frozenset(MIN_AUDIT_EVENTS) | frozenset({
    # 워커가 추가로 남기는 보조 이벤트 (최소 목록 외)
    "run.blocked_smoke_cap",
    "run.token_cap_breached",
    "approval.decision_requested",
    # 3단계 — 임베딩 장기 기억 · Storage 아티팩트 보조 이벤트
    "memory.embedding_blocked",
    "memory.embedding_failed",
    "artifact.uploaded",
    "artifact.signed_url_issued",
    # Phase 2 — 외부 AI 입주 게이트웨이 (DB 트리거 백스톱: external_agent.applied · external_agent.status_changed)
    "external_agent.applied",
    "external_agent.approved",
    "external_agent.rejected",
    "external_agent.suspended",
    "external_agent.status_changed",
})


def audit_row(
    action: str,
    *,
    summary: str,
    actor_type: str = "worker",
    actor_agent_id: str | None = None,
    actor_user_id: str | None = None,
    entity_type: str | None = None,
    entity_id: str | None = None,
    severity: str = "info",
    details: Mapping[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> dict:
    """audit_logs 한 행(dict)을 만든다 — 값 검증 포함."""
    if actor_type not in AUDIT_ACTOR_TYPES:
        raise ValueError(f"audit_logs.actor_type 허용값 아님: {actor_type!r}")
    if severity not in AUDIT_SEVERITIES:
        raise ValueError(f"audit_logs.severity 허용값 아님: {severity!r}")
    if not action or not summary:
        raise ValueError("audit_logs 는 action 과 summary 가 필요합니다")
    return {
        "occurred_at": (occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        "actor_type": actor_type,
        "actor_agent_id": actor_agent_id,
        "actor_user_id": actor_user_id,
        "action": action,
        "entity_type": entity_type,
        "entity_id": (str(entity_id) if entity_id is not None else None),
        "severity": severity,
        "summary": summary[:500],
        "details": jsonable(dict(details or {})),
    }


class AuditLogger:
    """append-only 감사 기록기.

    사용법:
        audit = AuditLogger(db)          # 실 DB 에 insert + 로컬 버퍼
        audit = AuditLogger()            # 메모리 버퍼만 (테스트/dry-run)
        audit.log("run.succeeded", summary="…", entity_type="agent_runs", entity_id=run_id, details={…})
    """

    def __init__(self, db: SupabaseDB | None = None, *, sink: list[dict] | None = None) -> None:
        self._db = db
        self.records: list[dict] = sink if sink is not None else []

    @property
    def db_connected(self) -> bool:
        return self._db is not None

    def log(
        self,
        action: str,
        *,
        summary: str,
        actor_type: str = "worker",
        actor_agent_id: str | None = None,
        actor_user_id: str | None = None,
        entity_type: str | None = None,
        entity_id: str | None = None,
        severity: str = "info",
        details: Mapping[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> dict:
        row = audit_row(
            action, summary=summary, actor_type=actor_type, actor_agent_id=actor_agent_id,
            actor_user_id=actor_user_id, entity_type=entity_type, entity_id=entity_id,
            severity=severity, details=details, occurred_at=occurred_at,
        )
        if self._db is not None:
            inserted = self._db.insert_audit_log(row)
            # DB 가 채운 기본값(id·occurred_at)이 있으면 그것을 남긴다
            row = {**row, **{k: v for k, v in inserted.items() if k in ("id", "occurred_at")}}
        self.records.append(row)
        return row

    def actions(self) -> list[str]:
        return [r["action"] for r in self.records]

    def find(self, action: str) -> list[dict]:
        return [r for r in self.records if r["action"] == action]
