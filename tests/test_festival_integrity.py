"""Воспроизводимые проверки каналов на локальной синтетической SQLite."""
import asyncio
import importlib.util
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from openpyxl import load_workbook
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from api.routers import admin, registrations
from handlers import admin_handlers, user_handlers
from handlers.dashboard_handlers import _format_dashboard_message
from models import (Base, JudgePayment, NotificationBatch, NotificationDelivery,
                    Registration, RegistrationCancellation, Tournament, User)
from services import dashboard_service, delivery, payment_system
from services.excel_export import build_export_workbook
from services.registrations import (Conflict, add_registration, cancel_registration,
                                    decide, remove_tournament, serialize_writes)
from utils.date_utils import get_today


@pytest.fixture
def factory(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'fixture.db').as_posix()}", future=True)

    @event.listens_for(engine, "connect")
    def fk(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False, autoflush=False, future=True)
    for module in (admin, admin_handlers, user_handlers, delivery, dashboard_service, payment_system):
        monkeypatch.setattr(module, "SessionLocal", factory)
    with factory() as db:
        db.add_all([User(user_id=i, first_name="Тест", last_name="Судья",
                         function="Судья", category="1") for i in (1, 2)])
        db.add(Tournament(tournament_id=1, name="Тест", month="Май", date=get_today()))
        db.commit()
    yield factory
    engine.dispose()


def add_approved(db, user_id=1, amount=5000):
    db.add(Registration(user_id=user_id, tournament_id=1, status="approved"))
    db.add(JudgePayment(user_id=user_id, tournament_id=1, amount=amount, is_paid=True,
                        payment_date=datetime.utcnow()))
    db.commit()


def test_preserve_payroll_in_both_channels_and_sync(factory):
    with factory() as db:
        add_approved(db)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(registrations.cancel_registration(1, db, db.get(User, 1)))
        assert exc.value.status_code == 409
        db.rollback()
    cb = SimpleNamespace(data="confirm_cancel_1", from_user=SimpleNamespace(id=1),
                         answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()))
    asyncio.run(user_handlers.process_confirm_cancel(cb))
    assert "сверки" in cb.message.answer.await_args.args[0]
    with factory() as db:
        assert db.query(RegistrationCancellation).count() == 0
        assert db.query(Registration).count() == 1
        serialize_writes(db)
        with pytest.raises(Conflict):
            remove_tournament(db, db.get(Tournament, 1))
        db.rollback()
        db.query(Registration).update({"status": "rejected"})
        db.commit()
    asyncio.run(payment_system.PaymentSystem(None).sync_payment_records_for_today())
    with factory() as db:
        assert db.query(JudgePayment).one().amount == 5000


def test_parallel_registration_limit_and_repeat(factory):
    barrier = Barrier(2)

    def register(_):
        with factory() as db:
            barrier.wait(timeout=5)
            try:
                add_registration(db, 1, 1, 15)
                db.commit()
                return True
            except Conflict:
                return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(register, range(2))) == [False, True]
    with factory() as db:
        add_registration(db, 2, 1, 15)
        db.commit()
        decide(db, 1, "pending", "approved", 1)
        db.commit()
        with pytest.raises(Conflict):
            decide(db, 2, "pending", "approved", 1)
        db.rollback()
        assert db.query(JudgePayment).count() == 1
        assert db.get(Registration, 2).status == "pending"
        cancel_registration(db, 1, 1)
        db.commit()
        with pytest.raises(Conflict):
            cancel_registration(db, 1, 1)
        db.rollback()
        assert db.query(RegistrationCancellation).count() == 1
        with pytest.raises(Conflict):
            remove_tournament(db, db.get(Tournament, 1))


