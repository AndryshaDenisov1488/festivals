import asyncio
import logging
from contextlib import AsyncExitStack
from datetime import date, timedelta
from typing import Literal, Optional

from services import delivery
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, and_
from services.registrations import Conflict, decide, remove_tournament, serialize_writes
from database import SessionLocal, year_month
from models import User, Tournament, Registration, RegistrationStatus, JudgePayment, RegistrationCancellation
from config import ADMIN_IDS, MAX_JUDGES_PER_TOURNAMENT, BOT_TOKEN
from services.telegram_bot import telegram_bot
from api.schemas.payments import PaymentAmount
from api.dependencies import get_current_admin
from api.utils import format_date, filter_by_search
from utils.date_utils import get_today
from utils.season import (
    get_current_season_key,
    get_season_date_range,
    list_seasons,
    normalize_season_param,
    season_label,
)
from utils.registration_cancellation import (
    season_cancellation_filter,
    approved_cancellation_filter,
    aggregate_approved_refusals_by_user,
    count_season_approved_assignments,
    count_users_season_approved_assignments,
    enrich_judge_refusal_stats,
    get_responsibility_label,
)


router = APIRouter()
logger = logging.getLogger(__name__)


def _resolve_season_bounds(season: Optional[str]) -> tuple[Optional[date], Optional[date], Optional[str]]:
    season_key = normalize_season_param(season) if season else get_current_season_key()
    if season == "all":
        season_key = None
    start, end = get_season_date_range(season_key)
    return start, end, season_key


def _get_responsibility_label(refusal_pct: float) -> str:
    return get_responsibility_label(refusal_pct)


class BroadcastIn(BaseModel):
    message: str
    command_id: str | None = None


