"""Real-database regression checks, isolated from legacy import-stub tests."""

import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def run_isolated(source, tmp_path):
    env = os.environ.copy()
    env.update(DATABASE_URL=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
               ADMIN_IDS="2", CHANNEL_ID="-1001", BOT_TOKEN="123456:test")
    result = subprocess.run([sys.executable, "-c", source], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_migration_removes_only_budget_data(tmp_path):
    run_isolated('''
import importlib.util
from datetime import date
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from models import Base, User, Tournament, Registration, JudgePayment, RegistrationCancellation

engine = create_engine("sqlite:///:memory:")
Base.metadata.create_all(engine)
assert "tournament_budgets" not in Base.metadata.tables
with Session(engine) as db:
    db.add(User(user_id=1, first_name="Иван", last_name="Иванов", function="Судья", category="ВК"))
    db.add(Tournament(tournament_id=1, month="Ноябрь", date=date(2026,11,21), name="Морозово"))
    db.flush()
    db.add(Registration(registration_id=1, user_id=1, tournament_id=1, status="approved"))
    db.add(JudgePayment(payment_id=1, user_id=1, tournament_id=1, amount=5000, is_paid=True,
                        last_payment_response_status="paid", reminder_sent=True))
    db.add(RegistrationCancellation(cancellation_id=1, registration_id=2, user_id=1,
                                    tournament_id=1, previous_status="approved"))
    db.commit()
spec = importlib.util.spec_from_file_location("remove_budgets", "alembic/versions/0006_remove_tournament_budgets.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)
with engine.begin() as connection:
    connection.execute(text("CREATE TABLE tournament_budgets (budget_id INTEGER PRIMARY KEY, tournament_id INTEGER, total_budget FLOAT, admin_profit FLOAT)"))
    connection.execute(text("CREATE INDEX idx_tournament_budget ON tournament_budgets(tournament_id)"))
    connection.execute(text("INSERT INTO tournament_budgets VALUES (1,1,20000,15000)"))
    tables = sorted(Base.metadata.tables)
    before = {t: connection.execute(text(f'SELECT * FROM {t}')).fetchall() for t in tables}
    schema_before = {t: connection.execute(text("SELECT sql FROM sqlite_master WHERE tbl_name=:name ORDER BY name"), {"name":t}).fetchall() for t in tables}
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()
        migration.upgrade()  # Fresh databases already lack the retired table.
        try:
            migration.downgrade()
        except RuntimeError as exc:
            assert "verified backup" in str(exc)
        else:
            raise AssertionError("Destructive fake downgrade must be refused")
    assert sorted(inspect(connection).get_table_names()) == tables
    assert not connection.execute(text("SELECT name FROM sqlite_master WHERE name='idx_tournament_budget'")).fetchall()
    after = {t: connection.execute(text(f'SELECT * FROM {t}')).fetchall() for t in tables}
    schema_after = {t: connection.execute(text("SELECT sql FROM sqlite_master WHERE tbl_name=:name ORDER BY name"), {"name":t}).fetchall() for t in tables}
    assert before == after
    assert schema_before == schema_after
    assert connection.execute(text("PRAGMA integrity_check")).scalar() == "ok"
    assert not connection.execute(text("PRAGMA foreign_key_check")).fetchall()
''', tmp_path)


def test_payment_confirmation_correction_and_admin_notice_without_budgets(tmp_path):
    run_isolated('''
import asyncio
from datetime import date, datetime, timedelta, timezone
from sqlalchemy import inspect
from database import engine, SessionLocal
from models import Base, User, Tournament, JudgePayment
from services.payment_system import PaymentSystem, PAYMENT_REMINDER_ACTION_QUESTION
from unittest.mock import patch

Base.metadata.create_all(engine)
assert "tournament_budgets" not in inspect(engine).get_table_names()
with SessionLocal() as db:
    for uid in (1,2):
        db.add(User(user_id=uid, first_name="Иван", last_name="Иванов", function="Судья", category="ВК"))
    db.add(Tournament(tournament_id=1, month="Ноябрь", date=date(2026, 11, 1), name="Морозово"))
    db.commit()
    db.add(JudgePayment(payment_id=1,user_id=1,tournament_id=1))
    db.commit()
class Bot:
    def __init__(self): self.messages=[]
    async def send_message(self, **kwargs): self.messages.append(kwargs)
bot=Bot()
system=PaymentSystem(bot)
async def check():
    # 09:00 → 17:00 МСК, вне ночной паузы независимо от времени запуска.
    with patch("services.payment_system.datetime") as clock:
        clock.now.return_value = datetime(2026, 11, 2, 6, tzinfo=timezone.utc)
        assert await system.handle_payment_confirmation(1,False,expected_user_id=1)
    assert bot.messages[-1]["chat_id"] == 2
    with SessionLocal() as db:
        p=db.get(JudgePayment,1)
        assert not p.is_paid and p.last_payment_response_status == "unpaid"
        assert p.reminder_sent and p.reminder_date is not None
        due=system._as_msk(p.last_payment_response_date)+timedelta(hours=8)
        should_send,_,action=system._should_send_judge_payment_reminder(p,due)
        assert should_send and action == PAYMENT_REMINDER_ACTION_QUESTION
    assert not await system.handle_payment_confirmation(1,True,5000,expected_user_id=999)
    assert await system.handle_payment_confirmation(1,True,5000,expected_user_id=1)
    assert await system.correct_paid_amount(1,6000,expected_user_id=1)
    with SessionLocal() as db:
        p=db.get(JudgePayment,1)
        assert p.is_paid and p.amount == 6000 and p.payment_date is not None
        assert p.last_payment_response_status == "paid"
        assert not system._should_send_judge_payment_reminder(p,system._as_msk(datetime.now(timezone.utc)))[0]
    assert bot.messages[-1]["chat_id"] == 1
    assert not await system.handle_payment_confirmation(1,True,7000,expected_user_id=1)
asyncio.run(check())
''', tmp_path)
