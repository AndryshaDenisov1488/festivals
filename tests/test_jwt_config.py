import os
import subprocess
import sys

import pytest

from jwt_config import load_jwt_secret


@pytest.mark.parametrize("secret", [None, "", "   ", "CHANGE_ME_SECRET", "x" * 31, " " * 40 + "short"])
def test_missing_or_weak_secret_is_rejected(monkeypatch, secret):
    if secret is None:
        monkeypatch.delenv("JWT_SECRET", raising=False)
    else:
        monkeypatch.setenv("JWT_SECRET", secret)
    with pytest.raises(RuntimeError, match="JWT_SECRET must be configured"):
        load_jwt_secret()


def test_configured_secret_is_preserved_for_existing_tokens(monkeypatch):
    secret = "configured-test-signing-secret-long-enough"
    monkeypatch.setenv("JWT_SECRET", secret)
    assert load_jwt_secret() == secret


@pytest.mark.parametrize("secret,success", [("", False), ("CHANGE_ME_SECRET", False),
                                           ("configured-test-signing-secret-long-enough", True)])
def test_api_import_fails_closed_before_serving_requests(secret, success):
    env = dict(os.environ, JWT_SECRET=secret, DATABASE_URL="sqlite:///:memory:",
               BOT_TOKEN="123:test-unused", ADMIN_IDS="123", CHANNEL_ID="123")
    result = subprocess.run([sys.executable, "-c", "from api.main import app; assert app"],
                            env=env, capture_output=True, text=True, timeout=30)
    if success:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert "JWT_SECRET must be configured" in result.stderr
