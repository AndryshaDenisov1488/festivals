from typing import Annotated

from pydantic import BeforeValidator

from services.payment_rules import parse_payment_amount


PaymentAmount = Annotated[float, BeforeValidator(parse_payment_amount)]
