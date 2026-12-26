from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from database import SessionLocal
from models import User, JudgePayment, Tournament
from api.schemas.payments import PaymentAmount
from api.dependencies import get_current_user
from api.utils import format_date, format_datetime, filter_by_search
from services.payment_system import PaymentSystem


router = APIRouter()


@router.get("/earnings/my/payments")
def earnings_payments_list(
    month: Optional[str] = None,
    future_only: bool = False,
    search: Optional[str] = None,
    user: User = Depends(get_current_user),
):
    """Список всех выплат (оплаченных и ожидающих) с payment_id для confirm/correct"""

    db = SessionLocal()
    try:
        q = db.query(JudgePayment, Tournament).join(
            Tournament, JudgePayment.tournament_id == Tournament.tournament_id
        ).filter(JudgePayment.user_id == user.user_id)
        if month:
            q = q.filter(Tournament.month == month)
        if future_only:
            from utils.date_utils import get_today
            q = q.filter(Tournament.date >= get_today())
        payments = q.order_by(Tournament.date.desc()).all()
        if search and search.strip():
            payments = [(p, t) for p, t in payments if filter_by_search([t], search, lambda x: x.name, lambda x: x.month)]
        return [
            {
                "payment_id": p.payment_id,
                "tournament_id": p.tournament_id,
                "tournament_name": t.name,
                "tournament_date": format_date(t.date),
                "tournament_month": t.month,
                "amount": p.amount,
                "is_paid": p.is_paid,
                "payment_date": format_datetime(p.payment_date),
            }
            for p, t in payments
        ]
    finally:
        db.close()


@router.get("/earnings/my/detail")
def earnings_detail(
    user: User = Depends(get_current_user),
):
    ps = PaymentSystem(bot=None)
    try:
        data = ps.get_judge_earnings(user.user_id)
    except Exception as exc:
        raise HTTPException(503, "Не удалось получить сводку заработка.") from exc
    return {
        "total_tournaments": data["total_tournaments"],
        "total_amount": data["total_amount"],
        "tournament_earnings": [
            {
                "name": t[0],
                "date": format_date(t[1]) if t[1] else None,
                "amount": t[2],
                "payment_date": format_datetime(t[3]) if t[3] else None,
            }
            for t in data["tournament_earnings"]
        ],
        "monthly_earnings": [
            {"month": m[0], "total_amount": m[1], "tournaments_count": m[2]}
            for m in data["monthly_earnings"]
        ],
    }


@router.get("/earnings/my/summary")
def earnings_summary(
    user: User = Depends(get_current_user),
):
    ps = PaymentSystem(bot=None)
    try:
        data = ps.get_judge_earnings(user.user_id)
    except Exception as exc:
        raise HTTPException(503, "Не удалось получить сводку заработка.") from exc
    total = data["total_tournaments"]
    amount = data["total_amount"]
    rating = "⭐ Начинающий судья"
    if total >= 50:
        rating = "🥇 Золотой судья"
    elif total >= 25:
        rating = "🥈 Серебряный судья"
    elif total >= 10:
        rating = "🥉 Бронзовый судья"

    progress_to_next = None
    if total < 10:
        progress_to_next = {"current": total, "target": 10, "next_label": "🥉 Бронзовый судья"}
    elif total < 25:
        progress_to_next = {"current": total, "target": 25, "next_label": "🥈 Серебряный судья"}
    elif total < 50:
        progress_to_next = {"current": total, "target": 50, "next_label": "🥇 Золотой судья"}

    return {
        "total_tournaments": total,
        "total_amount": amount,
        "average_amount": amount / total if total else 0,
        "rating": rating,
        "progress_to_next": progress_to_next,
    }


class ConfirmPaymentIn(BaseModel):
    payment_id: int
    amount: PaymentAmount
    confirm_non_standard: bool = False


class CorrectEarningsIn(BaseModel):
    payment_id: int
    amount: PaymentAmount
    confirm_non_standard: bool = False


@router.post("/earnings/my/confirm")
async def confirm_payment(
    payload: ConfirmPaymentIn,
    user: User = Depends(get_current_user),
):
    from services.payment_rules import check_payment_amount, amount_error_detail

    code = check_payment_amount(user.user_id, payload.amount, payload.confirm_non_standard)
    if code != "ok":
        raise HTTPException(status_code=400, detail=amount_error_detail(code))
    ps = PaymentSystem(bot=None)
    ok = await ps.handle_payment_confirmation(
        payload.payment_id, True, payload.amount, expected_user_id=user.user_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Payment not found")
    return {"ok": True}


@router.post("/earnings/my/correct")
async def correct_earnings(
    payload: CorrectEarningsIn,
    user: User = Depends(get_current_user),
):
    from services.payment_rules import check_payment_amount, amount_error_detail

    code = check_payment_amount(user.user_id, payload.amount, payload.confirm_non_standard)
    if code != "ok":
        raise HTTPException(status_code=400, detail=amount_error_detail(code))
    ps = PaymentSystem(bot=None)
    ok = await ps.correct_paid_amount(
        payload.payment_id, payload.amount, expected_user_id=user.user_id
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Payment not found")
    return {"ok": True}
