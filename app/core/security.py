"""Authentication primitives.

- Telegram Mini App auth: HMAC validation of WebApp initData (no passwords).
- Admin dashboard auth: env-bootstrapped credentials -> short-lived JWT.
- JWTs carry {sub, kind} where kind is "user" or "admin".
"""

import hashlib
import hmac
import json
import secrets
import time
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

import jwt

from app.config import get_settings

INITDATA_MAX_AGE = 3600  # seconds


class AuthError(Exception):
    pass


def validate_init_data(init_data: str, bot_token: str) -> dict:
    """Validate Telegram WebApp initData per official spec; returns the user dict."""
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception as exc:  # malformed query string
        raise AuthError("malformed initData") from exc

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise AuthError("missing hash")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received_hash):
        raise AuthError("bad signature")

    auth_date = int(pairs.get("auth_date", "0"))
    if auth_date and time.time() - auth_date > INITDATA_MAX_AGE:
        raise AuthError("initData expired")

    try:
        return json.loads(pairs.get("user", "{}"))
    except json.JSONDecodeError as exc:
        raise AuthError("bad user payload") from exc


def issue_token(subject: str, kind: str, extra: dict | None = None) -> str:
    settings = get_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": subject,
        "kind": kind,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=settings.jwt_ttl_hours)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    if extra:
        payload.update(extra)
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256")


def decode_token(token: str, expected_kind: str | None = None) -> dict:
    try:
        payload = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise AuthError("invalid token") from exc
    if expected_kind and payload.get("kind") != expected_kind:
        raise AuthError("wrong token kind")
    return payload


def verify_admin_login(username: str, password: str) -> bool:
    settings = get_settings()
    return hmac.compare_digest(username, settings.admin_username) and hmac.compare_digest(
        password, settings.admin_password
    )
