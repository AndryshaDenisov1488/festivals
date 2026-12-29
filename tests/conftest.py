import importlib

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def auth_db(monkeypatch, tmp_path):
    monkeypatch.setenv("BOT_TOKEN", "12345:unused-test-token")
    monkeypatch.setenv("ADMIN_IDS", "123")
    monkeypatch.setenv("CHANNEL_ID", "123")
    monkeypatch.setenv("JWT_SECRET", "isolated-test-signing-secret-at-least-32-bytes")
    auth = importlib.import_module("api.routers.auth")
    from models import Base, User
    engine = create_engine("sqlite:///" + str(tmp_path / "auth.db"))
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(auth, "SessionLocal", factory)
    with factory() as db:
        db.add(User(user_id=123, first_name="Имя", last_name="Фамилия", function="Судья", category="1", email="judge@example.com",
                    email_verified=False, email_verification_code="long-random-token123", email_verification_expires_at=None))
        db.commit()
    yield auth, factory, User
    engine.dispose()