class AdminUserUpdateIn(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    function: Optional[str] = None
    category: Optional[str] = None
    is_blocked: Optional[bool] = None


class TournamentCreateIn(BaseModel):
    command_id: str | None = None
    name: str
    date: str
    month: str


class TournamentUpdateIn(BaseModel):
    name: Optional[str] = None
    date: Optional[str] = None
    month: Optional[str] = None


@router.post("/broadcast")
async def broadcast(
    payload: BroadcastIn,
    admin: User = Depends(get_current_admin),
):
    if not BOT_TOKEN or not payload.message.strip():
        raise HTTPException(status_code=400, detail="Пустое сообщение или недоступен бот")
    with SessionLocal() as db:
        try:
            event_id = delivery.command_key("web-broadcast", admin.user_id, payload.command_id)
            serialize_writes(db)
            delivery.enqueue(db, event_id, {"text": payload.message})
            db.commit()
            return _broadcast_status(db, event_id)
        except Conflict as exc:
            raise HTTPException(exc.status, str(exc)) from exc


def _broadcast_status(db, event_id):
    counts = delivery.counts(db, event_id)
    return {
        "event_id": event_id, "total": sum(counts.values()), "ok": counts.get("sent", 0),
        "queued": counts.get("queued", 0) + counts.get("sending", 0),
        "fail": counts.get("failed", 0) + counts.get("skipped", 0), "unknown": counts.get("unknown", 0),
        "reviewed": counts.get("reviewed", 0),
    }


@router.get("/deliveries/unknown")
def unknown_deliveries(offset: int = Query(0, ge=0), admin: User = Depends(get_current_admin)):
    """Квитанции для сверки по каналам. Текст сообщения не выдаётся."""
    row = delivery.Delivery
    with SessionLocal() as db:
        query = db.query(row).filter(row.status == "unknown")
        items = query.order_by(row.updated_at, row.event_id, row.recipient_id, row.channel).offset(offset).limit(25)
        return {"total": query.count(), "items": [
            {"event_id": item.event_id, "recipient_id": item.recipient_id, "channel": item.channel,
             "updated_at": item.updated_at.isoformat() + "Z", "attempts": item.attempts}
            for item in items
        ]}


class DeliveryReceipt(BaseModel):
    event_id: str
    recipient_id: int
    channel: Literal["telegram", "mail"]


@router.post("/deliveries/review", status_code=204)
def review_delivery(receipt: DeliveryReceipt, admin: User = Depends(get_current_admin)):
    """Ручная сверка не подтверждает доставку и не повторяет отправку."""
    with SessionLocal() as db:
        changed = db.query(delivery.Delivery).filter_by(
            event_id=receipt.event_id, recipient_id=receipt.recipient_id,
            channel=receipt.channel, status="unknown",
        ).update({"status": "reviewed"}, synchronize_session=False)
        if not changed:
            raise HTTPException(409, "Состояние уже изменилось. Обновите список.")
        db.commit()
        logger.info("Delivery reviewed operator=%s event=%s recipient=%s channel=%s",
                    admin.user_id, receipt.event_id, receipt.recipient_id, receipt.channel)


@router.get("/broadcast/{event_id}")
def broadcast_status(event_id: str, admin: User = Depends(get_current_admin)):
    with SessionLocal() as db:
        if not event_id.startswith(f"web-broadcast:{admin.user_id}:") or not db.get(delivery.Batch, event_id):
            raise HTTPException(404, "Рассылка не найдена")
        return _broadcast_status(db, event_id)


@router.get("/registrations")
def admin_list_registrations(
    month: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    season: Optional[str] = Query(None, description="Ключ сезона вида 2026-2027 или all"),
    future_only: bool = Query(True, description="Только будущие турниры"),
    search: Optional[str] = Query(None, description="Поиск по имени судьи или турниру"),
    admin: User = Depends(get_current_admin),
):

    db = SessionLocal()
    try:
        q = db.query(Registration).join(Tournament).join(User, Registration.user_id == User.user_id)
        season_start, season_end, _ = _resolve_season_bounds(season)
        if season_start is not None and season_end is not None:
            q = q.filter(Tournament.date.between(season_start, season_end))
        if month:
            q = q.filter(Tournament.month == month)
        if future_only:
            from utils.date_utils import get_today
            q = q.filter(Tournament.date >= get_today())
        if status:
            q = q.filter(Registration.status == status)
        q = q.order_by(Tournament.date.asc(), Registration.registration_id)
        regs = q.all()
        if search and search.strip():
            regs = [
                r for r in regs
                if filter_by_search(
                    [r],
                    search,
                    lambda x: x.user.first_name,
                    lambda x: x.user.last_name,
                    lambda x: x.user.function,
                    lambda x: x.user.category,
                    lambda x: x.tournament.name,
                    lambda x: x.tournament.month,
                )
            ]
        return [
            {
                "registration_id": r.registration_id,
                "tournament_id": r.tournament_id,
                "tournament_name": r.tournament.name,
                "tournament_date": format_date(r.tournament.date),
                "tournament_month": r.tournament.month,
                "user_id": r.user_id,
                "user_name": f"{r.user.first_name} {r.user.last_name}",
                "status": r.status,
            }
            for r in regs
        ]
    finally:
        db.close()


@router.get("/seasons")
def admin_list_seasons(admin: User = Depends(get_current_admin)):
    return list_seasons()


@router.get("/registrations/refusals-stats")
def admin_registration_refusals_stats(
    season: Optional[str] = Query(None, description="Ключ сезона вида 2026-2027 или all"),
    admin: User = Depends(get_current_admin),
):
    db = SessionLocal()
    try:
        season_start, season_end, season_key = _resolve_season_bounds(season)
        if season_start is None or season_end is None:
            season_start = date.min
            season_end = date.max
        season_end_exclusive = season_end + timedelta(days=1) if season_key else None

        season_filter = season_cancellation_filter(season_start, season_end_exclusive)
        approved_filter = and_(season_filter, approved_cancellation_filter())

        season_refusals = (
            db.query(func.count(RegistrationCancellation.cancellation_id))
            .filter(approved_filter)
            .scalar()
            or 0
        )
        season_approved_assignments = count_season_approved_assignments(
            db, season_start, season_end, season_filter
        )
        season_refusal_pct = (
            round((season_refusals / season_approved_assignments) * 100, 1)
            if season_approved_assignments > 0
            else 0.0
        )
        responsibility_score = max(0, round(100 - season_refusal_pct, 1))

        month_rows = (
            db.query(
                year_month(RegistrationCancellation.cancelled_at).label('month_key'),
                func.count(RegistrationCancellation.cancellation_id).label('cnt'),
            )
            .filter(approved_filter)
            .group_by('month_key')
            .all()
        )

        judge_rows = (
            db.query(
                RegistrationCancellation.user_id,
                User.first_name,
                User.last_name,
                func.count(RegistrationCancellation.cancellation_id).label('cnt'),
            )
            .join(User, User.user_id == RegistrationCancellation.user_id)
            .filter(approved_filter)
            .group_by(
                RegistrationCancellation.user_id,
                User.first_name,
                User.last_name,
            )
            .all()
        )
        refusals_by_judge = aggregate_approved_refusals_by_user(judge_rows, with_names=True)
        judge_user_ids = list(refusals_by_judge.keys())
        judge_approved_assignments = count_users_season_approved_assignments(
            db, judge_user_ids, season_start, season_end, season_filter
        )
        by_judge = enrich_judge_refusal_stats(refusals_by_judge, judge_approved_assignments)

        monthly = []
        for month_key, cnt in sorted(month_rows, key=lambda row: row[0]):
            if cnt <= 0:
                continue
            year, month = month_key.split('-')
            month_name = MONTH_NAMES_RU[int(month) - 1]
            monthly.append({
                "month_key": month_key,
                "month": f"{month_name} {year}",
                "refusals": cnt,
            })

        return {
            "season": {
                "key": season_key or "all",
                "label": season_label(season_key),
                "start": season_start.strftime('%d.%m.%Y') if season_key else "—",
                "end": season_end.strftime('%d.%m.%Y') if season_key else "—",
                "refusals": season_refusals,
                "approved_assignments": season_approved_assignments,
                "refusal_pct": season_refusal_pct,
                "responsibility_score": responsibility_score,
                "responsibility_label": _get_responsibility_label(season_refusal_pct),
            },
            "monthly": monthly,
            "by_judge": by_judge,
        }
    finally:
        db.close()


class DecisionIn(BaseModel):
    expected_status: Literal["pending", "approved", "rejected"]


async def _notify_decision(uid: int, event: str, approved: bool, changed: bool) -> bool:
    if not BOT_TOKEN:
        return False
    prefix = "Решение по вашей заявке изменено. " if changed else ""
    message = (f"✅ Вы утверждены для судейства турнира {event}!" if approved
               else f"❌ Ваша заявка на судейство турнира {event} отклонена.")
    try:
        async with telegram_bot(BOT_TOKEN) as bot:
            await bot.send_message(uid, prefix + message)
        return True
    except Exception:
        logger.warning("Не подтверждена отправка решения в Telegram user_id=%s", uid)
        return False


async def _decide(registration_id: int, payload: Optional[DecisionIn], target: str):
    expected = payload.expected_status if payload else RegistrationStatus.PENDING
    approved = target == RegistrationStatus.APPROVED
    with SessionLocal() as db:
        try:
            result = decide(db, registration_id, expected, target, MAX_JUDGES_PER_TOURNAMENT)
        except Conflict as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        uid, blocked, email = result.uid, result.blocked, result.email
        db.commit()

    changed = expected != RegistrationStatus.PENDING
    notified = False
    if not blocked:
        notified = await _notify_decision(uid, result.tournament, approved, changed)
        if email:
            try:
                from api.email_service import send_registration_approved_email, send_registration_rejected_email
                send = send_registration_approved_email if approved else send_registration_rejected_email
                await asyncio.to_thread(send, email, result.name, result.day)
            except Exception:
                logger.warning("Ошибка отправки решения по почте user_id=%s", uid)
    return {"ok": True, "status": target, "notified": notified}


@router.post("/registrations/{registration_id}/approve")
async def admin_approve_registration(
    registration_id: int,
    payload: Optional[DecisionIn] = None,
    admin: User = Depends(get_current_admin),
):
    return await _decide(registration_id, payload, RegistrationStatus.APPROVED)


@router.post("/registrations/{registration_id}/reject")
async def admin_reject_registration(
    registration_id: int,
    payload: Optional[DecisionIn] = None,
    admin: User = Depends(get_current_admin),
):
    return await _decide(registration_id, payload, RegistrationStatus.REJECTED)


# ========== Пользователи ==========
@router.get("/users")
def admin_list_users(
    search: Optional[str] = Query(None),
    season: Optional[str] = Query(None, description="Ключ сезона вида 2026-2027 или all"),
    admin: User = Depends(get_current_admin),
):
    db = SessionLocal()
    try:
        season_start, season_end, season_key = _resolve_season_bounds(season)
        users = db.query(User).order_by(User.last_name, User.first_name).all()
        if search and search.strip():
            users = filter_by_search(
                users,
                search,
                lambda u: u.first_name,
                lambda u: u.last_name,
                lambda u: u.function,
                lambda u: u.category,
                lambda u: getattr(u, "email", None) or "",
            )
        user_ids = [u.user_id for u in users]
        stats_query = (
            db.query(Registration.user_id, Registration.status, func.count(Registration.registration_id).label("cnt"))
            .join(Tournament, Tournament.tournament_id == Registration.tournament_id)
            .filter(Registration.user_id.in_(user_ids))
        )
        if season_start is not None and season_end is not None:
            stats_query = stats_query.filter(
                Tournament.date >= season_start,
                Tournament.date <= season_end,
            )
        stats_rows = stats_query.group_by(Registration.user_id, Registration.status).all()
        by_user: dict[int, dict[str, int]] = {}
        for uid in user_ids:
            by_user[uid] = {"approved": 0, "pending": 0, "rejected": 0}
        for user_id, status, cnt in stats_rows:
            if status in by_user.get(user_id, {}):
                by_user[user_id][status] = cnt

        refusal_start = season_start or date.min
        refusal_end = season_end or date.max
        season_end_exclusive = refusal_end + timedelta(days=1) if season_key else None
        season_filter = season_cancellation_filter(refusal_start, season_end_exclusive)
        cancellation_rows = []
        if user_ids:
            cancellation_rows = (
                db.query(
                    RegistrationCancellation.user_id,
                    func.count(RegistrationCancellation.cancellation_id).label("cnt"),
                )
                .filter(
                    RegistrationCancellation.user_id.in_(user_ids),
                    season_filter,
                    approved_cancellation_filter(),
                )
                .group_by(RegistrationCancellation.user_id)
                .all()
            )
        refusals_by_user = aggregate_approved_refusals_by_user(cancellation_rows)
        season_approved_by_user = (
            count_users_season_approved_assignments(
                db, user_ids, refusal_start, refusal_end, season_filter
            )
        )

        result = []
        for u in users:
            s = by_user.get(u.user_id, {"approved": 0, "pending": 0, "rejected": 0})
            total = s["approved"] + s["pending"] + s["rejected"]
            approved_pct = round((s["approved"] / total * 100), 1) if total > 0 else 0
            rejected_pct = round((s["rejected"] / total * 100), 1) if total > 0 else 0
            ref = refusals_by_user.get(u.user_id, {"refusals": 0})
            season_refusals = ref["refusals"]
            season_approved_assignments = season_approved_by_user.get(u.user_id, 0)
            season_refusal_pct = (
                round((season_refusals / season_approved_assignments) * 100, 1)
                if season_approved_assignments > 0
                else 0.0
            )
            result.append({
                "user_id": u.user_id,
                "first_name": u.first_name,
                "last_name": u.last_name,
                "function": u.function,
                "category": u.category,
                "email": getattr(u, "email", None),
                "is_blocked": getattr(u, "is_blocked", False),
                "regs_approved": s["approved"],
                "regs_pending": s["pending"],
                "regs_rejected": s["rejected"],
                "regs_total": total,
                "approved_pct": approved_pct,
                "rejected_pct": rejected_pct,
                "season_refusals": season_refusals,
                "season_approved_assignments": season_approved_assignments,
                "season_refusal_pct": season_refusal_pct,
                "season_key": season_key or "all",
                "season_label": season_label(season_key),
            })
        return result
    finally:
        db.close()


@router.patch("/users/{user_id}", status_code=204)
def admin_update_user(
    user_id: int,
    payload: AdminUserUpdateIn,
    admin: User = Depends(get_current_admin),
):
    if user_id in ADMIN_IDS:
        raise HTTPException(status_code=400, detail="Нельзя редактировать админа")
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.user_id == user_id).first()
        if not u:
            raise HTTPException(status_code=404, detail="User not found")
        if payload.first_name is not None:
            u.first_name = payload.first_name.strip()
        if payload.last_name is not None:
            u.last_name = payload.last_name.strip()
        if payload.function is not None:
            u.function = payload.function.strip()
        if payload.category is not None:
            u.category = payload.category.strip()
        if payload.is_blocked is not None:
            u.is_blocked = payload.is_blocked
        db.commit()
        return
    finally:
        db.close()