def test_calendar_dashboard_export_and_all_seasons(factory):
    with factory() as db:
        add_approved(db)
        add_approved(db, 2, 6000)
        db.add(RegistrationCancellation(user_id=1, tournament_id=1,
                                       registration_id=7, previous_status="approved"))
        db.commit()
        buffer, _, stats = build_export_workbook(db, "season", season_key="all")
        assert stats["total_earnings"] == 11000
        assert stats["unique_judges"] == 2
        sheet = load_workbook(buffer).worksheets[1]
        assert sheet["A5"].value != sheet["A6"].value
        assert not any("user_id" in sheet[f"A{n}"].value for n in (5, 6))
    report = admin.admin_registration_refusals_stats(season="all")
    assert report["season"]["refusals"] == 1
    users = admin.admin_list_users(search=None, season="all")
    assert sum(u["season_refusals"] for u in users) == 1
    metrics = asyncio.run(dashboard_service.get_dashboard_service().get_dashboard_data())
    assert metrics["judges"]["total"] == 2 and metrics["judges"]["active"] == 2
    assert "Даты решений" in _format_dashboard_message(metrics)


def test_email_result_is_checked(factory, monkeypatch):
    with factory() as db:
        db.get(User, 1).email = "test@example.invalid"
        db.add(JudgePayment(user_id=1, tournament_id=1))
        db.commit()
    monkeypatch.setattr(admin, "BOT_TOKEN", None)
    with patch("api.email_service.send_email", return_value=False):
        result = asyncio.run(admin.admin_earnings_request(admin.EarningsRequestIn(payment_ids=[1])))
        assert result == {"sent": 0, "delivered": 0, "recipients": 1, "failed": 1}


def test_idempotent_creation_delivery_and_uncertain_outcome(factory):
    actor = SimpleNamespace(user_id=1)
    payload = admin.TournamentCreateIn(command_id="same", name="Новое", date="2027-01-03", month="Декабрь")
    first = asyncio.run(admin.admin_create_tournament(payload, actor))
    second = asyncio.run(admin.admin_create_tournament(payload, actor))
    assert first == second and first["month"] == "Январь"
    payload.name = "Другое"
    with pytest.raises(HTTPException):
        asyncio.run(admin.admin_create_tournament(payload, actor))
    with factory() as db:
        assert db.query(Tournament).count() == 2
        assert db.query(NotificationBatch).count() == 1
        assert db.query(NotificationDelivery).count() == 2
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=[True, TimeoutError()]))
    asyncio.run(delivery.drain(bot))
    asyncio.run(delivery.drain(bot))
    with factory() as db:
        assert delivery.counts(db, "web-new:1:same") == {"sent": 1, "unknown": 1}
        assert db.query(NotificationBatch).one().payload is None
    assert bot.send_message.await_count == 2


def test_stale_send_is_visible_not_resent(factory):
    with factory() as db:
        delivery.enqueue(db, "test-1", {"text": "test"})
        db.commit()
        db.query(NotificationDelivery).update({
            "status": "sending", "updated_at": datetime.utcnow() - timedelta(hours=1),
        })
        db.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(delivery.drain(bot))
    bot.send_message.assert_not_awaited()
    with factory() as db:
        assert delivery.counts(db, "test-1") == {"unknown": 2}


