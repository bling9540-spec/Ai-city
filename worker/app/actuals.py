"""AI CITY 3단계 — 관제실 수동 매출·지출(`actuals`) 기록 · 누적 합계 · ROI 요약.

스키마 정합 (supabase/migrations/0001_phase1_init.sql — 먼저 확인한 실제 컬럼)
  · **별도 `actuals` 테이블은 없다.** 수동 입력 원장은 `proposals` 에 있다:
      - proposals.actual_revenue_krw numeric(14,0) ≥ 0   실제 발생 매출(원) — 관제실 수동 입력
      - proposals.actual_cost_krw    numeric(14,0) ≥ 0   실제 발생 지출(원)
      - proposals.actual_profit_krw  generated always as (actual_revenue_krw - actual_cost_krw) stored
        → **생성 컬럼이라 INSERT/UPDATE 로 보내지 않는다.**
      - proposals.financial_model jsonb.actual_entries : 수동 입력 원장 배열
        스키마 주석 원소: {"at","type":"revenue|expense","item","amount_krw","memo","entered_by"}
        (+ 이 구현에서 occurred_on · entry_id · amount_usd · usd_krw_rate 를 함께 남긴다)
      - proposals.expected_revenue_krw / expected_cost_krw / expected_profit_krw(generated) — 예상치
  · approvals.actual_revenue_krw / actual_cost_krw / actual_recorded_by / actual_recorded_at / actual_source('manual'|'api')
      → 같은 제안에 연결된 승인 행에도 실제 누적을 동기화한다(트리거 fn_approvals_immutable 은
        status·decision_reason·decision_by_user_id 만 불변으로 잠그므로 actual* 컬럼 갱신은 허용).
  · audit_logs action `actuals.recorded` (MIN_AUDIT_EVENTS 에 포함된 이름)
  · 수익 3분리(예상 ₩ / 가상 CR / 실제 ₩)는 합산하지 않는다 — 이 모듈은 '실제(actual)' 만 다룬다.

통화
  · 원화(amount_krw)가 기본 합계 단위. USD 금액은 amount_usd 로 남기고,
    usd_krw_rate(환율)가 함께 들어왔을 때만 원화 합계에 환산 반영한다(환율을 지어내지 않는다).
  · 환율이 없으면 amount_krw=NULL 로 저장하고 warnings 에 usd_not_converted 를 남긴다.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Mapping
from uuid import uuid4
from zoneinfo import ZoneInfo

from .audit import AuditLogger
from .auth import President
from .db import NotFoundError, SupabaseDB

KST = ZoneInfo("Asia/Seoul")
ENTRY_TYPES = ("revenue", "expense")
TYPE_ALIASES = {
    "revenue": "revenue", "매출": "revenue", "수입": "revenue", "판매": "revenue", "sale": "revenue", "sales": "revenue",
    "expense": "expense", "지출": "expense", "비용": "expense", "cost": "expense",
}
PROPOSAL_STATUSES = frozenset({"draft", "submitted", "approved", "rejected", "withdrawn"})
MAX_KRW = 10**12
MAX_USD = 10**9
MAX_MEMO_CHARS = 1000
MAX_ITEM_CHARS = 200
MAX_RATE = 100000
DEFAULT_ITEM = {"revenue": "매출", "expense": "지출"}


class ActualsValidationError(ValueError):
    """수동 입력 유효성 오류 — API 가 422 로 바꾼다."""

    def __init__(self, message: str, *, code: str = "invalid_actuals", status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


# ────────────────────────────────────────────────────────────────────────
# 값 정규화
# ────────────────────────────────────────────────────────────────────────

def _int(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return int(Decimal(str(value)))
    except Exception:
        return 0


def _float_or_none(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(Decimal(str(value)))
    except Exception:
        return None


def _now_iso(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _kst_today(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(KST).date()


def _opt_krw(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ActualsValidationError(f"{name} 은(는) 숫자여야 합니다", code="invalid_amount")
    try:
        dec = Decimal(str(value))
    except Exception as e:
        raise ActualsValidationError(f"{name} 은(는) 숫자여야 합니다", code="invalid_amount") from e
    if dec != dec.to_integral_value():
        raise ActualsValidationError(f"{name} 은(는) 원 단위 정수여야 합니다", code="invalid_amount")
    amount = int(dec)
    if amount < 0:
        raise ActualsValidationError(f"{name} 은(는) 0 이상이어야 합니다", code="negative_amount")
    if amount > MAX_KRW:
        raise ActualsValidationError(f"{name} 이(가) 너무 큽니다 (최대 {MAX_KRW:,}원)", code="amount_too_large")
    return amount


def _opt_usd(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ActualsValidationError(f"{name} 은(는) 숫자여야 합니다", code="invalid_amount")
    try:
        dec = Decimal(str(value))
    except Exception as e:
        raise ActualsValidationError(f"{name} 은(는) 숫자여야 합니다", code="invalid_amount") from e
    if dec < 0:
        raise ActualsValidationError(f"{name} 은(는) 0 이상이어야 합니다", code="negative_amount")
    if dec > MAX_USD:
        raise ActualsValidationError(f"{name} 이(가) 너무 큽니다", code="amount_too_large")
    return float(dec)


def _opt_rate(value: Any) -> float | None:
    if value is None:
        return None
    try:
        rate = float(Decimal(str(value)))
    except Exception as e:
        raise ActualsValidationError("usd_krw_rate 은(는) 숫자여야 합니다", code="invalid_rate") from e
    if not (0 < rate <= MAX_RATE):
        raise ActualsValidationError(f"usd_krw_rate 은(는) 0보다 크고 {MAX_RATE:,} 이하여야 합니다", code="invalid_rate")
    return rate


def _normalize_type(value: Any) -> str:
    key = str(value or "").strip().lower()
    if key in TYPE_ALIASES:
        return TYPE_ALIASES[key]
    raise ActualsValidationError(
        f"type 은 revenue(매출) 또는 expense(지출) 여야 합니다: {value!r}", code="invalid_actual_type",
    )


def _parse_occurred_on(value: Any, *, now: datetime | None = None) -> str:
    if value is None or str(value).strip() == "":
        return _kst_today(now).isoformat()
    text = str(value).strip()
    try:
        if len(text) != 10 or text[4] != "-" or text[7] != "-":
            raise ValueError("bad format")
        parsed = date.fromisoformat(text)
    except Exception as e:
        raise ActualsValidationError("occurred_on 은 YYYY-MM-DD 형식이어야 합니다", code="invalid_occurred_on") from e
    if parsed > _kst_today(now):
        raise ActualsValidationError("occurred_on 이 미래 날짜입니다 — 실제 발생일(오늘 KST 이전)만 기록합니다",
                                     code="occurred_on_in_future")
    return parsed.isoformat()


def _clean_text(value: Any, *, max_chars: int) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:max_chars]


# ────────────────────────────────────────────────────────────────────────
# 입력 → 원장 엔트리
# ────────────────────────────────────────────────────────────────────────

def _make_entry(
    entry_type: str,
    *,
    item: str | None,
    amount_krw: int | None,
    amount_usd: float | None,
    rate: float | None,
    memo: str | None,
    occurred_on: str,
    user_id: str,
    now_iso: str,
    warnings: list[str],
) -> dict:
    krw = amount_krw
    usd = amount_usd if (amount_usd is not None and amount_usd > 0) else None
    if krw is None and usd is not None:
        if rate is not None:
            krw = int(round(usd * rate))
        else:
            warnings.append(
                f"usd_not_converted: {entry_type} ${usd} — 환율(usd_krw_rate)이 없어 원화 합계에는 반영되지 않았습니다"
            )
    return {
        "entry_id": str(uuid4()),
        "at": now_iso,
        "occurred_on": occurred_on,
        "type": entry_type,
        "item": (item or DEFAULT_ITEM[entry_type])[:MAX_ITEM_CHARS],
        "amount_krw": krw,
        "amount_usd": usd,
        "usd_krw_rate": rate,
        "memo": memo,
        "entered_by": user_id,
    }


def build_actual_entries(
    payload: Mapping[str, Any],
    *,
    user_id: str,
    now: datetime | None = None,
) -> tuple[list[dict], list[str]]:
    """요청 payload → (원장 엔트리 목록, warnings).

    두 가지 형식을 받는다(섞으면 422 ambiguous_actuals):
      A) 단건:  {type: revenue|expense, item, amount_krw | amount_usd, memo, occurred_on}
      B) 합산:  {revenue_krw | revenue_usd, expense_krw | expense_usd, memo, occurred_on, item(선택)}
    """
    now = now or datetime.now(timezone.utc)
    now_iso = _now_iso(now)
    warnings: list[str] = []
    occurred_on = _parse_occurred_on(payload.get("occurred_on"), now=now)
    memo = _clean_text(payload.get("memo"), max_chars=MAX_MEMO_CHARS)
    item = _clean_text(payload.get("item"), max_chars=MAX_ITEM_CHARS)
    rate = _opt_rate(payload.get("usd_krw_rate"))

    single_mode = any(payload.get(k) is not None for k in ("type", "amount_krw", "amount_usd"))
    summary_mode = any(
        payload.get(k) is not None for k in ("revenue_krw", "revenue_usd", "expense_krw", "expense_usd")
    )
    if single_mode and summary_mode:
        raise ActualsValidationError(
            "type·amount_* (단건) 와 revenue_*·expense_* (합산) 형식을 섞을 수 없습니다 — 한 형식만 보내세요",
            code="ambiguous_actuals",
        )
    if not single_mode and not summary_mode:
        raise ActualsValidationError(
            "기록할 금액이 없습니다 — revenue_krw/expense_krw 또는 type+amount_krw 를 보내세요",
            code="empty_actuals",
        )

    entries: list[dict] = []
    if single_mode:
        if payload.get("type") is None:
            raise ActualsValidationError("단건 입력에는 type(revenue|expense) 이 필요합니다", code="actual_type_required")
        entry_type = _normalize_type(payload.get("type"))
        krw = _opt_krw(payload.get("amount_krw"), "amount_krw")
        usd = _opt_usd(payload.get("amount_usd"), "amount_usd")
        if not ((krw or 0) > 0 or (usd or 0) > 0):
            raise ActualsValidationError("금액은 0보다 커야 합니다", code="empty_amount")
        entries.append(_make_entry(
            entry_type, item=item, amount_krw=krw, amount_usd=usd, rate=rate,
            memo=memo, occurred_on=occurred_on, user_id=user_id, now_iso=now_iso, warnings=warnings,
        ))
        return entries, warnings

    rev_krw = _opt_krw(payload.get("revenue_krw"), "revenue_krw")
    rev_usd = _opt_usd(payload.get("revenue_usd"), "revenue_usd")
    exp_krw = _opt_krw(payload.get("expense_krw"), "expense_krw")
    exp_usd = _opt_usd(payload.get("expense_usd"), "expense_usd")
    both = ((rev_krw or 0) > 0 or (rev_usd or 0) > 0) and ((exp_krw or 0) > 0 or (exp_usd or 0) > 0)
    if (rev_krw or 0) > 0 or (rev_usd or 0) > 0:
        entries.append(_make_entry(
            "revenue", item=(f"{item} · 매출" if (item and both) else item),
            amount_krw=rev_krw, amount_usd=rev_usd, rate=rate,
            memo=memo, occurred_on=occurred_on, user_id=user_id, now_iso=now_iso, warnings=warnings,
        ))
    if (exp_krw or 0) > 0 or (exp_usd or 0) > 0:
        entries.append(_make_entry(
            "expense", item=(f"{item} · 지출" if (item and both) else item),
            amount_krw=exp_krw, amount_usd=exp_usd, rate=rate,
            memo=memo, occurred_on=occurred_on, user_id=user_id, now_iso=now_iso, warnings=warnings,
        ))
    if not entries:
        raise ActualsValidationError("금액은 0보다 커야 합니다", code="empty_amount")
    return entries, warnings


# ────────────────────────────────────────────────────────────────────────
# 누적 합계 · ROI 요약
# ────────────────────────────────────────────────────────────────────────

def _pct(numerator: int | float, denominator: int | float) -> float | None:
    if denominator is None or denominator == 0:
        return None
    return round(float(numerator) / float(denominator) * 100.0, 2)


def _entries_from_proposal(proposal: Mapping[str, Any]) -> list[dict]:
    fm = proposal.get("financial_model")
    if not isinstance(fm, Mapping):
        return []
    raw = fm.get("actual_entries")
    if not isinstance(raw, list):
        return []
    return [dict(e) for e in raw if isinstance(e, Mapping)]


def summarize_proposal_actuals(proposal: Mapping[str, Any]) -> dict:
    """proposals 행 → {"totals", "roi", "entries"}.

    금액 합계는 proposals 컬럼(actual_revenue_krw · actual_cost_krw — 생성 컬럼 actual_profit_krw 포함)을 읽고,
    원장 엔트리(actual_entries)는 그대로 돌려준다. 분모가 0 이면 비율은 None (0으로 만들지 않는다).
    """
    entries = _entries_from_proposal(proposal)
    expected_rev = _int(proposal.get("expected_revenue_krw"))
    expected_cost = _int(proposal.get("expected_cost_krw"))
    expected_profit = _int(proposal.get("expected_profit_krw")) if proposal.get("expected_profit_krw") is not None \
        else expected_rev - expected_cost
    actual_rev = _int(proposal.get("actual_revenue_krw"))
    actual_cost = _int(proposal.get("actual_cost_krw"))
    actual_profit = _int(proposal.get("actual_profit_krw")) if proposal.get("actual_profit_krw") is not None \
        else actual_rev - actual_cost

    rev_usd = 0.0
    cost_usd = 0.0
    unconverted = 0
    for e in entries:
        usd = _float_or_none(e.get("amount_usd"))
        if usd is None:
            continue
        kind = str(e.get("type") or "")
        if kind == "revenue":
            rev_usd += usd
        elif kind == "expense":
            cost_usd += usd
        if e.get("amount_krw") is None:
            unconverted += 1

    totals = {
        "actual_revenue_krw": actual_rev,
        "actual_cost_krw": actual_cost,
        "actual_profit_krw": actual_profit,
        "expected_revenue_krw": expected_rev,
        "expected_cost_krw": expected_cost,
        "expected_profit_krw": expected_profit,
        "actual_revenue_usd": round(rev_usd, 2),
        "actual_cost_usd": round(cost_usd, 2),
        "entry_count": len(entries),
        "unconverted_usd_entries": unconverted,
    }
    roi = {
        "roi_pct": _pct(actual_profit, actual_cost),                       # 실제 손익 / 실제 지출 × 100
        "profit_margin_pct": _pct(actual_profit, actual_rev),              # 실제 손익 / 실제 매출 × 100
        "revenue_achievement_pct": _pct(actual_rev, expected_rev),         # 실제 매출 / 예상 매출 × 100
        "cost_ratio_pct": _pct(actual_cost, expected_cost),                # 실제 지출 / 예상 지출 × 100
    }
    return {"totals": totals, "roi": roi, "entries": entries}


def _krw_totals_from_entries(entries: list[Mapping[str, Any]]) -> tuple[int, int]:
    rev = 0
    cost = 0
    for e in entries:
        amt = e.get("amount_krw")
        if amt is None:
            continue
        try:
            value = int(Decimal(str(amt)))
        except Exception:
            continue
        if value < 0:
            continue
        kind = str(e.get("type") or "")
        if kind == "revenue":
            rev += value
        elif kind == "expense":
            cost += value
    return rev, cost


def _approval_brief(row: Mapping[str, Any] | None) -> dict | None:
    if not isinstance(row, Mapping):
        return None
    return {
        "id": row.get("id"),
        "approval_no": row.get("approval_no"),
        "approval_type": row.get("approval_type"),
        "status": row.get("status"),
        "title": row.get("title"),
        "decided_at": row.get("decided_at"),
        "decision_reason": row.get("decision_reason"),
        "actual_revenue_krw": _int(row.get("actual_revenue_krw")),
        "actual_cost_krw": _int(row.get("actual_cost_krw")),
        "actual_recorded_at": row.get("actual_recorded_at"),
        "actual_source": row.get("actual_source"),
    }


# ────────────────────────────────────────────────────────────────────────
# 기록 · 조회
# ────────────────────────────────────────────────────────────────────────

def record_actuals(
    db: SupabaseDB,
    proposal_id: str,
    *,
    payload: Mapping[str, Any],
    president: President,
    now: datetime | None = None,
    audit: AuditLogger | None = None,
) -> dict:
    """수동 매출·지출 1회 기록 → proposals(actual_* · financial_model.actual_entries) + approvals 동기화 + 감사."""
    user_id = getattr(president, "user_id", None)
    if not user_id:
        raise ActualsValidationError("대통령 사용자 id 가 없습니다", code="president_required", status_code=401)
    now = now or datetime.now(timezone.utc)
    now_iso = _now_iso(now)

    proposal = db.get_proposal(proposal_id)
    if proposal is None:
        raise NotFoundError(f"proposals 행을 찾지 못했습니다: {proposal_id}", code="proposal_not_found")

    new_entries, warnings = build_actual_entries(payload, user_id=user_id, now=now)

    fm_in = proposal.get("financial_model")
    fm: dict[str, Any] = dict(fm_in) if isinstance(fm_in, Mapping) else {}
    existing_raw = fm.get("actual_entries")
    existing = [dict(e) for e in existing_raw if isinstance(e, Mapping)] if isinstance(existing_raw, list) else []
    all_entries = existing + new_entries
    fm["actual_entries"] = all_entries
    actual_revenue_krw, actual_cost_krw = _krw_totals_from_entries(all_entries)

    # actual_profit_krw 는 생성 컬럼 — 보내지 않는다.
    updated = db.update_proposal(proposal_id, {
        "actual_revenue_krw": actual_revenue_krw,
        "actual_cost_krw": actual_cost_krw,
        "financial_model": fm,
    })
    try:
        refreshed = db.get_proposal(proposal_id) or updated
    except Exception:
        refreshed = updated

    # 승인 행의 actual* 컬럼 동기화 (결정 후에도 actual* 만은 갱신 허용)
    approvals_updated: list[str] = []
    approval_sync_error: str | None = None
    try:
        for ap in db.list_approvals_for_proposal(proposal_id, limit=20):
            ap_id = ap.get("id")
            if not ap_id:
                continue
            db.update("approvals", {
                "actual_revenue_krw": actual_revenue_krw,
                "actual_cost_krw": actual_cost_krw,
                "actual_recorded_by": user_id,
                "actual_recorded_at": now_iso,
                "actual_source": "manual",
            }, filters={"id": ap_id})
            approvals_updated.append(str(ap_id))
    except Exception as e:  # DBError·PostgREST 오류 모두 — 제안 기록은 이미 저장됨, 승인 동기화 실패는 경고로 남긴다
        approval_sync_error = str(e)[:200]

    summary = summarize_proposal_actuals(refreshed)
    added_rev = sum(_int(e.get("amount_krw")) for e in new_entries if e.get("type") == "revenue" and e.get("amount_krw") is not None)
    added_cost = sum(_int(e.get("amount_krw")) for e in new_entries if e.get("type") == "expense" and e.get("amount_krw") is not None)
    title = str(refreshed.get("title") or proposal.get("title") or proposal_id)

    audit = audit or AuditLogger(db)
    audit.log(
        "actuals.recorded",
        summary=f"실제 실적 기록 — {title[:120]} (+매출 ₩{added_rev:,} · +지출 ₩{added_cost:,} · {len(new_entries)}건)",
        actor_type="president",
        actor_user_id=user_id,
        entity_type="proposals",
        entity_id=proposal_id,
        severity="info",
        occurred_at=now,
        details={
            "proposal_id": proposal_id,
            "proposal_no": refreshed.get("proposal_no"),
            "recorded_count": len(new_entries),
            "entries": new_entries,
            "totals": summary["totals"],
            "roi": summary["roi"],
            "approvals_updated": approvals_updated,
            "warnings": warnings,
        },
    )

    return {
        "proposal_id": proposal_id,
        "proposal_no": refreshed.get("proposal_no"),
        "title": title,
        "status": refreshed.get("status"),
        "verification_status": refreshed.get("verification_status"),
        "recorded_entries": new_entries,
        "recorded_count": len(new_entries),
        "recorded_by": president.to_dict() if hasattr(president, "to_dict") else {"user_id": user_id},
        "recorded_at": now_iso,
        "recorded_by_user_id": user_id,
        "approvals_updated": approvals_updated,
        "approval_sync_error": approval_sync_error,
        "warnings": warnings,
        "audit_action": "actuals.recorded",
        **summary,
        "note": (
            "수동 입력은 proposals.financial_model.actual_entries 원장에 append 되고 "
            "proposals.actual_revenue_krw · actual_cost_krw (actual_profit_krw 생성 컬럼) 에 누적 반영됩니다. "
            "예상(₩) · 가상(CR) · 실제(₩) 는 합산하지 않습니다."
        ),
    }


def get_proposal_actuals(db: SupabaseDB, proposal_id: str) -> dict:
    proposal = db.get_proposal(proposal_id)
    if proposal is None:
        raise NotFoundError(f"proposals 행을 찾지 못했습니다: {proposal_id}", code="proposal_not_found")
    approvals = db.list_approvals_for_proposal(proposal_id, limit=5)
    summary = summarize_proposal_actuals(proposal)
    return {
        "proposal_id": proposal_id,
        "proposal_no": proposal.get("proposal_no"),
        "title": proposal.get("title"),
        "status": proposal.get("status"),
        "proposal_type": proposal.get("proposal_type"),
        "verification_status": proposal.get("verification_status"),
        "mission_id": proposal.get("mission_id"),
        "artifact_path": proposal.get("artifact_path"),
        "created_at": proposal.get("created_at"),
        "submitted_at": proposal.get("submitted_at"),
        "decided_at": proposal.get("decided_at"),
        "approval": _approval_brief(approvals[0]) if approvals else None,
        "source": "db:proposals",
        "db_connected": True,
        **summary,
        "note": (
            "누적 합계는 proposals.actual_revenue_krw · actual_cost_krw, 원장은 financial_model.actual_entries 입니다. "
            "ROI·달성률은 분모가 0 이면 null 입니다(0으로 표시하지 않음)."
        ),
    }


def list_proposals(db: SupabaseDB, *, status: str | None = None, limit: int = 20) -> dict:
    """제안서 목록 + 승인 상태 + 실제 매출·지출 요약 (관제실 연동용)."""
    status_filter: str | None = None
    if status is not None and str(status).strip() != "":
        status_filter = str(status).strip().lower()
        if status_filter not in PROPOSAL_STATUSES:
            raise ActualsValidationError(
                f"status 는 {', '.join(sorted(PROPOSAL_STATUSES))} 중 하나여야 합니다: {status!r}",
                code="invalid_proposal_status",
            )
    lim = max(1, min(int(limit or 20), 100))
    rows = db.list_proposals(status=status_filter, limit=lim)
    items: list[dict] = []
    for p in rows:
        pid = p.get("id")
        approvals = db.list_approvals_for_proposal(pid, limit=1) if pid else []
        summary = summarize_proposal_actuals(p)
        expected_rev = summary["totals"]["expected_revenue_krw"]
        expected_cost = summary["totals"]["expected_cost_krw"]
        items.append({
            "id": pid,
            "proposal_no": p.get("proposal_no"),
            "title": p.get("title"),
            "summary": p.get("summary"),
            "proposal_type": p.get("proposal_type"),
            "verification_status": p.get("verification_status"),
            "status": p.get("status"),
            "mission_id": p.get("mission_id"),
            "artifact_path": p.get("artifact_path"),
            "expected_revenue_krw": expected_rev,
            "virtual_revenue_credit": _float_or_none(p.get("virtual_revenue_credit")) or 0.0,
            "actual_revenue_krw": summary["totals"]["actual_revenue_krw"],
            "expected_cost_krw": expected_cost,
            "actual_cost_krw": summary["totals"]["actual_cost_krw"],
            "expected_profit_krw": summary["totals"]["expected_profit_krw"],
            "actual_profit_krw": summary["totals"]["actual_profit_krw"],
            "created_at": p.get("created_at"),
            "submitted_at": p.get("submitted_at"),
            "decided_at": p.get("decided_at"),
            "approval": _approval_brief(approvals[0]) if approvals else None,
            "totals": summary["totals"],
            "roi": summary["roi"],
        })
    return {
        "source": "db:proposals",
        "db_connected": True,
        "count": len(items),
        "limit": lim,
        "status_filter": status_filter,
        "proposals": items,
        "note": "예상(₩) · 가상(CR) · 실제(₩) 는 별도 컬럼이며 합산하지 않습니다.",
    }
