"""Signing configuration shared by API token creation and verification."""

import os


def load_jwt_secret() -> str:
    secret = os.getenv("JWT_SECRET", "")
    if (
        len(secret.strip().encode("utf-8")) < 32
        or secret.strip() == "CHANGE_ME_SECRET"
    ):
        raise RuntimeError("JWT_SECRET must be configured with a strong random secret of at least 32 bytes")
    return secret