def test_migrate_legacy_fk_with_verified_synthetic_snapshot(tmp_path):
    path = tmp_path / "synthetic.db"
    with closing(sqlite3.connect(path)) as old:
        old.executescript("""
            CREATE TABLE tournaments(tournament_id INTEGER PRIMARY KEY);
            CREATE TABLE registrations(registration_id INTEGER PRIMARY KEY, user_id INTEGER, tournament_id INTEGER REFERENCES tournaments);
            CREATE TABLE judge_payments(payment_id INTEGER PRIMARY KEY, user_id INTEGER, tournament_id INTEGER REFERENCES tournaments,
                amount REAL, is_paid INTEGER, payment_date DATETIME, last_payment_response_status TEXT,
                last_payment_response_date DATETIME);
            CREATE TABLE registration_cancellations(cancellation_id INTEGER PRIMARY KEY,
                tournament_id INTEGER REFERENCES tournaments ON DELETE CASCADE);
            INSERT INTO tournaments VALUES(11), (12);
            INSERT INTO registration_cancellations VALUES (11,11);
            INSERT INTO judge_payments VALUES(1,1,12,5000,1,NULL,NULL,NULL);
        """)
        old.executemany("INSERT INTO registration_cancellations VALUES(?, ?)", [(i, i) for i in range(1,11)])
        old.commit()
        with closing(sqlite3.connect(tmp_path / "before.db")) as snapshot:
            old.backup(snapshot)
            assert snapshot.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            expected = snapshot.execute("PRAGMA foreign_key_check").fetchall()
            assert len(expected) == 10
    spec = importlib.util.spec_from_file_location("integrity",
        Path(__file__).parents[1] / "alembic/versions/0007_festival_integrity.py")
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    engine = create_engine(f"sqlite:///{path.as_posix()}", future=True)
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            revision.upgrade()
    with engine.begin() as conn:
        assert inspect(conn).has_table("notification_batches")
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == expected
        assert conn.exec_driver_sql("SELECT count(*) FROM registration_cancellations").scalar() == 11
        with pytest.raises(IntegrityError, match="history"):
            conn.exec_driver_sql("DELETE FROM tournaments WHERE tournament_id=11")
        with pytest.raises(IntegrityError, match="history"):
            conn.exec_driver_sql("DELETE FROM tournaments WHERE tournament_id=12")
        with pytest.raises(IntegrityError, match="history"):
            conn.exec_driver_sql("DELETE FROM judge_payments")
        with pytest.raises(IntegrityError, match="history"):
            conn.exec_driver_sql("INSERT INTO tournaments VALUES(1)")
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").fetchall() == expected
        assert conn.exec_driver_sql("SELECT amount FROM judge_payments").scalar() == 5000
    engine.dispose()


def test_repeat_question_and_unpaid_reply(factory, monkeypatch):
    with factory() as db:
        db.add(Registration(user_id=1, tournament_id=1, status="approved"))
        db.add(JudgePayment(user_id=1, tournament_id=1))
        db.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    ps = payment_system.PaymentSystem(bot)
    monkeypatch.setattr(payment_system.PaymentSystem, "_should_send_judge_payment_reminder",
                        lambda *args: (True, "due", "question"))
    assert asyncio.run(ps.send_payment_reminders()) == 1
    assert asyncio.run(ps.send_payment_reminders()) == 0
    asyncio.run(delivery.drain(bot))
    asyncio.run(delivery.drain(bot))
    bot.send_message.assert_awaited_once()
    with factory() as db:
        payment = db.get(JudgePayment, 1)
        assert payment.reminder_date and payment.reminder_sent
    with patch.object(ps, "_notify_admin_about_unpaid_judge", new_callable=AsyncMock) as notify:
        assert asyncio.run(ps.handle_payment_confirmation(1, False, expected_user_id=1))
        assert asyncio.run(ps.handle_payment_confirmation(1, False, expected_user_id=1))
        notify.assert_awaited_once()


def test_manual_and_correction_steps(factory, monkeypatch):
    from aiogram.contrib.fsm_storage.memory import MemoryStorage
    from aiogram.dispatcher import FSMContext
    from states import ManualPaymentInput, CorrectEarnings
    from utils.fsm_guard import get_fsm_guard

    with factory() as db:
        db.add(Registration(user_id=1, tournament_id=1, status="approved"))
        db.add(JudgePayment(user_id=1, tournament_id=1))
        db.commit()
    monkeypatch.setattr(admin_handlers, "ADMIN_IDS", [1])
    monkeypatch.setattr(payment_system, "_payment_system", None)
    bot = SimpleNamespace(send_message=AsyncMock())
    message = SimpleNamespace(answer=AsyncMock(), text="5000", from_user=SimpleNamespace(id=1), bot=bot)
    cb = SimpleNamespace(data="manual_payment_judge_1", from_user=message.from_user,
                         answer=AsyncMock(), message=message, bot=bot)

    async def scenario():
        state = FSMContext(MemoryStorage(), chat=1, user=1)
        with patch.object(ManualPaymentInput.waiting_for_tournament_selection, "set",
                          side_effect=lambda: None) as set_selection:
            await admin_handlers.process_manual_payment_judge(cb, state)
            set_selection.assert_awaited_once()
        cb.data = "manual_payment_tournament_1"
        with patch.object(ManualPaymentInput.waiting_for_amount, "set",
                          side_effect=lambda: None) as set_amount:
            await admin_handlers.process_manual_payment_tournament(cb, state)
            set_amount.assert_awaited_once()
        await admin_handlers.process_manual_payment_amount(message, state)
        cb.data = "correct_earnings_tournament_1"
        with patch.object(CorrectEarnings.waiting_for_amount, "set",
                          side_effect=lambda: None) as set_correct:
            await user_handlers.process_correct_earnings_tournament(cb, state)
            set_correct.assert_awaited_once()
        assert (await state.get_data())["payment_id"] == 1
        await get_fsm_guard().sync(1, state)
        get_fsm_guard().end_session(1)

    asyncio.run(scenario())
    with factory() as db:
        assert db.query(JudgePayment).one().amount == 5000
        assert db.query(JudgePayment).one().is_paid


