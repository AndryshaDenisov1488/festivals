from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy import Column, Integer, BigInteger, String, ForeignKey, Date, Index, Float, DateTime, Boolean, CheckConstraint
from sqlalchemy.orm import relationship
from datetime import datetime, timezone

Base = declarative_base()
# SQLite требует ровно INTEGER для автонумерации. Telegram ID могут превышать int32.
ID = BigInteger().with_variant(Integer, "sqlite")

# Возможные статусы заявки
class RegistrationStatus:
    PENDING = 'pending'
    APPROVED = 'approved'
    REJECTED = 'rejected'

class User(Base):
    __tablename__ = 'users'

    user_id = Column(ID, primary_key=True, index=True)
    first_name = Column(String(50), nullable=False)
    last_name = Column(String(50), nullable=False)
    function = Column(String(100), nullable=False)
    category = Column(String(50), nullable=False)

    # Новые поля для веб-версии
    email = Column(String(255), nullable=True, unique=True, index=True)
    email_verified = Column(Boolean, nullable=False, default=False)
    is_blocked = Column(Boolean, nullable=False, default=False)
    is_admin = Column(Boolean, nullable=False, default=False)
    email_verification_code = Column(String(20), nullable=True)
    email_verification_expires_at = Column(DateTime, nullable=True)
    password_hash = Column(String(255), nullable=True)

    registrations = relationship("Registration", back_populates="user", cascade="all, delete-orphan")
    
    # Ограничения для валидации данных
    __table_args__ = (
        CheckConstraint('length(first_name) >= 2', name='check_first_name_length'),
        CheckConstraint('length(last_name) >= 2', name='check_last_name_length'),
        CheckConstraint('length(function) >= 2', name='check_function_length'),
        CheckConstraint('length(category) >= 1', name='check_category_length'),
    )

class Tournament(Base):
    __tablename__ = 'tournaments'

    tournament_id = Column(ID, primary_key=True, index=True)
    month = Column(String(20), nullable=False)  # Название месяца (например, "Январь", "Февраль" и т.д.)
    date = Column(Date, nullable=False)     # Дата турнира
    name = Column(String(200), nullable=False)   # Название турнира
    #location = Column(String, nullable=False)
    #time = Column(String, nullable=True)

    registrations = relationship("Registration", back_populates="tournament", cascade="all, delete-orphan")
    
    # Ограничения для валидации данных
    __table_args__ = (
        CheckConstraint('length(month) >= 3', name='check_month_length'),
        CheckConstraint('length(name) >= 3', name='check_tournament_name_length'),
    )

class Registration(Base):
    __tablename__ = 'registrations'

    registration_id = Column(ID, primary_key=True, index=True)
    user_id = Column(ID, ForeignKey('users.user_id'), nullable=False)
    tournament_id = Column(ID, ForeignKey('tournaments.tournament_id', ondelete='CASCADE'), nullable=False)
    status = Column(String, default=RegistrationStatus.PENDING, nullable=False)

    user = relationship("User", back_populates="registrations")
    tournament = relationship("Tournament", back_populates="registrations")
    
    # Индексы для улучшения производительности
    __table_args__ = (
        Index('uq_registration_pair', 'user_id', 'tournament_id', unique=True),
        Index('idx_tournament_status', 'tournament_id', 'status'),
        Index('idx_user_status', 'user_id', 'status'),
    )


class RegistrationCancellation(Base):
    __tablename__ = 'registration_cancellations'

    cancellation_id = Column(ID, primary_key=True, index=True)
    registration_id = Column(ID, nullable=False)
    user_id = Column(ID, ForeignKey('users.user_id'), nullable=False)
    tournament_id = Column(ID, ForeignKey('tournaments.tournament_id', ondelete='CASCADE'), nullable=False)
    previous_status = Column(String, nullable=False)
    cancelled_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)

    user = relationship("User")
    tournament = relationship("Tournament")

    __table_args__ = (
        Index('idx_cancellation_user', 'user_id'),
        Index('idx_cancellation_tournament', 'tournament_id'),
        Index('idx_cancellation_previous_status', 'previous_status'),
        Index('idx_cancellation_cancelled_at', 'cancelled_at'),
    )

class JudgePayment(Base):
    """Таблица для отслеживания оплаты судей"""
    __tablename__ = 'judge_payments'
    
    payment_id = Column(ID, primary_key=True, index=True)
    user_id = Column(ID, ForeignKey('users.user_id'), nullable=False)
    tournament_id = Column(ID, ForeignKey('tournaments.tournament_id', ondelete='CASCADE'), nullable=False)
    amount = Column(Float, nullable=True)  # Сумма оплаты (может быть None если не оплачено)
    is_paid = Column(Boolean, default=False, nullable=False)  # Оплачено ли
    payment_date = Column(DateTime, nullable=True)  # Дата оплаты
    reminder_sent = Column(Boolean, default=False, nullable=False)  # Отправлено ли напоминание
    reminder_date = Column(DateTime, nullable=True)  # Дата отправки напоминания
    last_payment_response_status = Column(String(20), nullable=True)  # paid/unpaid - последний ответ судьи
    last_payment_response_date = Column(DateTime, nullable=True)  # Когда судья последний раз ответил
    last_ignore_reminder_date = Column(DateTime, nullable=True)  # Последнее 30-минутное напоминание об игноре
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    
    user = relationship("User")
    tournament = relationship("Tournament")
    
    # Индексы для улучшения производительности
    __table_args__ = (
        Index('uq_payment_pair', 'user_id', 'tournament_id', unique=True),
        Index('idx_user_payment', 'user_id'),
        Index('idx_tournament_payment', 'tournament_id'),
        Index('idx_payment_status', 'is_paid'),
        Index('idx_reminder_status', 'reminder_sent'),
        Index('idx_payment_response_status', 'last_payment_response_status'),
        Index('idx_payment_response_date', 'last_payment_response_date'),
        # Ограничения для валидации данных
        CheckConstraint('amount IS NULL OR amount >= 0', name='check_amount_positive'),
    )


class IdentifierSequence(Base):
    """Идентификаторы команд из Telegram не должны указывать на новый объект."""
    __tablename__ = "identifier_sequences"

    name = Column(String(32), primary_key=True)
    last_id = Column(ID, nullable=False)


class NotificationBatch(Base):
    """Идентификатор команды остаётся после очистки её содержимого."""
    __tablename__ = "notification_batches"

    event_id = Column(String(180), primary_key=True)
    fingerprint = Column(String(64), nullable=False)
    tournament_id = Column(ID)
    payload = Column(String)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class NotificationDelivery(Base):
    __tablename__ = "notification_deliveries"

    event_id = Column(String(180), ForeignKey("notification_batches.event_id"), primary_key=True)
    recipient_id = Column(ID, primary_key=True)
    channel = Column(String(12), primary_key=True)
    status = Column(String(12), nullable=False, default="queued")
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    attempts = Column(Integer, nullable=False, default=0)

    __table_args__ = (Index("idx_delivery_queue", "status", "updated_at"),)
