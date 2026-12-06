"""Synthetic Cognito token verification tests."""

import base64
import datetime
import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from custom_components.magiqtouch.vendor.mandate.aws_srp import AWSSRP
from custom_components.magiqtouch.vendor.mandate.client import Cognito, CognitoError
from custom_components.magiqtouch.vendor.mandate.exceptions import TokenVerificationException


@pytest.fixture
def cognito_tokens():
    client = Cognito("ap-southeast-2_test", "synthetic-client")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    client.get_key = AsyncMock(return_value=jwk)
    claims = {
        "iss": "https://cognito-idp.ap-southeast-2.amazonaws.com/ap-southeast-2_test",
        "exp": int(time.time()) + 3600,
        "token_use": "id",
        "aud": "synthetic-client",
    }

    def sign(**overrides):
        return jwt.encode(
            {**claims, **overrides}, key, algorithm="RS256", headers={"kid": "test"}
        )

    return client, sign


@pytest.mark.asyncio
async def test_valid_id_token(cognito_tokens):
    client, sign = cognito_tokens
    token = sign()
    await client.verify_token(token, "id_token", "id")
    assert client.id_token == token


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"aud": "another-client"},
    {"iss": "https://example.invalid"},
    {"token_use": "access"},
    {"exp": 1},
])
async def test_rejects_wrong_id_token_claims(cognito_tokens, override):
    client, sign = cognito_tokens
    with pytest.raises(TokenVerificationException):
        await client.verify_token(sign(**override), "id_token", "id")


@pytest.mark.asyncio
async def test_access_token_checks_client_id(cognito_tokens):
    client, sign = cognito_tokens
    token = sign(token_use="access", client_id="synthetic-client")
    await client.verify_token(token, "access_token", "access")
    assert client.access_token == token
    with pytest.raises(TokenVerificationException):
        await client.verify_token(
            sign(token_use="access", client_id="wrong-client"), "access_token", "access"
        )


def test_cognito_timestamp_is_english_utc():
    local = datetime.datetime(
        2026, 12, 7, 9, 48, 34, tzinfo=datetime.timezone(datetime.timedelta(hours=11))
    )
    assert AWSSRP.get_cognito_formatted_timestamp(local) == "Sun Dec 6 22:48:34 UTC 2026"


@pytest.mark.asyncio
@pytest.mark.parametrize("server_username,session", [
    ("server-alias", "synthetic-session"),
    (None, None),
])
async def test_complete_srp_exchange(cognito_tokens, monkeypatch, server_username, session):
    client, sign = cognito_tokens
    client.username = "alias@example.invalid"
    password = "synthetic-password"
    srp_user = "internal-user"
    secret = b"synthetic-block"
    timestamp = "Sun Dec 6 22:48:34 UTC 2026"
    monkeypatch.setattr(
        AWSSRP, "get_cognito_formatted_timestamp", staticmethod(lambda _: timestamp)
    )
    # A deterministic synthetic server independently computes the shared secret.
    probe = AWSSRP(client.username, password, client.user_pool_id, client.client_id)
    n, g, k = probe.big_n, probe.g, probe.k

    def padded(num):
        raw = num.to_bytes(max(1, (num.bit_length() + 7) // 8), "big")
        return b"\x00" + raw if raw[0] & 128 else raw

    salt, b = 123456789, 987654321
    identity = client.user_pool_id.split("_")[1] + srp_user
    x = int.from_bytes(hashlib.sha256(
        padded(salt) + hashlib.sha256((identity + ":" + password).encode()).digest()
    ).digest(), "big")
    verifier = pow(g, x, n)
    big_b = (k * verifier + pow(g, b, n)) % n
    id_token = sign()
    access_token = sign(token_use="access", client_id=client.client_id)
    calls = []

    async def post(_session, target, payload):
        calls.append(target)
        if target == "InitiateAuth":
            assert payload["AuthFlow"] == "USER_SRP_AUTH"
            assert payload["AuthParameters"]["USERNAME"] == client.username
            big_a = int(payload["AuthParameters"]["SRP_A"], 16)
            u = int.from_bytes(hashlib.sha256(
                padded(big_a) + padded(big_b)
            ).digest(), "big")
            shared = pow(big_a * pow(verifier, u, n), b, n)
            prk = hmac.digest(padded(u), padded(shared), "sha256")
            key = hmac.digest(prk, b"Caldera Derived Key\x01", "sha256")[:16]
            signature = hmac.digest(
                key, identity.encode() + secret + timestamp.encode(), "sha256"
            )
            post.expected = base64.b64encode(signature).decode()
            params = {
                "USER_ID_FOR_SRP": srp_user,
                "SALT": format(salt, "x"),
                "SRP_B": format(big_b, "x"),
                "SECRET_BLOCK": base64.b64encode(secret).decode(),
            }
            if server_username:
                params["USERNAME"] = server_username
            return {
                "ChallengeName": "PASSWORD_VERIFIER",
                "ChallengeParameters": params,
                **({"Session": session} if session else {}),
            }
        assert target == "RespondToAuthChallenge"
        assert payload.get("Session") == session
        assert ("Session" in payload) == bool(session)
        assert payload["ChallengeResponses"] == {
            "USERNAME": server_username or client.username,
            "TIMESTAMP": timestamp,
            "PASSWORD_CLAIM_SECRET_BLOCK": base64.b64encode(secret).decode(),
            "PASSWORD_CLAIM_SIGNATURE": post.expected,
        }
        return {"AuthenticationResult": {
            "IdToken": id_token, "AccessToken": access_token,
            "RefreshToken": "synthetic-refresh", "TokenType": "Bearer",
        }}

    monkeypatch.setattr(client, "_cognito_post", post)
    await client.authenticate(password)
    assert calls == ["InitiateAuth", "RespondToAuthChallenge"]
    assert client.id_token == id_token
    assert client.access_token == access_token


@pytest.mark.asyncio
async def test_cognito_error_log_excludes_response_message(caplog):
    from unittest.mock import MagicMock

    client = Cognito("ap-southeast-2_test", "synthetic-client")
    response = MagicMock()
    response.json = AsyncMock(return_value={
        "__type": "NotAuthorizedException", "message": "private-account-detail",
    })
    session = MagicMock()
    session.post.return_value.__aenter__.return_value = response
    with pytest.raises(CognitoError):
        await client._cognito_post(session, "RespondToAuthChallenge", {})
    assert "RespondToAuthChallenge failed: NotAuthorizedException" in caplog.text
    assert "private-account-detail" not in caplog.text