def test_callback_ids_never_reused(factory):
    with factory() as db:
        add_registration(db, 1, 1, 15)
        db.commit()
        decide(db, 1, "pending", "approved", 15)
        db.commit()
        cancel_registration(db, 1, 1)
        db.commit()
        reg, _ = add_registration(db, 1, 1, 15)
        db.commit()
        assert reg.registration_id > 1
        with pytest.raises(Conflict):
            cancel_registration(db, 1, 1)
        db.rollback()
        decide(db, reg.registration_id, "pending", "approved", 15)
        db.commit()
        assert db.query(JudgePayment).one().payment_id > 1
        first = delivery.create_event(db, "Первый", get_today(), "first")
        db.commit()
        serialize_writes(db)
        remove_tournament(db, db.get(Tournament, first))
        db.commit()
        second = delivery.create_event(db, "Второй", get_today(), "second")
        assert second > first


def test_quiet_hours_keep_queued_payment_question(factory):
    with factory() as db:
        db.add(Registration(user_id=1, tournament_id=1, status="approved"))
        db.add(JudgePayment(user_id=1, tournament_id=1))
        delivery.enqueue(db, "night", {"text": "test", "payment_id": 1}, [(1, None)])
        db.commit()
    with patch.object(delivery, "datetime", wraps=datetime) as now:
        now.now.return_value = datetime(2026, 12, 26, 23, 45)
        assert not delivery._claim(("night", 1, "telegram"))
    with factory() as db:
        entry = db.query(NotificationDelivery).one()
        assert entry.status == "queued" and entry.updated_at > datetime.utcnow()


@pytest.mark.parametrize("admin_mode", [False, True])
def test_pending_amount_cannot_move_to_different_payment(factory, monkeypatch, admin_mode):
    from aiogram.contrib.fsm_storage.memory import MemoryStorage
    from aiogram.dispatcher import FSMContext
    from states import CorrectEarnings, ManualPaymentInput
    from utils.fsm_guard import get_fsm_guard

    with factory() as db:
        db.add(Tournament(tournament_id=2, name="Второй", month="Май", date=get_today()))
        for tid in (1, 2):
            db.add(Registration(user_id=1, tournament_id=tid, status="approved"))
            db.add(JudgePayment(payment_id=tid, user_id=1, tournament_id=tid,
                                amount=5000, is_paid=not admin_mode))
        db.commit()

    monkeypatch.setattr(admin_handlers, "ADMIN_IDS", [1])
    service = SimpleNamespace(handle_payment_confirmation=AsyncMock(), correct_paid_amount=AsyncMock())
    monkeypatch.setattr(payment_system, "_payment_system", service)
    msg = SimpleNamespace(answer=AsyncMock(), from_user=SimpleNamespace(id=1), bot=AsyncMock())
    cb = SimpleNamespace(from_user=msg.from_user, message=msg, bot=msg.bot, answer=AsyncMock())
    state = FSMContext(MemoryStorage(), chat=1, user=1)

    async def select(payment_id):
        if admin_mode:
            cb.data = "manual_payment_judge_1"
            with patch.object(ManualPaymentInput.waiting_for_tournament_selection, "set", new_callable=AsyncMock):
                await admin_handlers.process_manual_payment_judge(cb, state)
            cb.data = f"manual_payment_tournament_{payment_id}"
            with patch.object(ManualPaymentInput.waiting_for_amount, "set", new_callable=AsyncMock):
                await admin_handlers.process_manual_payment_tournament(cb, state)
        else:
            cb.data = f"correct_earnings_tournament_{payment_id}"
            with patch.object(CorrectEarnings.waiting_for_amount, "set", new_callable=AsyncMock):
                await user_handlers.process_correct_earnings_tournament(cb, state)
        assert (await state.get_data())["payment_id"] == payment_id

    async def scenario():
        handler = (admin_handlers.process_manual_payment_amount if admin_mode
                   else user_handlers.process_correct_earnings_amount)
        await select(1)
        msg.text = "6100"
        await handler(msg, state)
        previous = (await state.get_data())["pending_amount"]
        assert previous == {"payment_id": 1, "value": 6100}
        await select(2)
        assert "pending_amount" not in await state.get_data()
        msg.text = "да"
        await handler(msg, state)
        # Даже если запоздавший обработчик A записал свой черновик после выбора B.
        await state.update_data(pending_amount=previous)
        await handler(msg, state)
        service.handle_payment_confirmation.assert_not_called()
        service.correct_paid_amount.assert_not_called()
        msg.text = "7200"
        await handler(msg, state)
        msg.text = "да"
        await handler(msg, state)
        if admin_mode:
            service.handle_payment_confirmation.assert_awaited_once_with(2, True, 7200)
        else:
            service.correct_paid_amount.assert_awaited_once_with(2, 7200, expected_user_id=1)
        get_fsm_guard().end_session(1)

    asyncio.run(scenario())


