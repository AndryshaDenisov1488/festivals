import os
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.contrib.fsm_storage.memory import MemoryStorage
from aiogram.dispatcher import FSMContext
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("BOT_TOKEN", "123456:test")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("CHANNEL_ID", "-1001")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from handlers import user_handlers as handlers
from models import Base, JudgePayment, Tournament, User
from services import payment_system
from utils.fsm_guard import get_fsm_guard


class PaymentButtons(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)
        with self.session() as db:
            db.add(User(user_id=42, first_name="Тест", last_name="Судья", function="Судья", category="1"))
            db.add(Tournament(tournament_id=1, name="Каток & лёд", date=date.today(), month="Март"))
            db.add(JudgePayment(payment_id=7, user_id=42, tournament_id=1))
            db.commit()
        self.bot = AsyncMock()
        self.state = FSMContext(MemoryStorage(), chat=42, user=42)
        self.addCleanup(get_fsm_guard().end_session, 42)
        self.msg = SimpleNamespace(bot=self.bot, from_user=SimpleNamespace(id=42),
                                   answer=AsyncMock(), edit_reply_markup=AsyncMock())
        self.cb = SimpleNamespace(message=self.msg, bot=self.bot, from_user=self.msg.from_user,
                                  data="payment_yes_7", answer=AsyncMock())
        for module in (handlers, payment_system):
            db_patch = patch.object(module, "SessionLocal", self.session)
            db_patch.start()
            self.addCleanup(db_patch.stop)
        service = patch.object(payment_system, "_payment_system", payment_system.PaymentSystem(self.bot))
        service.start()
        self.addCleanup(service.stop)

    def check_payment(self, expected):
        with self.session() as db:
            p = db.get(JudgePayment, 7)
            self.assertEqual((p.amount, p.is_paid, p.last_payment_response_status),
                             (expected, expected is not None, "paid" if expected else None))

    async def choose(self, value):
        self.cb.data = f"payment_amount_7_{value}"
        await handlers.process_payment_amount_choice(self.cb, self.state)

    async def test_grid_and_retry(self):
        await handlers.process_payment_yes(self.cb, self.state)
        self.assertIsNone(await self.state.get_state())
        rows = self.msg.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([len(row) for row in rows[:4]], [3] * 4)
        self.assertEqual([b.callback_data for row in rows[:4] for b in row],
                         [f"payment_amount_7_{n}" for n in range(5000, 10001, 500)] + ["payment_amount_7_other"])
        await self.choose(8500)
        self.check_payment(8500)
        await self.choose(5000)
        self.cb.data = "payment_no_7"
        await handlers.process_payment_no(self.cb, self.state)
        self.check_payment(8500)
        self.bot.send_message.assert_awaited_once()

    async def test_invalid_foreign_and_blocked(self):
        await self.choose(5100)
        self.check_payment(None)
        self.cb.from_user.id = 43
        await self.choose(5500)
        self.check_payment(None)
        self.cb.from_user.id = 42
        with self.session() as db:
            db.get(User, 42).is_blocked = True
            db.commit()
        await self.choose(5500)
        self.check_payment(None)

    async def test_custom_and_cancel(self):
        await self.choose("other")
        await self.choose("cancel")
        self.assertIsNone(await self.state.get_state())
        self.check_payment(None)
        await self.choose("other")
        for value in ("abc", "200", "6 250,50", "да"):
            self.check_payment(None)
            self.msg.text = value
            await handlers.process_payment_amount(self.msg, self.state)
        self.check_payment(6250.50)
        self.assertIsNone(await self.state.get_state())

    async def test_notification_failure_does_not_undo_payment(self):
        self.bot.send_message.side_effect = TimeoutError()
        await self.choose(10000)
        self.check_payment(10000)
