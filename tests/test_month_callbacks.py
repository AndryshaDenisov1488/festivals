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

from handlers import admin_handlers as admin, user_handlers as user
from models import Base, Registration, Tournament, User
from states import EditTournament, PaymentAmount


class MonthCallbacks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        factory = sessionmaker(bind=engine)
        with factory() as db:
            for uid in (1, 2):
                db.add(User(user_id=uid, first_name="Тест", last_name="Судья", function="Судья", category="1"))
            for tid, year, uid in [(1, 2026, 1), (2, 2026, 2), (3, 2025, 1)]:
                db.add(Tournament(tournament_id=tid, date=date(year, 12, 1), month="Декабрь", name=f"Лёд & {tid}"))
                db.add(Registration(tournament_id=tid, user_id=uid))
            db.commit()
        for module in (admin, user):
            patches = patch.multiple(
                module, SessionLocal=factory,
                get_active_tournament_date_range=lambda: (date(2026, 8, 1), date(2027, 6, 30)),
            )
            patches.start()
            self.addCleanup(patches.stop)
        admins = patch.object(admin, "ADMIN_IDS", [1])
        admins.start()
        self.addCleanup(admins.stop)
        self.state = FSMContext(MemoryStorage(), chat=1, user=1)
        self.cb = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock(),
                                  message=SimpleNamespace(answer=AsyncMock()))

    async def test_repeat_without_state_shows_only_own_active_season(self):
        self.cb.data = "my_registrations_month_Декабрь"
        for _ in range(2):
            await user.process_my_registrations_month(self.cb, self.state)
            self.assertIsNone(await self.state.get_state())
        self.assertEqual(self.cb.message.answer.await_count, 2)
        text = self.cb.message.answer.await_args.args[0]
        self.assertIn("Лёд &amp; 1", text)
        self.assertEqual(text.count("🏆"), 1)

    async def test_admin_can_reopen_selector_without_state(self):
        self.cb.data = "edit_tournament_month_Декабрь"
        await admin.process_edit_tournament_month(self.cb, self.state)
        self.assertEqual(await self.state.get_state(), EditTournament.waiting_for_tournament_selection.state)
        rows = self.cb.message.answer.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual({row[0].callback_data for row in rows},
                         {"edit_tournament_1", "edit_tournament_2", "admin_edit_tournament"})

    async def test_stale_admin_button_checks_rights(self):
        self.cb.from_user.id = 2
        self.cb.data = "edit_tournament_month_Декабрь"
        await admin.process_edit_tournament_month(self.cb, self.state)
        self.cb.message.answer.assert_not_awaited()
        self.assertTrue(self.cb.answer.await_args.kwargs["show_alert"])
        self.assertIsNone(await self.state.get_state())

    async def test_old_buttons_do_not_interrupt_payment(self):
        await self.state.set_state(PaymentAmount.waiting_for_amount.state)
        await self.state.set_data({"payment_id": 7})
        self.cb.data = "my_registrations_month_Декабрь"
        await user.process_my_registrations_month(self.cb, self.state)
        self.cb.data = "edit_tournament_month_Декабрь"
        await admin.process_edit_tournament_month(self.cb, self.state)
        self.assertEqual(await self.state.get_state(), PaymentAmount.waiting_for_amount.state)
        self.assertEqual(await self.state.get_data(), {"payment_id": 7})
        self.cb.message.answer.assert_not_awaited()
