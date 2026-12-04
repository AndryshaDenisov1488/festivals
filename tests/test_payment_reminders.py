import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("CHANNEL_ID", "-1001")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")


from services.payment_system import (  # noqa: E402
    PAYMENT_REMINDER_ACTION_IGNORED,
    PAYMENT_REMINDER_ACTION_QUESTION,
    PaymentSystem,
)


class PaymentReminderDecisionTest(unittest.TestCase):
    def setUp(self):
        self.payment_system = PaymentSystem(bot=None)
        self.msk_tz = self.payment_system._msk_timezone()
        self.tournament_date = datetime(2026, 5, 6).date()

    def msk(self, year, month, day, hour, minute=0):
        return self.msk_tz.localize(datetime(year, month, day, hour, minute))

    def payment(
        self,
        *,
        reminder_sent=False,
        reminder_date=None,
        is_paid=False,
        last_payment_response_date=None,
        last_ignore_reminder_date=None,
    ):
        return SimpleNamespace(
            tournament=SimpleNamespace(date=self.tournament_date),
            is_paid=is_paid,
            reminder_sent=reminder_sent,
            reminder_date=reminder_date,
            last_payment_response_date=last_payment_response_date,
            last_ignore_reminder_date=last_ignore_reminder_date,
        )

    def test_judge_reminder_waits_until_20_msk_on_tournament_day(self):
        should_send, _, _ = self.payment_system._should_send_judge_payment_reminder(
            self.payment(),
            self.msk(2026, 5, 6, 19, 59),
        )

        self.assertFalse(should_send)

    def test_judge_first_reminder_is_due_from_20_msk(self):
        should_send, _, action = self.payment_system._should_send_judge_payment_reminder(
            self.payment(),
            self.msk(2026, 5, 6, 20),
        )

        self.assertTrue(should_send)
        self.assertEqual(PAYMENT_REMINDER_ACTION_QUESTION, action)

    def test_judge_ignore_followup_is_due_after_eight_hours_without_answer(self):
        first_sent_at_utc = datetime(2026, 5, 7, 5, tzinfo=timezone.utc)

        too_early, _, _ = self.payment_system._should_send_judge_payment_reminder(
            self.payment(reminder_sent=True, reminder_date=first_sent_at_utc),
            self.msk(2026, 5, 7, 15, 59),
        )
        should_send, _, action = self.payment_system._should_send_judge_payment_reminder(
            self.payment(reminder_sent=True, reminder_date=first_sent_at_utc),
            self.msk(2026, 5, 7, 16, 0),
        )

        self.assertFalse(too_early)
        self.assertTrue(should_send)
        self.assertEqual(PAYMENT_REMINDER_ACTION_IGNORED, action)

    def test_judge_eight_hour_check_continues_after_unpaid_answer(self):
        unpaid_answer_at_utc = datetime(2026, 5, 6, 15, 5, tzinfo=timezone.utc)

        should_send, _, action = self.payment_system._should_send_judge_payment_reminder(
            self.payment(
                reminder_sent=True,
                reminder_date=unpaid_answer_at_utc,
                last_payment_response_date=unpaid_answer_at_utc,
            ),
            self.msk(2026, 5, 7, 8, 0),
        )

        self.assertTrue(should_send)
        self.assertEqual(PAYMENT_REMINDER_ACTION_QUESTION, action)

    def test_judge_eight_hour_check_waits_after_unpaid_answer(self):
        unpaid_answer_at_utc = datetime(2026, 5, 6, 15, 5, tzinfo=timezone.utc)

        should_send, _, _ = self.payment_system._should_send_judge_payment_reminder(
            self.payment(
                reminder_sent=True,
                reminder_date=unpaid_answer_at_utc,
                last_payment_response_date=unpaid_answer_at_utc,
            ),
            self.msk(2026, 5, 6, 23),
        )

        self.assertFalse(should_send)

    def test_judge_reminders_stop_after_paid_confirmation(self):
        should_send, _, _ = self.payment_system._should_send_judge_payment_reminder(
            self.payment(is_paid=True),
            self.msk(2026, 5, 8, 8),
        )

        self.assertFalse(should_send)

    def test_overdue_reminder_waits_until_morning_even_days_after_tournament(self):
        payment = self.payment(
            reminder_sent=True,
            reminder_date=datetime(2026, 5, 6, 17, tzinfo=timezone.utc),
        )

        for hour, minute in [(23, 0), (7, 59)]:
            with self.subTest(hour=hour, minute=minute):
                should_send, _, _ = self.payment_system._should_send_judge_payment_reminder(
                    payment, self.msk(2026, 5, 9, hour, minute),
                )
                self.assertFalse(should_send)

        should_send, _, action = self.payment_system._should_send_judge_payment_reminder(
            payment, self.msk(2026, 5, 9, 8),
        )
        self.assertTrue(should_send)
        self.assertEqual(PAYMENT_REMINDER_ACTION_IGNORED, action)


if __name__ == "__main__":
    unittest.main()
