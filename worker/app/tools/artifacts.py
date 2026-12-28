"""AI CITY 3단계 — Supabase Storage 비공개 버킷 `artifacts` 아티팩트 업로드 · 서명 URL 헬퍼.

스키마 정합 (supabase/migrations/0001_phase1_init.sql)
  · storage.buckets: id='artifacts', public=false, file_size_limit=52428800 (50MB)
  · tasks.artifact_path     — 'Supabase Storage 경로: artifacts/<mission_id>/<file>'
  · proposals.artifact_path — 'Storage: artifacts/<mission_id>/proposal-<no>.md'

동작 원칙
  · 버킷 안 객체 키(object_path)는 `<mission_id>/<filename>`, DB 에 적는 artifact_path 는 `artifacts/<mission_id>/<filename>`.
  · db 가 없거나(dry-run) 클라이언트에 Storage 가 없으면 **실제 업로드하지 않고** 예정 경로(planned_path)만 돌려준다.
    이때 artifact_path 는 None — 없는 경로를 DB 에 적지 않는다.
  · 업로드가 실제로 실패하면 ArtifactError. 호출부(misson_graph)는 미션을 멈추지 않고 실패 사유만 기록한다.
  · 서명 URL 은 create_signed_url() — 기본 60초(문서 기준). 비공개 버킷이므로 공개 URL 은 없다.
  · 이 파일은 외부 네트워크를 직접 부르지 않는다 — 모든 Storage 호출은 SupabaseDB(client.storage) 를 통한다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from ..audit import AuditLogger
from ..config import Settings
from ..db import DBError, NotConfiguredError, SupabaseDB

ARTIFACTS_BUCKET = "artifacts"
MAX_ARTIFACT_BYTES = 52428800                 # storage.buckets.file_size_limit (50MB)
DEFAULT_CONTENT_TYPE = "text/markdown; charset=utf-8"
DEFAULT_SIGNED_URL_TTL_SEC = 60
MIN_SIGNED_URL_TTL_SEC = 10
MAX_SIGNED_URL_TTL_SEC = 3600
MAX_FILENAME_LEN = 96

_MISSION_ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
_UNSAFE_NAME_CHARS = re.compile(r"[^0-9A-Za-z._\-\uAC00-\uD7A3]+")


class ArtifactError(RuntimeError):
    """아티팩트 업로드·서명 URL 발급 실패."""

    def __init__(self, message: str, *, code: str = "artifact_error") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ArtifactResult:
    uploaded: bool
    bucket: str
    mission_id: str
    filename: str
    object_path: str                 # 버킷 안 키: <mission_id>/<filename>
    planned_path: str                # DB 에 적을 예정 경로: artifacts/<mission_id>/<filename>
    artifact_path: str | None        # 실제 업로드에 성공했을 때만 값이 있다 (그 외 None)
    content_type: str
    size_bytes: int
    uploaded_at: str | None = None
    reason: str | None = None        # 미업로드 사유: dry_run | storage_unavailable | upload_disabled
    error: str | None = None

    def to_dict(self) -> dict:
        return {
            "uploaded": self.uploaded,
            "bucket": self.bucket,
            "mission_id": self.mission_id,
            "filename": self.filename,
            "object_path": self.object_path,
            "planned_path": self.planned_path,
            "artifact_path": self.artifact_path,
            "content_type": self.content_type,
            "size_bytes": self.size_bytes,
            "uploaded_at": self.uploaded_at,
            "reason": self.reason,
            "error": self.error,
        }


# ────────────────────────────────────────────────────────────────────────
# 경로 규칙
# ────────────────────────────────────────────────────────────────────────

def validate_mission_id(mission_id: str) -> str:
    value = str(mission_id or "").strip()
    if not _MISSION_ID_RE.match(value):
        raise ArtifactError(
            f"mission_id 형식이 올바르지 않습니다(영문·숫자·-·_ 1~64자): {mission_id!r}",
            code="invalid_mission_id",
        )
    return value


def sanitize_filename(filename: str) -> str:
    """업로드 파일명 정리 — 경로 탈출(../) 제거, 안전 문자만, 길이 제한."""
    raw = str(filename or "").strip().replace("\\", "/")
    base = raw.rsplit("/", 1)[-1]                    # 디렉터리 부분은 버린다
    base = _UNSAFE_NAME_CHARS.sub("-", base).strip(".-")
    if not base or base in (".", ".."):
        raise ArtifactError("filename 이 비어 있거나 사용할 수 없습니다", code="invalid_filename")
    if len(base) > MAX_FILENAME_LEN:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            keep = MAX_FILENAME_LEN - len(ext) - 1
            base = stem[:keep] + "." + ext
        else:
            base = base[:MAX_FILENAME_LEN]
    return base


def artifact_object_path(mission_id: str, filename: str) -> str:
    """버킷 안 객체 키: `<mission_id>/<filename>`."""
    return f"{validate_mission_id(mission_id)}/{sanitize_filename(filename)}"


def artifact_planned_path(mission_id: str, filename: str) -> str:
    """DB(tasks.artifact_path · proposals.artifact_path)에 적는 경로: `artifacts/<mission_id>/<filename>`."""
    return f"{ARTIFACTS_BUCKET}/{artifact_object_path(mission_id, filename)}"


def parse_artifact_path(path: str) -> tuple[str, str]:
    """`artifacts/<mission_id>/<filename>` (또는 `<mission_id>/<filename>`) → (bucket, object_path)."""
    raw = str(path or "").strip().strip("/")
    if not raw:
        raise ArtifactError("artifact_path 가 비어 있습니다", code="invalid_artifact_path")
    parts = raw.split("/")
    if parts[0] == ARTIFACTS_BUCKET:
        parts = parts[1:]
    if len(parts) < 2:
        raise ArtifactError(f"artifact_path 형식이 올바르지 않습니다: {path!r}", code="invalid_artifact_path")
    if any(p in ("", ".", "..") for p in parts):
        raise ArtifactError(f"artifact_path 에 허용되지 않는 구간이 있습니다: {path!r}", code="invalid_artifact_path")
    return ARTIFACTS_BUCKET, "/".join(parts)


# ────────────────────────────────────────────────────────────────────────
# 업로드
# ────────────────────────────────────────────────────────────────────────

def _to_bytes(content_bytes: bytes | bytearray | memoryview | str) -> bytes:
    if isinstance(content_bytes, bytes):
        return content_bytes
    if isinstance(content_bytes, (bytearray, memoryview)):
        return bytes(content_bytes)
    if isinstance(content_bytes, str):
        return content_bytes.encode("utf-8")
    raise ArtifactError(
        f"content_bytes 는 bytes 또는 str 이어야 합니다: {type(content_bytes).__name__}",
        code="invalid_content",
    )


def upload_artifact(
    db: SupabaseDB | None,
    mission_id: str,
    filename: str,
    content_bytes: bytes | bytearray | memoryview | str,
    content_type: str = DEFAULT_CONTENT_TYPE,
    *,
    upsert: bool = False,
    audit: AuditLogger | None = None,
    max_bytes: int = MAX_ARTIFACT_BYTES,
    now: datetime | None = None,
) -> ArtifactResult:
    """아티팩트 1건을 비공개 버킷 `artifacts` 에 업로드한다.

    · db=None(dry-run) 또는 Storage 없는 클라이언트 → 업로드하지 않고 planned_path 만 담아 돌려준다.
    · 업로드 실패 → ArtifactError (호출부에서 잡아 기록).
    """
    object_path = artifact_object_path(mission_id, filename)
    planned = f"{ARTIFACTS_BUCKET}/{object_path}"
    data = _to_bytes(content_bytes)
    if len(data) == 0:
        raise ArtifactError("아티팩트 내용이 비어 있습니다", code="empty_content")
    if len(data) > int(max_bytes):
        raise ArtifactError(
            f"아티팩트가 너무 큽니다: {len(data)} bytes > {int(max_bytes)}", code="artifact_too_large",
        )
    ctype = str(content_type or DEFAULT_CONTENT_TYPE)

    def _planned(reason: str, error: str | None = None) -> ArtifactResult:
        return ArtifactResult(
            uploaded=False, bucket=ARTIFACTS_BUCKET, mission_id=validate_mission_id(mission_id),
            filename=sanitize_filename(filename), object_path=object_path, planned_path=planned,
            artifact_path=None, content_type=ctype, size_bytes=len(data),
            uploaded_at=None, reason=reason, error=error,
        )

    if db is None:
        return _planned("dry_run")
    if not db.has_storage():
        return _planned("storage_unavailable", "이 DB 클라이언트에는 Storage 가 없습니다")

    try:
        resp = db.storage_upload(ARTIFACTS_BUCKET, object_path, data, content_type=ctype, upsert=upsert)
    except NotConfiguredError as e:
        return _planned("storage_unavailable", str(e)[:200])
    except DBError as e:
        raise ArtifactError(f"아티팩트 업로드 실패({planned}): {e}", code="artifact_upload_failed") from e

    uploaded_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()
    if audit is not None:
        audit.log(
            "artifact.uploaded",
            summary=f"아티팩트 업로드 — {planned}",
            actor_type="worker",
            entity_type="artifacts",
            entity_id=planned,
            severity="info",
            occurred_at=now,
            details={
                "bucket": ARTIFACTS_BUCKET, "object_path": object_path, "artifact_path": planned,
                "content_type": ctype, "size_bytes": len(data),
                "storage_response_keys": sorted(resp.keys()) if isinstance(resp, dict) else [],
            },
        )
    return ArtifactResult(
        uploaded=True, bucket=ARTIFACTS_BUCKET, mission_id=validate_mission_id(mission_id),
        filename=sanitize_filename(filename), object_path=object_path, planned_path=planned,
        artifact_path=planned, content_type=ctype, size_bytes=len(data),
        uploaded_at=uploaded_at, reason=None, error=None,
    )


# ────────────────────────────────────────────────────────────────────────
# 서명 URL (비공개 버킷 열람 — 기본 60초)
# ────────────────────────────────────────────────────────────────────────

def create_signed_url(
    db: SupabaseDB | None,
    artifact_path: str,
    *,
    expires_in: int | None = None,
    settings: Settings | None = None,
    audit: AuditLogger | None = None,
    now: datetime | None = None,
) -> dict:
    """비공개 아티팩트의 서명 URL 을 발급한다 (기본 60초 — settings.artifact_signed_url_ttl_sec)."""
    if db is None:
        raise ArtifactError("DB 미연결 — 서명 URL 을 발급할 수 없습니다", code="db_not_connected")
    if not db.has_storage():
        raise ArtifactError("Storage 미연결 — 서명 URL 을 발급할 수 없습니다", code="storage_unavailable")
    ttl = DEFAULT_SIGNED_URL_TTL_SEC
    if expires_in is not None:
        ttl = int(expires_in)
    elif settings is not None:
        ttl = int(settings.artifact_signed_url_ttl_sec)
    if not (MIN_SIGNED_URL_TTL_SEC <= ttl <= MAX_SIGNED_URL_TTL_SEC):
        raise ValueError(f"expires_in 은 {MIN_SIGNED_URL_TTL_SEC}~{MAX_SIGNED_URL_TTL_SEC}초여야 합니다: {ttl}")
    bucket, object_path = parse_artifact_path(artifact_path)
    try:
        resp = db.storage_signed_url(bucket, object_path, expires_in=ttl)
    except NotConfiguredError as e:
        raise ArtifactError(str(e)[:200], code="storage_unavailable") from e
    except DBError as e:
        raise ArtifactError(f"서명 URL 발급 실패({bucket}/{object_path}): {e}", code="signed_url_failed") from e
    base_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = (base_time + timedelta(seconds=ttl)).isoformat()
    result = {
        "url": resp.get("url"),
        "bucket": bucket,
        "object_path": object_path,
        "artifact_path": f"{bucket}/{object_path}",
        "expires_in": ttl,
        "expires_at": expires_at,
    }
    if audit is not None:
        audit.log(
            "artifact.signed_url_issued",
            summary=f"아티팩트 서명 URL 발급({ttl}초) — {result['artifact_path']}",
            actor_type="worker",
            entity_type="artifacts",
            entity_id=result["artifact_path"],
            severity="info",
            occurred_at=now,
            details={"bucket": bucket, "object_path": object_path, "expires_in": ttl},
        )
    return result
