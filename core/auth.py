"""Firma y verificación de tokens del panel y estado anti-CSRF de Google OAuth2."""
import base64
import hashlib
import hmac
import json
import secrets
import time

from core.config import settings

OAUTH_STATE_TTL_SECONDS = 600


def _token_key() -> bytes:
    return (settings.SECRET_KEY or f"dashboard:{settings.DASHBOARD_PASSWORD}").encode()


def _sign(data: str) -> str:
    return hmac.new(_token_key(), data.encode(), hashlib.sha256).hexdigest()


def create_token(
    sub: str,
    role: str,
    salon_id: str | None = None,
    source: str = "db",
) -> str:
    payload = {
        "sub": sub,
        "role": role,
        "salon_id": salon_id,
        "src": source,
        "exp": int(time.time()) + settings.TOKEN_TTL_HOURS * 3600,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{b64}.{_sign(b64)}"


def decode_token(token: str | None) -> dict | None:
    if not token:
        return None
    try:
        b64, sig = token.rsplit(".", 1)
        if not hmac.compare_digest(sig, _sign(b64)):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if int(payload.get("exp", 0)) <= time.time():
            return None
        if not payload.get("sub") or not payload.get("role"):
            return None
        return payload
    except Exception:
        return None


def create_oauth_state() -> str:
    raw = f"{secrets.token_urlsafe(16)}.{int(time.time()) + OAUTH_STATE_TTL_SECONDS}"
    return f"{raw}.{_sign(f'oauth_state:{raw}')}"


def verify_oauth_state(state: str | None) -> bool:
    if not state:
        return False
    try:
        nonce, exp, sig = state.rsplit(".", 2)
        raw = f"{nonce}.{exp}"
        return hmac.compare_digest(sig, _sign(f"oauth_state:{raw}")) and int(exp) > time.time()
    except Exception:
        return False