# ========== Турниры ==========
@router.get("/tournaments")
def admin_list_tournaments(
    month: Optional[str] = Query(None),
    season: Optional[str] = Query(None, description="Ключ сезона вида 2026-2027 или all"),
    future_only: bool = Query(False),
    search: Optional[str] = Query(None),
    admin: User = Depends(get_current_admin),
):
    db = SessionLocal()
    try:
        q = db.query(Tournament)
        season_start, season_end, _ = _resolve_season_bounds(season)
        if season_start is not None and season_end is not None:
            q = q.filter(Tournament.date.between(season_start, season_end))
        if month:
            q = q.filter(Tournament.month == month)
        if future_only:
            q = q.filter(Tournament.date >= get_today())
        q = q.order_by(Tournament.date)
        tours = q.all()
        if search and search.strip():
            tours = filter_by_search(tours, search, lambda t: t.name, lambda t: t.month)
        return [
            {
                "tournament_id": t.tournament_id,
                "name": t.name,
                "date": format_date(t.date),
                "month": t.month,
            }
            for t in tours
        ]
    finally:
        db.close()


MONTH_NAMES_RU = [
    "Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
    "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"
]


def _month_from_date(d: date) -> str:
    """Месяц из даты (1–12 -> русское название)."""
    return MONTH_NAMES_RU[d.month - 1]


