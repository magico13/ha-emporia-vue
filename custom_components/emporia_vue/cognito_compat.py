"""Compatibility and startup-speed shims for PyEmVue's Cognito sign-in.

* pycognito 2024.5.1 mishandles text/bytes in OIDC access-token hashes (at_hash).
* PyEmVue's sign-in was slow to start (magico13/ha-emporia-vue#490): every Cognito
  object built its own boto3 client, which walks the AWS credential chain (IMDS
  probes, ~2 s each when there is no IMDS) and uses botocore's 60 s connect
  timeout, and the user-pool JWKS was downloaded 3-4 times with per-address
  timeouts. The shims below create an unsigned client with short timeouts once per
  process, share it, and download the JWKS once. They work on top of whatever
  pyemvue release is installed, so no new package requirement is needed.
"""

import base64
import hashlib
import hmac
from importlib.metadata import version
import threading
from typing import Any

from botocore import UNSIGNED
from botocore.config import Config as BotoConfig
import jwt
import pyemvue.auth
from pycognito import Cognito
from pycognito.exceptions import TokenVerificationException
import requests

CONNECT_TIMEOUT = 6.0
READ_TIMEOUT = 10.0
JWKS_TIMEOUT = 5.0

_lock = threading.Lock()
_shared_client: Any = None
_shared_jwks: dict[str, Any] | None = None


def cognito_client_config() -> BotoConfig:
    """Cognito sign-in is unauthenticated: never look for AWS credentials."""
    return BotoConfig(
        signature_version=UNSIGNED,
        connect_timeout=CONNECT_TIMEOUT,
        read_timeout=READ_TIMEOUT,
        retries={"max_attempts": 1, "mode": "standard"},
    )


def reset_shared_state() -> None:
    """Forget the shared client and JWKS (for tests)."""
    global _shared_client, _shared_jwks
    with _lock:
        _shared_client = None
        _shared_jwks = None


def _decode_token_unverified(self: Any, token: str, verify_exp: bool = False) -> dict:
    """Read a token's claims (its expiry) without downloading the JWKS.

    PyEmVue's own version fetches the JWKS per Auth object just to verify a
    signature it never relies on: Cognito issued the token over TLS moments ago
    and the Emporia API validates it on every call.
    """
    return jwt.api_jwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": verify_exp,
            "verify_iat": False,
            "verify_nbf": False,
            "verify_aud": False,
            "verify_iss": False,
        },
    )


class EmporiaCognito(Cognito):
    """Cognito client that starts fast and verifies JWTs incl. federated at_hash."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Create the client unsigned with short timeouts, sharing one per process."""
        global _shared_client
        custom_client = kwargs.get("session") is not None or kwargs.get(
            "boto3_client_kwargs"
        )
        if not custom_client:
            kwargs.setdefault("botocore_config", cognito_client_config())
        super().__init__(*args, **kwargs)
        if custom_client:
            return
        with _lock:
            if _shared_client is None:
                _shared_client = self.client
            else:
                self.client = _shared_client

    def get_keys(self) -> dict[str, Any]:
        """Return the pool JWKS, downloaded once per process."""
        global _shared_jwks
        if self.pool_jwk:
            return self.pool_jwk
        with _lock:
            if _shared_jwks is None:
                response = requests.get(
                    f"{self.user_pool_url}/.well-known/jwks.json", timeout=JWKS_TIMEOUT
                )
                response.raise_for_status()
                _shared_jwks = response.json()
            self.pool_jwk = _shared_jwks
        return self.pool_jwk

    def verify_token(self, token: str, id_name: str, token_use: str) -> dict[str, Any]:
        """Validate signed claims before updating the client's token state."""
        if version("pycognito") != "2024.5.1":
            return super().verify_token(token, id_name, token_use)
        try:
            key = jwt.PyJWK(self.get_key(jwt.get_unverified_header(token)["kid"]))
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256"],
                issuer=self.user_pool_url,
                audience=self.client_id if token_use == "id" else None,
                options={
                    "require": ["iss", "exp", "token_use"]
                    + (["aud"] if token_use == "id" else ["client_id"]),
                    "verify_iat": False,
                },
            )
            if claims["token_use"] != token_use:
                raise ValueError("Unexpected token use")
            if token_use == "access" and claims["client_id"] != self.client_id:
                raise ValueError("Unexpected access-token client")
            if "iat" in claims:
                int(claims["iat"])
            if "at_hash" in claims:
                # Cognito signs with RS256, so OIDC at_hash uses half of SHA-256.
                digest = hashlib.sha256(self.access_token.encode("ascii")).digest()
                expected = base64.urlsafe_b64encode(digest[:16]).rstrip(b"=")
                if not hmac.compare_digest(expected, claims["at_hash"].encode("ascii")):
                    raise ValueError("Access-token hash mismatch")
        except (
            jwt.PyJWTError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
        ) as err:
            raise TokenVerificationException(
                "Cognito token verification failed"
            ) from err

        setattr(self, id_name, token)
        setattr(self, f"{token_use}_claims", claims)
        return claims


def apply_cognito_compat() -> None:
    """Rebind PyEmVue's Cognito client and token-expiry reader (idempotent)."""
    if pyemvue.auth.Cognito is Cognito:
        pyemvue.auth.Cognito = EmporiaCognito
    auth_cls = pyemvue.auth.Auth
    if getattr(auth_cls, "_decode_token", None) is not _decode_token_unverified:
        auth_cls._decode_token = _decode_token_unverified
