"""Общие команды для Telegram и API. Фиксацией владеет вызывающая сторона."""
from dataclasses import dataclass

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from models import (IdentifierSequence, JudgePayment, Registration, RegistrationCancellation,
                    RegistrationStatus, Tournament)
from utils.date_utils import get_today
from utils.registration_cancellation import record_registration_cancellation


class Conflict(ValueError):
    def __init__(self, message, status=409):
        self.status = status
        super().__init__(message)


def serialize_writes(db: Session):
    # Получаем резерв записи до первого SELECT, включая проверку лимита.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    elif db.get_bind().dialect.name == "postgresql":
        # Единый порядок проверок количества мест, повторов и смены статусов
        # у API и бота. Блокировка снимается при COMMIT или ROLLBACK.
        db.execute(text("SELECT pg_advisory_xact_lock(1162167636, 8)"))


def next_id(db, column, historical_column=None):
    """После serialize_writes. В SQLite без AUTOINCREMENT удалённые ID используются повторно."""
    counter = db.get(IdentifierSequence, column.key)
    if not counter:
        counter = IdentifierSequence(name=column.key, last_id=0)
        db.add(counter)
    if db.get_bind().dialect.name == "postgresql":
        counter.last_id = db.execute(
            text("SELECT nextval(pg_get_serial_sequence(:table_name, :column_name))"),
            {"table_name": column.class_.__tablename__, "column_name": column.key},
        ).scalar_one()
        db.flush([counter])
        return counter.last_id
    previous = db.query(func.max(column)).scalar() or 0
    if historical_column is not None:
        previous = max(previous, db.query(func.max(historical_column)).scalar() or 0)
    counter.last_id = max(counter.last_id, previous) + 1
    db.flush([counter])
    return counter.last_id


def has_financial_history(payment):
    return bool(payment.is_paid or payment.amount is not None or payment.payment_date
                or payment.last_payment_response_status or payment.last_payment_response_date)


def remove_empty_payments(db, payments):
    if any(has_financial_history(p) for p in payments):
        raise Conflict("Уже есть данные об оплате. Обратитесь к администратору для сверки.")
    for payment in payments:
        db.delete(payment)


def add_registration(db, uid, tid, limit):
    serialize_writes(db)
    tournament = db.query(Tournament).filter_by(tournament_id=tid).with_for_update().first()
    if not tournament:
        raise Conflict("Турнир не найден.", 404)
    if tournament.date < get_today():
        raise Conflict("Фестиваль уже прошёл. Запись на него закрыта.", 400)
    if db.query(Registration).filter_by(user_id=uid, tournament_id=tid).first():
        raise Conflict("Вы уже подали заявку на этот турнир.", 400)
    check_capacity(db, tid, limit)
    rid = next_id(db, Registration.registration_id, RegistrationCancellation.registration_id)
    registration = Registration(registration_id=rid, user_id=uid, tournament_id=tid,
                                status=RegistrationStatus.PENDING)
    db.add(registration)
    db.flush()
    return registration, tournament


def check_capacity(db, tid, limit):
    if db.query(Registration).filter_by(
        tournament_id=tid, status=RegistrationStatus.APPROVED
    ).count() >= limit:
        raise Conflict("Достигнут лимит судей.")


def cancel_registration(db, uid, registration_id):
    serialize_writes(db)
    reg = db.query(Registration).filter_by(
        registration_id=registration_id, user_id=uid
    ).with_for_update().first()
    if reg is None:
        raise Conflict("Заявка не найдена или уже отменена.", 404)
    if reg.tournament.date < get_today():
        raise Conflict("Фестиваль уже прошёл. Для исправления обратитесь к администратору.")
    payments = db.query(JudgePayment).filter_by(
        user_id=uid, tournament_id=reg.tournament_id
    ).with_for_update().all()
    remove_empty_payments(db, payments)
    record_registration_cancellation(db, reg)
    db.delete(reg)
    return reg


def remove_tournament(db, tournament):
    # Ограничения на удаление различаются в старых БД. Проверяем историю
    # до каскада независимо от фактического ON DELETE.
    tid = tournament.tournament_id
    if db.query(RegistrationCancellation).filter_by(tournament_id=tid).first():
        raise Conflict("Есть история отмен. Удаление турнира недоступно.")
    payments = db.query(JudgePayment).filter_by(tournament_id=tid).with_for_update().all()
    remove_empty_payments(db, payments)
    db.flush()
    db.delete(tournament)


@dataclass(frozen=True)
class Decision:
    uid: int
    blocked: bool
    email: str | None
    name: str
    day: str

    @property
    def tournament(self):
        return f"{self.day} {self.name}"


def decide(db, registration_id, expected, target, limit):
    serialize_writes(db)
    reg = db.query(Registration).filter_by(registration_id=registration_id).with_for_update().first()
    if not reg:
        raise Conflict("Заявка не найдена.", 404)
    if reg.status != expected or expected == target:
        raise Conflict("Решение уже принято. Обновите список заявок.")
    tid, uid = reg.tournament_id, reg.user_id
    tournament = db.query(Tournament).filter_by(tournament_id=tid).with_for_update().one()
    if tournament.date < get_today():
        raise Conflict("Фестиваль уже прошёл.")
    payments = db.query(JudgePayment).filter_by(user_id=uid, tournament_id=tid).with_for_update().all()
    if target == RegistrationStatus.APPROVED:
        if reg.user.is_blocked:
            raise Conflict("Судья заблокирован.")
        check_capacity(db, tid, limit)
        if not payments:
            db.add(JudgePayment(payment_id=next_id(db, JudgePayment.payment_id),
                                user_id=uid, tournament_id=tid))
    elif expected == RegistrationStatus.APPROVED:
        remove_empty_payments(db, payments)
    reg.status = target
    return Decision(uid, reg.user.is_blocked, reg.user.email, tournament.name, f"{tournament.date:%d.%m.%Y}")