@router.post("/tournaments", status_code=201)
async def admin_create_tournament(
    payload: TournamentCreateIn,
    admin: User = Depends(get_current_admin),
):
    from datetime import datetime
    try:
        d = datetime.strptime(payload.date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Неверный формат даты (YYYY-MM-DD)")
    with SessionLocal() as db:
        try:
            event_id = delivery.command_key("web-new", admin.user_id, payload.command_id)
            tid = delivery.create_event(db, payload.name, d, event_id)
            db.commit()
        except Conflict as exc:
            raise HTTPException(exc.status, str(exc)) from exc
    return {"tournament_id": tid, "name": payload.name.strip(), "date": format_date(d),
            "month": _month_from_date(d)}


@router.patch("/tournaments/{tournament_id}", status_code=204)
async def admin_update_tournament(
    tournament_id: int,
    payload: TournamentUpdateIn,
    admin: User = Depends(get_current_admin),
):
    db = SessionLocal()
    try:
        serialize_writes(db)
        t = db.query(Tournament).filter(Tournament.tournament_id == tournament_id).first()
        if not t:
            raise HTTPException(status_code=404, detail="Tournament not found")
        old_name, old_date, old_month = t.name, t.date, t.month
        if payload.name is not None:
            try:
                t.name = delivery.tournament_name(payload.name)
            except Conflict as exc:
                raise HTTPException(exc.status, str(exc)) from exc
        if payload.date is not None:
            from datetime import datetime
            try:
                t.date = datetime.strptime(payload.date, "%Y-%m-%d").date()
                t.month = _month_from_date(t.date)
            except ValueError:
                raise HTTPException(status_code=400, detail="Неверный формат даты (YYYY-MM-DD)")
        elif payload.month is not None:
            t.month = _month_from_date(t.date)
        delivery.queue_changes(db, delivery.command_key("web-change", admin.user_id, None),
                               t, (old_name, old_date, old_month))
        db.commit()
        return
    finally:
        db.close()


@router.get("/earnings")
def admin_earnings_list(
    future_only: bool = Query(False, description="Только будущие турниры"),
    search: Optional[str] = Query(None),
    admin: User = Depends(get_current_admin),
):
    """Список судей с заработком: турниры, указано/не указано, сумма."""
    db = SessionLocal()
    try:
        q = (
            db.query(User, JudgePayment, Tournament)
            .join(JudgePayment, JudgePayment.user_id == User.user_id)
            .join(Tournament, JudgePayment.tournament_id == Tournament.tournament_id)
            .join(
                Registration,
                and_(
                    Registration.user_id == JudgePayment.user_id,
                    Registration.tournament_id == JudgePayment.tournament_id,
                    Registration.status == RegistrationStatus.APPROVED,
                ),
            )
        )
        if future_only:
            q = q.filter(Tournament.date >= get_today())
        rows = q.order_by(User.last_name, Tournament.date.desc()).all()
        if search and search.strip():
            term = search.strip().lower()
            rows = [
                r for r in rows
                if term in (r[0].first_name or "").lower()
                or term in (r[0].last_name or "").lower()
                or term in (r[2].name or "").lower()
            ]
        by_user: dict[int, dict] = {}
        for user, payment, tournament in rows:
            if user.user_id not in by_user:
                by_user[user.user_id] = {
                    "user_id": user.user_id,
                    "user_name": f"{user.first_name} {user.last_name}",
                    "email": user.email or "",
                    "function": user.function or "",
                    "category": user.category or "",
                    "total_tournaments": 0,
                    "with_amount": 0,
                    "without_amount": 0,
                    "total_amount": 0.0,
                    "confirmed_amount": 0.0,
                    "tournaments": [],
                    "without_amount_list": [],
                }
            d = by_user[user.user_id]
            d["total_tournaments"] += 1
            t_info = {
                "payment_id": payment.payment_id,
                "tournament_name": tournament.name,
                "tournament_date": format_date(tournament.date),
                "tournament_month": tournament.month,
                "amount": payment.amount,
                "is_paid": payment.is_paid,
            }
            d["tournaments"].append(t_info)
            if payment.amount is not None:
                d["with_amount"] += 1
                d["total_amount"] += payment.amount
                if payment.is_paid:
                    d["confirmed_amount"] += payment.amount
            else:
                d["without_amount"] += 1
                d["without_amount_list"].append({
                    "payment_id": payment.payment_id,
                    "tournament_name": tournament.name,
                    "tournament_date": format_date(tournament.date),
                })
        result = list(by_user.values())

        def parse_date_for_sort(s: Optional[str]) -> tuple[int, int, int]:
            if not s:
                return (0, 0, 0)
            parts = s.split(".")
            if len(parts) != 3:
                return (0, 0, 0)
            try:
                return (int(parts[2]), int(parts[1]), int(parts[0]))
            except (ValueError, IndexError):
                return (0, 0, 0)

        for r in result:
            r["tournaments"].sort(key=lambda x: parse_date_for_sort(x.get("tournament_date")))

        return sorted(result, key=lambda x: (-x["total_amount"], x["user_name"]))
    finally:
        db.close()


class EarningsRequestIn(BaseModel):
    payment_ids: list[int]


class AdminPaymentAmountIn(BaseModel):
    amount: PaymentAmount


@router.patch("/earnings/payment/{payment_id}")
async def admin_set_payment_amount(
    payment_id: int,
    payload: AdminPaymentAmountIn,
    admin: User = Depends(get_current_admin),
):
    """Админ вводит заработок судьи за турнир."""
    if payload.amount < 0:
        raise HTTPException(status_code=400, detail="Сумма не может быть отрицательной")
    db = SessionLocal()
    try:
        payment = (
            db.query(JudgePayment)
            .filter(JudgePayment.payment_id == payment_id)
            .first()
        )
        if not payment:
            raise HTTPException(status_code=404, detail="Payment not found")
        reg = db.query(Registration).filter(
            Registration.user_id == payment.user_id,
            Registration.tournament_id == payment.tournament_id,
            Registration.status == RegistrationStatus.APPROVED,
        ).first()
        if not reg:
            raise HTTPException(status_code=400, detail="Регистрация не утверждена или отменена")
        payment.amount = payload.amount
        db.commit()
        return {"ok": True, "amount": payment.amount}
    finally:
        db.close()


@router.post("/earnings/request")
async def admin_earnings_request(
    payload: EarningsRequestIn,
    admin: User = Depends(get_current_admin),
):
    """Отправить судье запрос указать заработок (бот + email)."""
    if not payload.payment_ids:
        raise HTTPException(status_code=400, detail="payment_ids required")
    async with AsyncExitStack() as stack:
        db = stack.enter_context(SessionLocal())
        payments = (
            db.query(JudgePayment, Tournament, User)
            .join(Tournament, JudgePayment.tournament_id == Tournament.tournament_id)
            .join(User, JudgePayment.user_id == User.user_id)
            .filter(JudgePayment.payment_id.in_(payload.payment_ids), User.is_blocked.is_(False))
            .all()
        )
        if not payments:
            raise HTTPException(status_code=404, detail="Payments not found")
        by_user: dict[int, list] = {}
        for p, t, u in payments:
            if p.amount is not None:
                continue
            if u.user_id not in by_user:
                by_user[u.user_id] = []
            by_user[u.user_id].append((u, t))
        if not by_user:
            return {"sent": 0, "message": "Все суммы уже указаны"}
        bot = await stack.enter_async_context(telegram_bot(BOT_TOKEN)) if BOT_TOKEN else None
        sent = delivered = failed = 0
        for user_id, items in by_user.items():
            before = sent
            user = items[0][0]
            tournaments = [(t.name, format_date(t.date)) for _, t in items]
            if len(tournaments) == 1:
                msg = (
                    f"💰 <b>Укажите заработок</b>\n\n"
                    f"Пожалуйста, укажите ваш заработок за турнир <b>{tournaments[0][0]}</b> ({tournaments[0][1]}).\n\n"
                    "Сделайте это в боте или на веб-портале."
                )
            else:
                lines = "\n".join(f"• {n} ({d})" for n, d in tournaments)
                msg = (
                    f"💰 <b>Укажите заработок</b>\n\n"
                    f"Пожалуйста, укажите ваш заработок за турниры:\n\n{lines}\n\n"
                    "Сделайте это в боте или на веб-портале."
                )
            if bot:
                try:
                    await bot.send_message(user.user_id, msg, parse_mode="HTML")
                    sent += 1
                    await asyncio.sleep(0.05)
                except Exception as e:
                    failed += 1
                    logger.exception("Earnings request to %s: %s", user.user_id, e)
            if user.email:
                try:
                    from api.email_service import send_earnings_request_email
                    if await asyncio.to_thread(send_earnings_request_email, user.email,
                                               f"{user.first_name} {user.last_name}", tournaments):
                        sent += 1
                    else:
                        failed += 1
                except Exception as e:
                    failed += 1
                    logger.exception("Earnings request email to %s: %s", user.email, e)
            delivered += int(sent > before)
        return {"sent": sent, "recipients": len(by_user), "delivered": delivered, "failed": failed}


@router.delete("/tournaments/{tournament_id}", status_code=204)
async def admin_delete_tournament(
    tournament_id: int,
    admin: User = Depends(get_current_admin),
):
    db = SessionLocal()
    try:
        serialize_writes(db)
        t = db.query(Tournament).filter(Tournament.tournament_id == tournament_id).first()
        if not t:
            raise HTTPException(status_code=404, detail="Tournament not found")
        title = f"{format_date(t.date)} {t.name}"
        month = t.month
        try:
            remove_tournament(db, t)
        except Conflict as exc:
            raise HTTPException(exc.status, str(exc)) from exc
        delivery.queue_deletion(db, tournament_id, title, month)
        db.commit()
        return
    finally:
        db.close()
