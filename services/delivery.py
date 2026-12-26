"""Устойчивые задания бота. Не повторяем доставку с неизвестным результатом."""
import asyncio
import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta
from html import escape
from uuid import uuid4

from aiogram.utils.exceptions import RetryAfter
from sqlalchemy import func

from database import SessionLocal
from models import NotificationBatch as Batch, NotificationDelivery as Delivery, User
from services.registrations import Conflict, next_id, serialize_writes
from models import RegistrationCancellation, Tournament, Registration, RegistrationStatus, JudgePayment
from utils.date_utils import RUSSIAN_MONTHS

logger = logging.getLogger(__name__)


def command_key(kind, user_id, key):
    key = key or uuid4().hex  # Для клиентов предыдущей версии без идентификатора.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", key):
        raise Conflict("Неверный идентификатор команды.", 400)
    return f"{kind}:{user_id}:{key}"


def enqueue(db, event_id, payload, recipients=None):
    """Вызывать после serialize_writes, в одной транзакции с командой."""
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    fingerprint = hashlib.sha256(data.encode()).hexdigest()
    existing = db.get(Batch, event_id)
    if existing:
        if existing.fingerprint != fingerprint:
            raise Conflict("Эта команда уже выполнена с другими параметрами.")
        return existing, False
    batch = Batch(event_id=event_id, fingerprint=fingerprint, payload=data)
    db.add(batch)
    db.flush()
    if recipients is None:
        recipients = db.query(User.user_id, User.email).filter(User.is_blocked.is_(False)).all()
    for uid, email in recipients:
        db.add(Delivery(event_id=event_id, recipient_id=uid, channel="telegram"))
        if payload.get("mail") and email:
            db.add(Delivery(event_id=event_id, recipient_id=uid, channel="mail"))
    return batch, True


def added_payload(name, day, month, *, email=True):
    return {
        "text": f"🆕 Добавлен турнир <b>{day} {escape(name)}</b> в <b>{month}</b>.",
        "mail": ["added", name, day, month] if email else None,
    }


def changed_payload(name, day, changes, *, email=True):
    return {
        "text": f"🔄 <b>Турнир изменён</b>\n🏆 {day} {escape(name)}\n" +
                "\n".join(f"• {escape(change)}" for change in changes),
        "mail": ["changed", name, day, changes] if email else None,
    }


def deleted_payload(title, month):
    return {
        "text": f"❗ Турнир «{escape(title)}» ({escape(month)}) удалён администратором. Турнир отменён.",
        "mail": ["deleted", title, month],
    }


def counts(db, event_id):
    return dict(db.query(Delivery.status, func.count()).filter_by(event_id=event_id)
                .group_by(Delivery.status).all())


def _claim(key):
    with SessionLocal() as db:
        now = datetime.utcnow()
        acquired = db.query(Delivery).filter_by(
            event_id=key[0], recipient_id=key[1], channel=key[2], status="queued"
        ).filter(Delivery.updated_at <= now).update({
            Delivery.status: "sending", Delivery.updated_at: now,
            Delivery.attempts: Delivery.attempts + 1,
        }, synchronize_session=False)
        if not acquired:
            return None
        entry = db.get(Delivery, key)
        user = db.get(User, key[1])
        if not user or user.is_blocked or (key[2] == "mail" and not user.email):
            entry.status = "skipped"
            db.commit()
            return None
        payload = json.loads(db.get(Batch, key[0]).payload)
        if "payment_id" in payload:
            from services.payment_system import (PAYMENT_QUIET_END_HOUR, PAYMENT_QUIET_START_HOUR,
                                                 PaymentSystem)
            payment = db.query(JudgePayment).join(Registration, (
                (JudgePayment.user_id == Registration.user_id)
                & (JudgePayment.tournament_id == Registration.tournament_id)
            )).filter(
                JudgePayment.payment_id == payload["payment_id"],
                JudgePayment.user_id == user.user_id, JudgePayment.is_paid.is_(False),
                Registration.status == RegistrationStatus.APPROVED,
            ).first()
            if not payment:
                entry.status = "skipped"
                db.commit()
                return None
            if key[2] == "telegram":
                system = PaymentSystem(None)
                now_local = datetime.now(system._msk_timezone())
                due, _, _ = system._should_send_judge_payment_reminder(payment, now_local)
                if not due:
                    # Ночная пауза не должна приводить к потере отложенного вопроса.
                    quiet = now_local.hour < PAYMENT_QUIET_END_HOUR or now_local.hour >= PAYMENT_QUIET_START_HOUR
                    entry.status = "queued" if quiet else "skipped"
                    entry.updated_at = now + timedelta(minutes=5)
                    db.commit()
                    return None
        if "assignment" in payload:
            from utils.date_utils import get_today
            tid, day = payload["assignment"]
            valid = db.query(Registration).join(Tournament).filter(
                Registration.tournament_id == tid, Tournament.date == date.fromisoformat(day),
                Registration.user_id == user.user_id, Registration.status == RegistrationStatus.APPROVED,
            ).first()
            if not valid or get_today() + timedelta(days=1) != date.fromisoformat(day):
                entry.status = "skipped"
                db.commit()
                return None
        result = payload, user.email, entry.attempts
        db.commit()
        return result


