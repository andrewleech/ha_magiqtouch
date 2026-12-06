"""Synthetic Cognito token verification tests."""

import json
import time
from unittest.mock import AsyncMock

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from custom_components.magiqtouch.vendor.mandate.client import Cognito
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