def test_delete_confirmation_is_bound_to_step(factory, monkeypatch):
    from aiogram.contrib.fsm_storage.memory import MemoryStorage
    from aiogram.dispatcher import FSMContext
    from states import DeleteTournament

    monkeypatch.setattr(admin_handlers, "ADMIN_IDS", [1])
    with factory() as db:
        db.add(Tournament(tournament_id=2, name="Второй", month="Май", date=get_today()))
        db.commit()
    state = FSMContext(MemoryStorage(), chat=1, user=1)
    msg = SimpleNamespace(edit_text=AsyncMock())
    cb = SimpleNamespace(message=msg, from_user=SimpleNamespace(id=1), answer=AsyncMock())

    async def select(tid):
        cb.data = f"delete_tournament_{tid}"
        with patch.object(DeleteTournament.waiting_for_confirmation, "set", new_callable=AsyncMock):
            await admin_handlers.process_delete_tournament(cb, state)
        return msg.edit_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data

    async def scenario():
        stale = await select(1)
        same_id = await select(2)
        fresh = await select(2)
        assert len(fresh.encode()) <= 64
        for cb.data in (stale, same_id, "delete_confirm_yes", "delete_confirm_no"):
            await admin_handlers.process_delete_confirm(cb, state)
            assert cb.answer.await_args.kwargs["show_alert"]
            assert (await state.get_data())["tournament_id"] == 2
        with factory() as db:
            assert db.query(Tournament).count() == 2
        cb.data = fresh
        with patch("utils.season.is_active_tournament_date", return_value=True):
            await admin_handlers.process_delete_confirm(cb, state)

    asyncio.run(scenario())
    with factory() as db:
        assert db.query(Tournament).one().tournament_id == 1
        assert db.query(NotificationBatch).one().event_id == "deleted:2"


def test_dashboard_scopes_current_season_and_reports_finance_failure(factory):
    from handlers.dashboard_handlers import _format_detailed_stats_message
    service = dashboard_service.get_dashboard_service()
    following = service._get_current_season_end() + timedelta(days=1)
    with factory() as db:
        db.add(Tournament(tournament_id=2, name="Будущий", month="Июль", date=following))
        db.add(Registration(user_id=2, tournament_id=2, status="approved"))
        db.commit()
    data = asyncio.run(service.get_dashboard_data())
    assert data["tournaments"]["total_season"] == data["tournaments"]["planned"] == 1
    assert data["judges"]["active"] == 0
    assert data["judges"]["most_active"]["name"] == "Нет данных"
    with patch.object(service.session, "query", side_effect=RuntimeError("test")):
        data["finances"] = asyncio.run(service._get_finances_stats())
    for render in (_format_dashboard_message, _format_detailed_stats_message):
        report = render(data)
        assert "Финансовая статистика недоступна" in report and "0 руб." not in report


