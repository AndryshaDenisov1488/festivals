import unittest
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from api.routers import admin
from models import Base, JudgePayment, Registration, Tournament, User


class DecisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.session = sessionmaker(bind=engine)
        with self.session() as db:
            db.add_all([
                User(user_id=1, first_name="Test", last_name="Judge", function="Judge", category="1"),
                Tournament(tournament_id=1, name="Test", month="May", date=admin.get_today()),
                Registration(registration_id=1, tournament_id=1, user_id=1, status="rejected"),
            ])
            db.commit()
        self.notify = AsyncMock(return_value=True)
        mocks = patch.multiple(admin, SessionLocal=self.session, _notify_decision=self.notify)
        mocks.start()
        self.addCleanup(mocks.stop)

    async def approve(self):
        return await admin.admin_approve_registration(1, admin.DecisionIn(expected_status="rejected"))

    async def reject(self):
        return await admin.admin_reject_registration(1, admin.DecisionIn(expected_status="approved"))

    async def test_reverse_and_duplicate(self):
        self.assertTrue((await self.approve())["notified"])
        for action in (self.approve, lambda: admin.admin_reject_registration(1)):
            with self.assertRaises(HTTPException):
                await action()
        self.notify.assert_awaited_once()
        with self.session() as db:
            self.assertEqual(db.query(JudgePayment).count(), 1)
        self.notify.return_value = False
        self.assertFalse((await self.reject())["notified"])
        with self.session() as db:
            self.assertEqual(db.get(Registration, 1).status, "rejected")
            self.assertEqual(db.query(JudgePayment).count(), 0)

    async def test_preserve_payroll(self):
        await self.approve()
        with self.session() as db:
            db.query(JudgePayment).one().amount = 500
            db.commit()
        with self.assertRaises(HTTPException):
            await self.reject()
        with self.session() as db:
            self.assertEqual(db.get(Registration, 1).status, "approved")
            self.assertEqual(db.query(JudgePayment).one().amount, 500)
        self.notify.assert_awaited_once()

    async def test_limit_and_past(self):
        with patch.object(admin, "MAX_JUDGES_PER_TOURNAMENT", 0), self.assertRaises(HTTPException):
            await self.approve()
        with self.session() as db:
            db.get(Tournament, 1).date -= timedelta(days=1)
            db.commit()
        with self.assertRaises(HTTPException):
            await self.approve()
        self.notify.assert_not_awaited()
