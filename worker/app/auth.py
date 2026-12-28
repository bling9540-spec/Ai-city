"""AI CITY Phase 2 — Supabase JWT 검증 + 대통령(president) 권한 확인.

- Supabase Auth 가 발급한 JWT 를 검증한다.
    ① 비대칭 서명(ES256 / RS256)  ← Supabase JWKS (`/auth/v1/.well-known/jwks.json`)
    ② 대칭 서명(HS256)            ← (선택) SUPABASE_JWT_SECRET — 레거시 shared secret
- 검증 항목: alg 화이트리스트 · 서명 · exp(30초 여유) · nbf · aud("authenticated") · iss · sub
- 대통령 판권: `app_metadata.role ∈ {"admin", "president"}` 만 허용.
    · 최상위 `role` 클레임은 Supabase Postgres 롤("authenticated")이라 권한 판별에 쓰지 않는다.
    · `user_metadata` 는 사용자가 스스로 바꿀 수 있으므로 쓰지 않는다.
- `REQUIRE_AAL2=true` 면 MFA(TOTP, aal2) 세션만 허용한다 (기본 false — README/런북 참고).
- PyJWT 없이 `cryptography` 로 직접 검증한다(이 환경에는 PyJWT 미설치, cryptography 는 설치됨).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils as asym_utils

from .config import Settings

PRESIDENT_ROLES = frozenset({"admin", "president"})
ALLOWED_ALGS = frozenset({"ES256", "RS256", "HS256"})
DEFAULT_AUDIENCE = "authenticated"
DEFAULT_LEEWAY_SEC = 30
DEFAULT_JWKS_TTL_SEC = 300
DEFAULT_JWKS_TIMEOUT_SEC = 5.0


class AuthError(Exception):
    """인증/권한 오류 — FastAPI 의존성이 HTTP 상태코드로 바꿔 응답한다."""

    def __init__(self, message: str, *, status_code: int = 401, code: str = "unauthorized") -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


@dataclass(frozen=True)
class President:
    """검증된 대통령 계정 (요청 처리용)."""
    user_id: str
    email: str | None = None
    role: str | None = None
    aal: str | None = None
    mfa_verified: bool = False
    claims: Mapping[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self) -> dict:
        """비밀값 없음 — 누구인지·권한·MFA 여부만."""
        return {
            "user_id": self.user_id,
            "email": self.email,
            "role": self.role,
            "aal": self.aal,
            "mfa_verified": self.mfa_verified,
        }


# ────────────────────────────────────────────────────────────────────────
# base64url · JSON
# ────────────────────────────────────────────────────────────────────────

def b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str):
        raise AuthError("JWT 세그먼트가 문자열이 아닙니다", code="token_invalid")
    padded = segment + "=" * (-len(segment) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception as e:
        raise AuthError("JWT base64url 디코딩 실패", code="token_invalid") from e


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode_json_segment(segment: str, label: str) -> dict:
    try:
        obj = json.loads(b64url_decode(segment).decode("utf-8"))
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"JWT {label} JSON 파싱 실패", code="token_invalid") from e
    if not isinstance(obj, dict):
        raise AuthError(f"JWT {label} 가 객체가 아닙니다", code="token_invalid")
    return obj


def _http_get_json(url: str, timeout: float = DEFAULT_JWKS_TIMEOUT_SEC) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ai-city-worker/0.2"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — 설정된 Supabase JWKS https URL 만
        return json.loads(resp.read().decode("utf-8"))


# ────────────────────────────────────────────────────────────────────────
# JWKS 캐시
# ────────────────────────────────────────────────────────────────────────

class JwksProvider:
    """JWKS 문서를 TTL 캐시한다. 모르는 kid 가 오면 한 번 새로 받아 본다(키 회전 대응)."""

    def __init__(
        self,
        url: str,
        *,
        fetcher: Callable[[str], dict] | None = None,
        ttl_sec: float = DEFAULT_JWKS_TTL_SEC,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.url = url
        self._fetcher = fetcher or _http_get_json
        self._ttl = float(ttl_sec)
        self._clock = clock or time.monotonic
        self._keys: list[dict] = []
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def _fresh(self) -> bool:
        return self._fetched_at is not None and (self._clock() - self._fetched_at) < self._ttl

    def _refresh(self) -> None:
        try:
            doc = self._fetcher(self.url)
        except Exception as e:
            if self._keys:
                return  # 캐시된 키로 계속 시도
            raise AuthError(f"JWKS 를 받을 수 없습니다: {e}", status_code=503, code="jwks_unavailable") from e
        keys = doc.get("keys") if isinstance(doc, dict) else None
        if not isinstance(keys, list) or not keys:
            if self._keys:
                return
            raise AuthError("JWKS 문서에 keys 가 없습니다", status_code=503, code="jwks_unavailable")
        self._keys = [k for k in keys if isinstance(k, dict)]
        self._fetched_at = self._clock()

    def get_keys(self, kid: str | None = None) -> list[dict]:
        with self._lock:
            if not self._fresh() or not self._keys:
                self._refresh()
            if kid is not None:
                matched = [k for k in self._keys if k.get("kid") == kid]
                if not matched:
                    # 키 회전 — TTL 무시하고 한 번 더 받아 본다
                    self._refresh()
                    matched = [k for k in self._keys if k.get("kid") == kid]
                if not matched:
                    raise AuthError(f"JWKS 에 kid={kid!r} 키가 없습니다", code="token_invalid")
                return matched
            return list(self._keys)


# ────────────────────────────────────────────────────────────────────────
# 서명 검증
# ────────────────────────────────────────────────────────────────────────

def _verify_asymmetric(jwk: Mapping[str, Any], alg: str, signing_input: bytes, signature: bytes) -> None:
    kty = jwk.get("kty")
    try:
        if alg == "ES256":
            if kty != "EC" or jwk.get("crv") != "P-256":
                raise AuthError("ES256 용 JWK 가 아닙니다(P-256 EC 필요)", code="token_invalid")
            x = int.from_bytes(b64url_decode(str(jwk.get("x", ""))), "big")
            y = int.from_bytes(b64url_decode(str(jwk.get("y", ""))), "big")
            pub = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
            if len(signature) != 64:
                raise AuthError("ES256 서명 길이가 64바이트가 아닙니다", code="token_invalid")
            r = int.from_bytes(signature[:32], "big")
            s = int.from_bytes(signature[32:], "big")
            der_sig = asym_utils.encode_dss_signature(r, s)
            pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
        elif alg == "RS256":
            if kty != "RSA":
                raise AuthError("RS256 용 JWK 가 아닙니다(RSA 필요)", code="token_invalid")
            e = int.from_bytes(b64url_decode(str(jwk.get("e", ""))), "big")
            n = int.from_bytes(b64url_decode(str(jwk.get("n", ""))), "big")
            pub = rsa.RSAPublicNumbers(e, n).public_key()
            pub.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        else:  # pragma: no cover - 호출 전에 걸러진다
            raise AuthError(f"지원하지 않는 alg: {alg}", code="token_invalid")
    except InvalidSignature as e:
        raise AuthError("JWT 서명 검증 실패", code="token_invalid") from e
    except AuthError:
        raise
    except Exception as e:
        raise AuthError(f"JWT 서명 검증 오류: {e}", code="token_invalid") from e


def _verify_hmac(secret: str, signing_input: bytes, signature: bytes) -> None:
    expected = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise AuthError("JWT 서명 검증 실패(HS256)", code="token_invalid")


def verify_jwt(
    token: str,
    *,
    jwks: JwksProvider | None = None,
    hmac_secret: str | None = None,
    issuer: str | None = None,
    audience: str | None = DEFAULT_AUDIENCE,
    leeway_sec: int = DEFAULT_LEEWAY_SEC,
    now: datetime | None = None,
) -> dict:
    """JWT 를 검증하고 클레임(payload)을 돌려준다. 실패하면 AuthError."""
    if not isinstance(token, str) or not token.strip():
        raise AuthError("토큰이 비어 있습니다", code="missing_token")
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise AuthError("JWT 는 점(.)으로 나뉜 3부분이어야 합니다", code="token_invalid")
    header = _decode_json_segment(parts[0], "header")
    payload = _decode_json_segment(parts[1], "payload")
    sig_segment = parts[2]
    try:
        signature = b64url_decode(sig_segment)
    except AuthError:
        raise
    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")

    alg = header.get("alg")
    if alg not in ALLOWED_ALGS:
        raise AuthError(f"허용되지 않는 JWT alg: {alg!r}", code="token_invalid")

    # ── 1. 서명 ──
    if alg == "HS256":
        if not hmac_secret:
            raise AuthError(
                "HS256 토큰이지만 SUPABASE_JWT_SECRET 이 설정되지 않았습니다 (JWKS 의 ES256/RS256 사용 권장).",
                status_code=503, code="auth_not_configured",
            )
        _verify_hmac(hmac_secret, signing_input, signature)
    else:
        if jwks is None:
            raise AuthError("JWKS 주소가 없어 비대칭 서명을 검증할 수 없습니다", status_code=503, code="auth_not_configured")
        kid = header.get("kid")
        candidates = jwks.get_keys(str(kid) if kid is not None else None)
        last_error: AuthError | None = None
        for jwk in candidates:
            try:
                _verify_asymmetric(jwk, alg, signing_input, signature)
                last_error = None
                break
            except AuthError as e:
                last_error = e
        if last_error is not None:
            raise last_error

    # ── 2. 클레임 ──
    now_ts = (now or datetime.now(timezone.utc)).timestamp()
    exp = payload.get("exp")
    if not isinstance(exp, (int, float)):
        raise AuthError("JWT 에 exp(만료 시각)가 없습니다", code="token_invalid")
    if now_ts > float(exp) + leeway_sec:
        raise AuthError("JWT 가 만료되었습니다", code="token_expired")
    nbf = payload.get("nbf")
    if isinstance(nbf, (int, float)) and now_ts + leeway_sec < float(nbf):
        raise AuthError("JWT 가 아직 유효하지 않습니다(nbf)", code="token_invalid")
    if audience is not None:
        aud = payload.get("aud")
        aud_ok = (aud == audience) or (isinstance(aud, list) and audience in aud)
        if not aud_ok:
            raise AuthError(f"JWT audience 불일치: {aud!r} ≠ {audience!r}", code="token_invalid")
    if issuer is not None:
        iss = payload.get("iss")
        if iss is not None and str(iss).rstrip("/") != issuer.rstrip("/"):
            raise AuthError("JWT issuer 불일치", code="token_invalid")
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AuthError("JWT 에 sub(사용자 id)가 없습니다", code="token_invalid")
    return payload


# ────────────────────────────────────────────────────────────────────────
# 대통령 판별
# ────────────────────────────────────────────────────────────────────────

def role_from_claims(claims: Mapping[str, Any]) -> str | None:
    app_meta = claims.get("app_metadata")
    if isinstance(app_meta, Mapping):
        role = app_meta.get("role")
        if isinstance(role, str):
            return role
    return None


def mfa_verified_from_claims(claims: Mapping[str, Any]) -> bool:
    if str(claims.get("aal", "")).lower() == "aal2":
        return True
    amr = claims.get("amr")
    if isinstance(amr, list):
        for item in amr:
            method = item.get("method") if isinstance(item, Mapping) else item
            if method in ("totp", "mfa", "webauthn"):
                return True
    return False


def president_from_claims(claims: Mapping[str, Any]) -> President:
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise AuthError("sub 클레임이 없습니다", code="token_invalid")
    role = role_from_claims(claims)
    if role not in PRESIDENT_ROLES:
        raise AuthError(
            "대통령 권한이 없는 계정입니다 — app_metadata.role 이 admin 또는 president 여야 합니다.",
            status_code=403, code="not_president",
        )
    email = claims.get("email") if isinstance(claims.get("email"), str) else None
    return President(
        user_id=sub,
        email=email,
        role=role,
        aal=str(claims["aal"]) if claims.get("aal") is not None else None,
        mfa_verified=mfa_verified_from_claims(claims),
        claims=dict(claims),
    )


def bearer_token(authorization: str | None) -> str:
    """`Authorization: Bearer <JWT>` 헤더에서 토큰을 꺼낸다."""
    if not authorization:
        raise AuthError("Authorization: Bearer <JWT> 헤더가 필요합니다", code="missing_token")
    scheme, _, rest = authorization.strip().partition(" ")
    token = rest.strip()
    if scheme.lower() != "bearer" or not token:
        raise AuthError("Authorization 헤더는 'Bearer <JWT>' 형식이어야 합니다", code="missing_token")
    return token


class SupabaseAuth:
    """Settings 기반 JWT 검증기 (요청마다 만들지 말고 하나를 재사용)."""

    def __init__(
        self,
        settings: Settings,
        *,
        fetcher: Callable[[str], dict] | None = None,
        clock: Callable[[], float] | None = None,
        ttl_sec: float = DEFAULT_JWKS_TTL_SEC,
    ) -> None:
        self.settings = settings
        self.jwks_url = settings.jwks_url
        self.hmac_secret = settings.supabase_jwt_secret
        self.issuer = (settings.supabase_url.rstrip("/") + "/auth/v1") if settings.supabase_url else None
        self.require_aal2 = bool(settings.require_aal2)
        self._jwks = (
            JwksProvider(self.jwks_url, fetcher=fetcher, clock=clock, ttl_sec=ttl_sec)
            if self.jwks_url else None
        )
        self._clock = clock

    @property
    def configured(self) -> bool:
        return self._jwks is not None or bool(self.hmac_secret)

    def verify_token(self, token: str, *, now: datetime | None = None) -> dict:
        if not self.configured:
            raise AuthError(
                "JWT 검증 설정이 없습니다 — .env 에 SUPABASE_URL(또는 SUPABASE_JWKS_URL) 또는 SUPABASE_JWT_SECRET 을 채우세요.",
                status_code=503, code="auth_not_configured",
            )
        return verify_jwt(
            token,
            jwks=self._jwks,
            hmac_secret=self.hmac_secret,
            issuer=self.issuer,
            audience=DEFAULT_AUDIENCE,
            now=now,
        )

    def authenticate(self, token: str, *, now: datetime | None = None) -> President:
        claims = self.verify_token(token, now=now)
        president = president_from_claims(claims)
        if self.require_aal2 and not president.mfa_verified:
            raise AuthError(
                "MFA(TOTP) 세션(aal2)이 필요합니다 — /login 에서 이메일·비번 로그인 후 TOTP 6자리를 확인하세요.",
                status_code=403, code="mfa_required",
            )
        return president


# ────────────────────────────────────────────────────────────────────────
# 테스트·로컬 확인용 서명 도구 (실제 서비스 키 아님 — 테스트에서만 생성)
# ────────────────────────────────────────────────────────────────────────

def create_es256_test_key() -> dict:
    """테스트용 P-256 키쌍과 JWKS 항목을 만든다 (절대 운영 키로 쓰지 않는다)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    pub_numbers = private_key.public_key().public_numbers()
    kid = "test-kid-" + b64url_encode(pub_numbers.x.to_bytes(32, "big"))[:8]
    jwk = {
        "kty": "EC", "crv": "P-256", "alg": "ES256", "use": "sig", "kid": kid,
        "x": b64url_encode(pub_numbers.x.to_bytes(32, "big")),
        "y": b64url_encode(pub_numbers.y.to_bytes(32, "big")),
    }
    return {"private_key": private_key, "kid": kid, "jwk": jwk}


