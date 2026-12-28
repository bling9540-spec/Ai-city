"""환경변수 설정 + 가드레일 기본값 (AI CITY Phase 1 뼈대).

- 키·비밀번호는 환경변수(.env 또는 호스팅 시크릿)에서만 읽는다. 코드·DB에 저장하지 않는다.
- 값 검증은 DB `system_policies` 의 CHECK 제약과 같은 범위로 맞춘다:
  * max_tokens_per_call  500 ~ 8,000
  * timeout_seconds      5 ~ 120
  * max_turns_per_session 1 ~ 6
  * cooldown_minutes     ≥ 0
  * max_consecutive_errors 1 ~ 10
  * daily/monthly 예산    > 0, 월 ≥ 일
- placeholder(`https://<project-ref>.supabase.co` 같은 값)는 "미설정"으로 취급한다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ENV_FILE = Path(__file__).resolve().parent.parent.parent / ".env"
DEFAULT_ENV_FILE_LOCAL = Path(__file__).resolve().parent.parent / ".env"

# 문서 v1.1 기본값
DEFAULT_DAILY_BUDGET_USD = Decimal("1.00")
DEFAULT_MONTHLY_BUDGET_USD = Decimal("20.00")
DEFAULT_MAX_MISSION_TURNS = 6
DEFAULT_MAX_TOKENS_PER_CALL = 8000
DEFAULT_CALL_TIMEOUT_SEC = 60
DEFAULT_RESIDENT_COOLDOWN_MIN = 30
DEFAULT_MAX_CONSECUTIVE_ERRORS = 3
DEFAULT_TZ = "Asia/Seoul"

# LLM_PROVIDER — auto(기본: agent-light=Gemini, agent-reasoning=Anthropic 이원화) | gemini(Gemini 무료 티어 전용)
LLM_PROVIDERS = ("auto", "gemini")

SECRET_ENV_NAMES = (
    "SUPABASE_SERVICE_ROLE_KEY",
    "SUPABASE_DB_URL",
    "SUPABASE_JWT_SECRET",
    "GEMINI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
)


class ConfigError(ValueError):
    """환경변수 값이 허용 범위를 벗어났을 때."""


def _parse_dotenv_text(text: str) -> dict[str, str]:
    """아주 단순한 KEY=VALUE 파서 (python-dotenv 없이 .env 읽기용)."""
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # 따옴표로 감싼 값 (뒤에 인라인 주석이 붙어 있어도 닫는 따옴표까지 읽는다)
        if value[:1] in ("'", '"') and value.find(value[0], 1) != -1:
            end = value.find(value[0], 1)
            value = value[1:end]
        else:
            # 인라인 주석 " # ..." 제거 (값 안에 #이 붙은 키는 없다고 가정)
            if " #" in value:
                value = value.split(" #", 1)[0].strip()
        values[key] = value
    return values


def load_dotenv_file(path: Path | None = None) -> Path | None:
    """`.env` 가 있으면 읽어 os.environ 에 없는 키만 채운다. 읽은 파일 경로를 반환."""
    candidates = [path] if path is not None else [DEFAULT_ENV_FILE, DEFAULT_ENV_FILE_LOCAL]
    for candidate in candidates:
        if candidate and candidate.is_file():
            parsed = _parse_dotenv_text(candidate.read_text(encoding="utf-8"))
            for key, value in parsed.items():
                os.environ.setdefault(key, value)
            return candidate
    return None


def _clean(value: str | None) -> str | None:
    """빈 값·placeholder(`<...>` 가 들어간 값)는 None(미설정)으로."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    if "<" in v and ">" in v:
        return None
    return v


def _read_decimal(env: Mapping[str, str], name: str, default: Decimal, *, lo: Decimal, hi: Decimal) -> Decimal:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = Decimal(str(raw).strip())
    except InvalidOperation as e:
        raise ConfigError(f"{name} 은(는) 숫자여야 합니다: {raw!r}") from e
    if val < lo or val > hi:
        raise ConfigError(f"{name} 은(는) {lo} 이상 {hi} 이하여야 합니다: {val}")
    return val


def _read_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    v = str(raw).strip().lower()
    if v in ("1", "true", "yes", "on", "y"):
        return True
    if v in ("0", "false", "no", "off", "n"):
        return False
    raise ConfigError(f"{name} 은(는) true/false 여야 합니다: {raw!r}")


