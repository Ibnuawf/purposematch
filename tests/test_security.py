"""Auth primitives: Telegram initData HMAC, JWT lifecycle, admin login."""

import hashlib
import hmac
import json
import time
from urllib.parse import urlencode

import pytest

from app.core.security import (
    AuthError,
    decode_token,
    issue_token,
    validate_init_data,
    verify_admin_login,
)

BOT_TOKEN = "12345:TESTTOKEN"


def signed_init_data(user: dict, auth_date: int | None = None) -> str:
    pairs = {
        "auth_date": str(auth_date or int(time.time())),
        "query_id": "AAA",
        "user": json.dumps(user, separators=(",", ":")),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    pairs["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(pairs)


class TestInitData:
    def test_valid_signature_accepted(self):
        user = {"id": 777, "first_name": "Test", "username": "tester"}
        parsed = validate_init_data(signed_init_data(user), BOT_TOKEN)
        assert parsed["id"] == 777

    def test_tampered_payload_rejected(self):
        data = signed_init_data({"id": 777})
        tampered = data.replace("777", "778")
        with pytest.raises(AuthError):
            validate_init_data(tampered, BOT_TOKEN)

    def test_wrong_bot_token_rejected(self):
        with pytest.raises(AuthError):
            validate_init_data(signed_init_data({"id": 1}), "999:OTHER")

    def test_expired_auth_date_rejected(self):
        stale = int(time.time()) - 7200
        with pytest.raises(AuthError):
            validate_init_data(signed_init_data({"id": 1}, auth_date=stale), BOT_TOKEN)

    def test_missing_hash_rejected(self):
        with pytest.raises(AuthError):
            validate_init_data("user=%7B%22id%22%3A1%7D&auth_date=1", BOT_TOKEN)


class TestJWT:
    def test_round_trip(self):
        token = issue_token("42", "user")
        payload = decode_token(token, expected_kind="user")
        assert payload["sub"] == "42"

    def test_kind_mismatch_rejected(self):
        token = issue_token("42", "user")
        with pytest.raises(AuthError):
            decode_token(token, expected_kind="admin")

    def test_garbage_rejected(self):
        with pytest.raises(AuthError):
            decode_token("not-a-jwt")


class TestAdminLogin:
    def test_default_env_credentials(self):
        # Defaults from Settings: admin / admin (dev only; overridden in prod)
        assert verify_admin_login("admin", "admin")
        assert not verify_admin_login("admin", "wrong")
        assert not verify_admin_login("someone", "admin")