def sign_jwt(claims: Mapping[str, Any], *, private_key: Any, kid: str | None = None, alg: str = "ES256",
             header: Mapping[str, Any] | None = None) -> str:
    """테스트용 JWT 서명기 — ES256(EC 개인키) 만 지원."""
    hdr = {"alg": alg, "typ": "JWT"}
    if kid:
        hdr["kid"] = kid
    if header:
        hdr.update(header)
    head = b64url_encode(json.dumps(hdr, separators=(",", ":")).encode("utf-8"))
    body = b64url_encode(json.dumps(dict(claims), separators=(",", ":")).encode("utf-8"))
    signing_input = f"{head}.{body}".encode("ascii")
    if alg == "ES256":
        der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = asym_utils.decode_dss_signature(der)
        raw = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    else:  # pragma: no cover
        raise ValueError("테스트 서명기는 ES256 만 지원")
    return f"{head}.{body}.{b64url_encode(raw)}"


def sign_jwt_hs256(claims: Mapping[str, Any], secret: str) -> str:
    """테스트용 HS256 JWT 서명기."""
    head = b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    body = b64url_encode(json.dumps(dict(claims), separators=(",", ":")).encode("utf-8"))
    signing_input = f"{head}.{body}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{head}.{body}.{b64url_encode(sig)}"
