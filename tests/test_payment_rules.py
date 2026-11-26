import os
os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_IDS", "1")
os.environ.setdefault("CHANNEL_ID", "-1001")
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("JWT_SECRET", "isolated-test-signing-secret-at-least-32-bytes")
os.environ["SPECIAL_JUDGE_IDS"] = "946719504"

import importlib
import config
importlib.reload(config)
import services.payment_rules as rules
importlib.reload(rules)

from services.payment_rules import check_payment_amount, parse_amount_message


def test_standard_amount_ok():
    assert check_payment_amount(1, 5000) == "ok"


def test_below_minimum():
    assert check_payment_amount(1, 3499) == "min"


def test_non_standard_needs_confirm():
    assert check_payment_amount(1, 4000) == "non_standard"
    assert check_payment_amount(1, 4000, confirm_non_standard=True) == "ok"


def test_special_judge_any_positive():
    assert check_payment_amount(946719504, 100) == "ok"
    assert check_payment_amount(946719504, 0) == "positive"


def test_parse_yes_confirms_pending():
    amount, confirmed, err = parse_amount_message("да", 4000)
    assert err is None
    assert confirmed is True
    assert amount == 4000

def test_invalid_amounts_never_reach_confirmation():
    for value in ("NaN", "Infinity", "-Infinity", "3500.001", "1e999", "9999999999999999.99"):
        assert parse_amount_message(value, None)[2]
        assert parse_amount_message("да", value)[2]
        for user in (1, 946719504):
            assert check_payment_amount(user, value, confirm_non_standard=True) == "invalid"


def test_web_amount_type_and_bot_preserve_kopecks():
    from pydantic import TypeAdapter, ValidationError
    from api.schemas.payments import PaymentAmount
    import pytest

    adapter = TypeAdapter(PaymentAmount)
    assert adapter.validate_python("5000.2500") == 5000.25
    assert parse_amount_message("5 000,25", None) == (5000.25, False, None)
    for value in (float("nan"), float("inf"), "3500.001", True):
        with pytest.raises(ValidationError):
            adapter.validate_python(value)