def _read_int(env: Mapping[str, str], name: str, default: int, *, lo: int, hi: int) -> int:
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError as e:
        raise ConfigError(f"{name} 은(는) 정수여야 합니다: {raw!r}") from e
    if val < lo or val > hi:
        raise ConfigError(f"{name} 은(는) {lo} 이상 {hi} 이하여야 합니다: {val}")
    return val


@dataclass(frozen=True)
class Settings:
    # ── 연결 (없으면 미연결 상태 — 뼈대는 dry-run 만 동작) ──
    supabase_url: str | None = None
    supabase_anon_key: str | None = None
    supabase_service_role_key: str | None = None
    supabase_db_url: str | None = None
    supabase_jwks_url: str | None = None
    # (선택) 레거시 HS256 JWT 비밀키 — 설정돼 있으면 JWKS 없이도 HS256 토큰을 검증한다.
    supabase_jwt_secret: str | None = None
    # true 면 대통령 API 호출에 Supabase MFA(TOTP, aal2) 세션을 요구한다.
    require_aal2: bool = False
    gemini_api_key: str | None = None
    anthropic_api_key: str | None = None
    deepseek_api_key: str | None = None
    openai_api_key: str | None = None
    # "auto" = 기존 이원화(agent-light=Gemini · agent-reasoning=Anthropic)
    # "gemini" = Gemini 무료 티어 전용 — reasoning 역할도 Gemini 무료 모델로 폴백(Anthropic 키·잔액 불필요)
    llm_provider: str = "auto"
    worker_web_origin: str | None = None
    tz: str = DEFAULT_TZ

    # ── 가드레일 기본값 (v1.1) ──
    daily_budget_usd: Decimal = DEFAULT_DAILY_BUDGET_USD
    monthly_budget_usd: Decimal = DEFAULT_MONTHLY_BUDGET_USD
    max_mission_turns: int = DEFAULT_MAX_MISSION_TURNS
    max_tokens_per_call: int = DEFAULT_MAX_TOKENS_PER_CALL
    call_timeout_sec: int = DEFAULT_CALL_TIMEOUT_SEC
    resident_cooldown_min: int = DEFAULT_RESIDENT_COOLDOWN_MIN
    max_consecutive_errors: int = DEFAULT_MAX_CONSECUTIVE_ERRORS

    # ── 3단계 로컬 기능 플래그 (비용 0 기본값) ──
    # EMBEDDING_ENABLED: 장기 기억 검색(임베딩 text-embedding-3-small) — 기본 false.
    #   false 이거나 OPENAI_API_KEY 가 없으면 검색은 조용히 빈 결과를 돌려준다(오류 없음).
    embedding_enabled: bool = False
    embedding_model: str = "text-embedding-3-small"
    # ARTIFACT_UPLOAD_ENABLED: live 미션 산출물을 Supabase Storage 비공개 버킷 artifacts 에 업로드.
    #   Storage 미연결/실패 시에는 예정 경로만 남기고 업로드하지 않는다(미션은 계속 진행).
    artifact_upload_enabled: bool = True
    artifact_signed_url_ttl_sec: int = 60   # create_signed_url 만료(초) — 문서 기준 60초

    def __post_init__(self) -> None:
        # 생성 경로와 무관하게 항상 같은 범위 검증
        if not (Decimal("0") < self.daily_budget_usd <= Decimal("100")):
            raise ConfigError(f"DAILY_BUDGET_USD 범위 오류: {self.daily_budget_usd}")
        if not (Decimal("0") < self.monthly_budget_usd <= Decimal("10000")):
            raise ConfigError(f"MONTHLY_BUDGET_USD 범위 오류: {self.monthly_budget_usd}")
        if self.monthly_budget_usd < self.daily_budget_usd:
            raise ConfigError("MONTHLY_BUDGET_USD 는 DAILY_BUDGET_USD 보다 작을 수 없습니다")
        if not (1 <= self.max_mission_turns <= 6):
            raise ConfigError("MAX_MISSION_TURNS 는 1~6 이어야 합니다 (DB conversations.max_turns CHECK)")
        if not (500 <= self.max_tokens_per_call <= 8000):
            raise ConfigError("MAX_TOKENS_PER_CALL 는 500~8000 이어야 합니다 (DB CHECK)")
        if not (5 <= self.call_timeout_sec <= 120):
            raise ConfigError("CALL_TIMEOUT_SEC 는 5~120 이어야 합니다 (DB CHECK)")
        if not (0 <= self.resident_cooldown_min <= 1440):
            raise ConfigError("RESIDENT_COOLDOWN_MIN 은 0~1440 이어야 합니다")
        if not (1 <= self.max_consecutive_errors <= 10):
            raise ConfigError("MAX_CONSECUTIVE_ERRORS 는 1~10 이어야 합니다 (DB CHECK)")
        if not (self.embedding_model or "").strip():
            raise ConfigError("EMBEDDING_MODEL 은 비울 수 없습니다")
        if not (10 <= self.artifact_signed_url_ttl_sec <= 3600):
            raise ConfigError("ARTIFACT_SIGNED_URL_TTL_SEC 는 10~3600 이어야 합니다")
        if self.llm_provider not in LLM_PROVIDERS:
            raise ConfigError(f"LLM_PROVIDER 는 {list(LLM_PROVIDERS)} 중 하나여야 합니다: {self.llm_provider!r}")
        try:
            ZoneInfo(self.tz)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise ConfigError(f"TZ 시간대를 찾을 수 없습니다: {self.tz!r}") from e

    # ── 상태 요약 (비밀값 없음) ──
    @property
    def supabase_configured(self) -> bool:
        return bool(self.supabase_url and self.supabase_service_role_key)

    @property
    def supabase_public_configured(self) -> bool:
        return bool(self.supabase_url and self.supabase_anon_key)

    @property
    def jwks_url(self) -> str | None:
        """JWKS 주소 — 명시값 우선, 없으면 SUPABASE_URL 에서 파생한다."""
        if self.supabase_jwks_url:
            return self.supabase_jwks_url
        if self.supabase_url:
            return self.supabase_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"
        return None

    @property
    def auth_configured(self) -> bool:
        """JWT 검증 수단(JWKS 또는 HS256 비밀키)이 하나라도 설정돼 있는지."""
        return bool(self.jwks_url or self.supabase_jwt_secret)

    def missing_for_db_client(self) -> list[str]:
        """supabase-py(PostgREST) 클라이언트에 필요한 값만."""
        missing: list[str] = []
        if not self.supabase_url:
            missing.append("SUPABASE_URL")
        if not self.supabase_service_role_key:
            missing.append("SUPABASE_SERVICE_ROLE_KEY")
        return missing

    @property
    def gemini_only(self) -> bool:
        """LLM_PROVIDER=gemini — 모든 별칭이 Gemini 무료 모델로 라우팅된다(Anthropic 불필요)."""
        return self.llm_provider == "gemini"

    def missing_llm_keys(self, alias: str = "agent-light") -> list[str]:
        """해당 별칭의 주력 공급자 키가 없으면 그 변수 이름을 돌려준다."""
        if self.gemini_only:
            return [] if self.gemini_api_key else ["GEMINI_API_KEY"]
        if alias == "agent-reasoning":
            return [] if self.anthropic_api_key else ["ANTHROPIC_API_KEY"]
        return [] if self.gemini_api_key else ["GEMINI_API_KEY"]

    @property
    def llm_keys_configured(self) -> dict[str, bool]:
        return {
            "gemini": bool(self.gemini_api_key),
            "anthropic": bool(self.anthropic_api_key),
            "deepseek": bool(self.deepseek_api_key),
            "openai": bool(self.openai_api_key),
        }

    @property
    def any_llm_configured(self) -> bool:
        return any(self.llm_keys_configured.values())

    @property
    def embedding_configured(self) -> bool:
        """임베딩 검색이 실제로 동작할 수 있는지 — 플래그 ON + OPENAI_API_KEY 있음."""
        return bool(self.embedding_enabled and self.openai_api_key)

    def missing_for_embedding(self) -> list[str]:
        """EMBEDDING_ENABLED=true 인데 키가 없을 때 부족한 변수 이름."""
        if self.embedding_enabled and not self.openai_api_key:
            return ["OPENAI_API_KEY"]
        return []

    def missing_for_db(self) -> list[str]:
        missing: list[str] = []
        if not self.supabase_url:
            missing.append("SUPABASE_URL")
        if not self.supabase_service_role_key:
            missing.append("SUPABASE_SERVICE_ROLE_KEY")
        if not self.supabase_db_url:
            missing.append("SUPABASE_DB_URL")
        return missing

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        """환경변수 매핑(기본: os.environ)에서 Settings 를 만든다. 잘못된 값은 ConfigError."""
        source: Mapping[str, str] = os.environ if env is None else env
        tz_raw = (source.get("TZ") or DEFAULT_TZ).strip() or DEFAULT_TZ
        return cls(
            supabase_url=_clean(source.get("SUPABASE_URL")),
            supabase_anon_key=_clean(source.get("SUPABASE_ANON_KEY")),
            supabase_service_role_key=_clean(source.get("SUPABASE_SERVICE_ROLE_KEY")),
            supabase_db_url=_clean(source.get("SUPABASE_DB_URL")),
            supabase_jwks_url=_clean(source.get("SUPABASE_JWKS_URL")),
            supabase_jwt_secret=_clean(source.get("SUPABASE_JWT_SECRET")),
            require_aal2=_read_bool(source, "REQUIRE_AAL2", False),
            gemini_api_key=_clean(source.get("GEMINI_API_KEY")),
            anthropic_api_key=_clean(source.get("ANTHROPIC_API_KEY")),
            deepseek_api_key=_clean(source.get("DEEPSEEK_API_KEY")),
            openai_api_key=_clean(source.get("OPENAI_API_KEY")),
            llm_provider=(str(source.get("LLM_PROVIDER") or "auto").strip().lower() or "auto"),
            worker_web_origin=_clean(source.get("WORKER_WEB_ORIGIN")),
            tz=tz_raw,
            daily_budget_usd=_read_decimal(
                source, "DAILY_BUDGET_USD", DEFAULT_DAILY_BUDGET_USD,
                lo=Decimal("0.01"), hi=Decimal("100"),
            ),
            monthly_budget_usd=_read_decimal(
                source, "MONTHLY_BUDGET_USD", DEFAULT_MONTHLY_BUDGET_USD,
                lo=Decimal("0.01"), hi=Decimal("10000"),
            ),
            max_mission_turns=_read_int(
                source, "MAX_MISSION_TURNS", DEFAULT_MAX_MISSION_TURNS, lo=1, hi=6,
            ),
            max_tokens_per_call=_read_int(
                source, "MAX_TOKENS_PER_CALL", DEFAULT_MAX_TOKENS_PER_CALL, lo=500, hi=8000,
            ),
            call_timeout_sec=_read_int(
                source, "CALL_TIMEOUT_SEC", DEFAULT_CALL_TIMEOUT_SEC, lo=5, hi=120,
            ),
            resident_cooldown_min=_read_int(
                source, "RESIDENT_COOLDOWN_MIN", DEFAULT_RESIDENT_COOLDOWN_MIN, lo=0, hi=1440,
            ),
            max_consecutive_errors=_read_int(
                source, "MAX_CONSECUTIVE_ERRORS", DEFAULT_MAX_CONSECUTIVE_ERRORS, lo=1, hi=10,
            ),
            embedding_enabled=_read_bool(source, "EMBEDDING_ENABLED", False),
            embedding_model=_clean(source.get("EMBEDDING_MODEL")) or "text-embedding-3-small",
            artifact_upload_enabled=_read_bool(source, "ARTIFACT_UPLOAD_ENABLED", True),
            artifact_signed_url_ttl_sec=_read_int(
                source, "ARTIFACT_SIGNED_URL_TTL_SEC", 60, lo=10, hi=3600,
            ),
        )


if __name__ == "__main__":  # 수동 확인용: python -m app.config
    load_dotenv_file()
    s = Settings.from_env()
    print("Supabase 연결 설정:", s.supabase_configured, "| 부족:", s.missing_for_db())
    print("JWT 검증 설정:", s.auth_configured, "| JWKS:", s.jwks_url, "| HS256 비밀키:", bool(s.supabase_jwt_secret))
    print("LLM 키:", s.llm_keys_configured)
    print(
        f"3단계: 임베딩 {s.embedding_enabled}({s.embedding_model}, 부족 {s.missing_for_embedding()}) · "
        f"아티팩트 업로드 {s.artifact_upload_enabled} · 서명 URL {s.artifact_signed_url_ttl_sec}s"
    )
    print(
        f"예산: 일 ${s.daily_budget_usd} / 월 ${s.monthly_budget_usd} · "
        f"턴 {s.max_mission_turns} · 토큰 {s.max_tokens_per_call} · "
        f"타임아웃 {s.call_timeout_sec}s · 쿨다운 {s.resident_cooldown_min}분 · "
        f"오류 {s.max_consecutive_errors}회"
    )