def test_dashboard_refusals_do_not_turn_query_error_into_full_score(factory):
    from handlers.dashboard_handlers import _format_detailed_stats_message
    service = dashboard_service.get_dashboard_service()
    data = asyncio.run(service.get_dashboard_data())
    assert data["refusals"]["season_refusals"] == 0
    with patch.object(service.session, "query", side_effect=RuntimeError("test")):
        data["refusals"] = asyncio.run(service._get_refusals_stats())
    for render in (_format_dashboard_message, _format_detailed_stats_message):
        report = render(data)
        assert "Статистика отказов недоступна" in report
        assert "Ответственность судей" not in report
        assert "Доля от всех одобрений" not in report


@pytest.mark.parametrize("value", ["", "  ", " ЯЯ ", "Я" * 201])
def test_bad_event_name_does_not_change_event_or_enqueue(factory, value):
    actor = SimpleNamespace(user_id=1)
    create = admin.TournamentCreateIn(command_id="n", name=value, date="2027-01-03", month="Май")
    change = admin.TournamentUpdateIn(name=value, date="2027-01-03")
    for action in (admin.admin_create_tournament(create, actor), admin.admin_update_tournament(1, change, actor)):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(action)
        assert exc.value.status_code == 400
    message = SimpleNamespace(text=value, answer=AsyncMock())
    asyncio.run(admin_handlers.process_edit_tournament_new_name(message, AsyncMock()))
    assert "3 до 200" in message.answer.await_args.args[0]
    with factory() as db:
        event = db.query(Tournament).one()
        assert (event.name, event.date) == ("Тест", get_today())
        assert not db.query(NotificationBatch).count()


@pytest.mark.parametrize("length", [3, 200])
def test_valid_event_changes_and_supersession(factory, length):
    actor = SimpleNamespace(user_id=1)
    name = "Я" * length
    asyncio.run(admin.admin_update_tournament(1, admin.TournamentUpdateIn(name=f"  {name} "), actor))
    asyncio.run(admin.admin_update_tournament(1, admin.TournamentUpdateIn(date="2027-01-03"), actor))
    with factory() as db:
        assert db.get(Tournament, 1).name == name
        assert db.query(NotificationBatch).count() == 2
        assert db.query(NotificationDelivery).filter_by(status="skipped").count() == 2
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(delivery.drain(bot))
    assert bot.send_message.await_count == 2
    assert all("03.01.2027" in call.args[1] for call in bot.send_message.await_args_list)


def test_delayed_announcement_cannot_follow_deletion(factory):
    from aiogram.utils.exceptions import RetryAfter
    actor = SimpleNamespace(user_id=1)
    payload = admin.TournamentCreateIn(command_id="retry", name="Новый", date="2027-01-03", month="Май")
    first = asyncio.run(admin.admin_create_tournament(payload, actor))
    tid = first["tournament_id"]
    delivered = {1: [], 2: []}

    async def send(recipient, text, **kwargs):
        if recipient == 1 and "Добавлен" in text:
            raise RetryAfter(120)
        delivered[recipient].append(text)

    bot = SimpleNamespace(send_message=send)
    asyncio.run(delivery.drain(bot))
    with factory() as db:
        assert delivery.counts(db, "web-new:1:retry") == {"sent": 1, "queued": 1}
        assert db.get(NotificationBatch, "web-new:1:retry").payload
    asyncio.run(admin.admin_delete_tournament(tid, actor))
    assert asyncio.run(admin.admin_create_tournament(payload, actor)) == first
    asyncio.run(delivery.drain(bot))
    with factory() as db:
        assert delivery.counts(db, "web-new:1:retry") == {"sent": 1, "skipped": 1}
        assert db.get(NotificationBatch, "web-new:1:retry").payload is None
        assert db.get(Tournament, tid) is None
    assert len(delivered[1]) == 1 and "удалён" in delivered[1][0]
    assert len(delivered[2]) == 2 and "удалён" in delivered[2][-1]