def _finish(key, status, delay=0, payload=None):
    with SessionLocal() as db:
        serialize_writes(db)
        if payload and payload.get("payment_id") and key[2] == "telegram" and status == "sent":
            # Обновление времени и отметки доставки атомарно. Ответ судьи,
            # который успел прийти, имеет приоритет над отправителем.
            claimed = db.get(Delivery, key)
            if claimed.status != "sending":
                return
            payment = db.get(JudgePayment, payload["payment_id"])
            if payment and not payment.is_paid and (
                not payment.last_payment_response_date or payment.last_payment_response_date < claimed.updated_at
            ):
                payment.reminder_sent = True
                if payload["ignored"]:
                    payment.last_ignore_reminder_date = datetime.utcnow()
                else:
                    payment.reminder_date = datetime.utcnow()
                    payment.last_ignore_reminder_date = None
        db.query(Delivery).filter_by(
            event_id=key[0], recipient_id=key[1], channel=key[2], status="sending"
        ).update({"status": status, "updated_at": datetime.utcnow() + timedelta(seconds=delay)})
        if status != "queued" and not db.query(Delivery).filter(
            Delivery.event_id == key[0], Delivery.status.in_(("queued", "sending"))
        ).first():
            db.query(Batch).filter_by(event_id=key[0]).update({"payload": None})
        db.commit()
    if status in ("unknown", "failed"):
        logger.warning("Требуется проверка доставки %s, канал %s, результат %s", key[0], key[2], status)


async def _deliver(bot, key):
    claimed = _claim(key)
    if not claimed:
        return
    payload, email, attempts = claimed
    try:
        if key[2] == "telegram":
            kwargs = {}
            if payload.get("payment_id"):
                from keyboards import payment_reminder_keyboard
                kwargs["reply_markup"] = payment_reminder_keyboard(payload["payment_id"])
            await bot.send_message(key[1], payload["text"], parse_mode="HTML", **kwargs)
        else:
            from api import email_service
            kind, *args = payload["mail"]
            send = {
                "payment": email_service.send_payment_reminder_email,
                "added": email_service.send_tournament_added_email,
                "changed": email_service.send_tournament_changed_email,
                "deleted": email_service.send_tournament_deleted_email,
                "tomorrow": email_service.send_tournament_reminder_email,
            }[kind]
            if not await asyncio.to_thread(send, email, *args):
                _finish(key, "unknown")
                return
    except RetryAfter as exc:
        _finish(key, "queued" if attempts < 4 else "failed", delay=max(1, exc.timeout))
    except Exception:
        _finish(key, "unknown")
    else:
        _finish(key, "sent", payload=payload)


async def drain(bot, event_id=None):
    now = datetime.utcnow()
    with SessionLocal() as db:
        # После сбоя в окне между отправкой и записью результата
        # безопасно только вынести исход на сверку.
        stale = db.query(Delivery).filter(
            Delivery.status == "sending", Delivery.updated_at < now - timedelta(minutes=10)
        ).update({"status": "unknown", "updated_at": now}, synchronize_session=False)
        if stale:
            logger.warning("Неизвестен результат %s прерванных отправок", stale)
        query = db.query(Delivery.event_id, Delivery.recipient_id, Delivery.channel).filter(
            Delivery.status == "queued", Delivery.updated_at <= now
        )
        if event_id:
            query = query.filter(Delivery.event_id == event_id)
        keys = query.order_by(Delivery.updated_at).limit(100).all()
        db.commit()
    for offset in range(0, len(keys), 10):
        if offset:
            await asyncio.sleep(0.5)
        await asyncio.gather(*(_deliver(bot, tuple(key)) for key in keys[offset:offset+10]))

def create_event(db, name, day, event_id, *, email=True):
    serialize_writes(db)
    name = name.strip()
    if len(name) < 3 or len(name) > 200:
        raise Conflict("Укажите название длиной от 3 до 200 символов.", 400)
    month = RUSSIAN_MONTHS[day.month - 1]
    batch, fresh = enqueue(db, event_id, added_payload(name, f"{day:%d.%m.%Y}", month, email=email))
    if not fresh:
        return batch.tournament_id
    tid = next_id(db, Tournament.tournament_id, RegistrationCancellation.tournament_id)
    event = Tournament(tournament_id=tid, name=name, date=day, month=month)
    db.add(event)
    db.flush()
    batch.tournament_id = event.tournament_id
    return event.tournament_id


def queue_changes(db, event_id, tournament, old, *, email=True):
    changes = []
    for label, previous, current in (
        ("Дата", f"{old[1]:%d.%m.%Y}", f"{tournament.date:%d.%m.%Y}"),
        ("Название", old[0], tournament.name), ("Месяц", old[2], tournament.month),
    ):
        if previous != current:
            changes.append(f"{label}: {previous} → {current}")
    if changes:
        payload = changed_payload(tournament.name, f"{tournament.date:%d.%m.%Y}", changes, email=email)
        enqueue(db, event_id, payload)