def test_retry_of_inflight_update_rechecks_version(factory):
    actor = SimpleNamespace(user_id=1)
    with factory() as db:
        db.get(User, 1).email = "test@example.invalid"
        db.commit()
    asyncio.run(admin.admin_update_tournament(1, admin.TournamentUpdateIn(name="Изменён"), actor))
    with factory() as db:
        key = (db.query(NotificationBatch).one().event_id, 1, "mail")
    assert delivery._claim(key)
    asyncio.run(admin.admin_delete_tournament(1, actor))
    delivery._finish(key, "queued")
    assert delivery._claim(key) is None
    with factory() as db:
        assert db.get(NotificationDelivery, key).status == "skipped"
        assert db.get(NotificationBatch, key[0]).payload is None


def test_empty_skipped_and_interrupted_delivery_release_payload(factory):
    actor = SimpleNamespace(user_id=1)
    with factory() as db:
        delivery.enqueue(db, "empty", {"text": "test"}, [])
        delivery.enqueue(db, "blocked", {"text": "test"}, [(1, None)])
        delivery.enqueue(db, "interrupted", {"text": "test"}, [(2, None)])
        db.get(User, 1).is_blocked = True
        db.commit()
        db.query(NotificationDelivery).filter_by(event_id="interrupted").update({
            "status": "sending", "updated_at": datetime.utcnow() - timedelta(hours=1),
        })
        db.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(delivery.drain(bot))
    with factory() as db:
        assert db.query(NotificationBatch).filter(NotificationBatch.payload.isnot(None)).count() == 0
        assert delivery.counts(db, "blocked") == {"skipped": 1}
        assert delivery.enqueue(db, "empty", {"text": "test"})[1] is False
    page = admin.unknown_deliveries(0, actor)
    assert page["total"] == 1 and "payload" not in page["items"][0]
    receipt = admin.DeliveryReceipt(**page["items"][0])
    admin.review_delivery(receipt, actor)
    with pytest.raises(HTTPException) as exc:
        admin.review_delivery(receipt, actor)
    assert exc.value.status_code == 409
    assert not admin.unknown_deliveries(0, actor)["items"]
    asyncio.run(delivery.drain(bot))
    bot.send_message.assert_not_awaited()


def test_recover_missed_reminder_during_same_day_only(factory, monkeypatch):
    now = datetime.combine(get_today(), datetime.min.time())
    with factory() as db:
        db.get(Tournament, 1).date = get_today() + timedelta(days=1)
        db.add(Registration(user_id=1, tournament_id=1, status="approved"))
        db.commit()
        monkeypatch.delenv("FESTIVAL_CATCHUP_DATE", raising=False)
        delivery.enqueue_tomorrow(db, now.replace(hour=17))
        monkeypatch.setenv("FESTIVAL_CATCHUP_DATE", (get_today() - timedelta(days=1)).isoformat())
        delivery.enqueue_tomorrow(db, now.replace(hour=17))
        assert not db.query(NotificationBatch).count()
        monkeypatch.setenv("FESTIVAL_CATCHUP_DATE", get_today().isoformat())
        for hour, expected in ((14, 0), (16, 1), (23, 1)):
            delivery.enqueue_tomorrow(db, now.replace(hour=hour))
            db.commit()
            assert db.query(NotificationBatch).count() == expected
    bot = SimpleNamespace(send_message=AsyncMock())
    asyncio.run(delivery.drain(bot))
    with factory() as db:
        delivery.enqueue_tomorrow(db, now.replace(hour=23))
        db.commit()
        assert db.query(NotificationDelivery).count() == 1
    asyncio.run(delivery.drain(bot))
    bot.send_message.assert_awaited_once()


def test_daily_reminder_does_not_require_catchup(factory, monkeypatch):
    monkeypatch.delenv("FESTIVAL_CATCHUP_DATE", raising=False)
    with factory() as db:
        db.get(Tournament, 1).date = get_today() + timedelta(days=1)
        db.add(Registration(user_id=1, tournament_id=1, status="approved"))
        db.commit()
        now = datetime.combine(get_today(), datetime.min.time()).replace(hour=15)
        delivery.enqueue_tomorrow(db, now, scheduled=True)
        db.commit()
        assert db.query(NotificationDelivery).count() == 1
