"""Add delivery records and invariants without editing historical data.

Use a verified backup and stop writers before upgrading. Existing references
to deleted tournaments remain visible to PRAGMA foreign_key_check.
"""
import logging

import sqlalchemy as sa
from alembic import op


revision = "0007_festival_integrity"
down_revision = "0006_remove_tournament_budgets"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    if db.dialect.name != "sqlite":
        raise RuntimeError("This migration requires the verified SQLite schema")
    for table in ("registrations", "judge_payments"):
        duplicate = db.exec_driver_sql(
            f"SELECT 1 FROM {table} GROUP BY user_id, tournament_id HAVING COUNT(*) > 1 LIMIT 1"
        ).first()
        if duplicate:
            raise RuntimeError(f"Duplicate pairs in {table}. Reconcile before migration.")
    before = set(db.exec_driver_sql("PRAGMA foreign_key_check").fetchall())
    if any(table != "registration_cancellations" or parent != "tournaments"
           for table, _, parent, _ in before):
        raise RuntimeError("Unexpected foreign key inconsistencies. Review before migration.")
    if before:
        logging.warning("Retaining %d unresolved tournament references for investigation", len(before))
    if not db.connection.driver_connection.in_transaction:
        db.exec_driver_sql("BEGIN IMMEDIATE")

    op.create_table(
        "identifier_sequences",
        sa.Column("name", sa.String(32), primary_key=True),
        sa.Column("last_id", sa.Integer(), nullable=False),
    )
    for table, column in (("tournaments", "tournament_id"), ("registrations", "registration_id"),
                          ("judge_payments", "payment_id")):
        db.exec_driver_sql(
            f"INSERT INTO identifier_sequences(name, last_id) SELECT ?, COALESCE(MAX({column}), 0) FROM {table}",
            (column,),
        )
    op.create_index("uq_registration_pair", "registrations", ["user_id", "tournament_id"], unique=True)
    op.create_index("uq_payment_pair", "judge_payments", ["user_id", "tournament_id"], unique=True)
    op.create_table(
        "notification_batches",
        sa.Column("event_id", sa.String(180), primary_key=True),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("tournament_id", sa.Integer()),
        sa.Column("payload", sa.String()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_table(
        "notification_deliveries",
        sa.Column("event_id", sa.String(180), sa.ForeignKey("notification_batches.event_id"), primary_key=True),
        sa.Column("recipient_id", sa.Integer(), primary_key=True),
        sa.Column("channel", sa.String(12), primary_key=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
    )
    op.create_index("idx_delivery_queue", "notification_deliveries", ["status", "updated_at"])
    # The actual cancellation FK uses CASCADE. Protect it even if an old
    # program deletes a tournament with PRAGMA foreign_keys disabled.
    op.execute("""
        CREATE TRIGGER protect_cancellation_history BEFORE DELETE ON tournaments
        WHEN EXISTS (SELECT 1 FROM registration_cancellations WHERE tournament_id = OLD.tournament_id)
          OR EXISTS (
              SELECT 1 FROM judge_payments WHERE tournament_id = OLD.tournament_id
              AND (is_paid OR amount IS NOT NULL OR payment_date IS NOT NULL
                   OR last_payment_response_status IS NOT NULL OR last_payment_response_date IS NOT NULL)
          )
        BEGIN SELECT RAISE(ABORT, 'tournament has protected history'); END
    """)
    op.execute("""
        CREATE TRIGGER protect_historical_id AFTER INSERT ON tournaments
        WHEN EXISTS (SELECT 1 FROM registration_cancellations WHERE tournament_id = NEW.tournament_id)
        BEGIN SELECT RAISE(ABORT, 'tournament ID has cancellation history'); END
    """)
    op.execute("""
        CREATE TRIGGER protect_payment_history BEFORE DELETE ON judge_payments
        WHEN OLD.is_paid OR OLD.amount IS NOT NULL OR OLD.payment_date IS NOT NULL
            OR OLD.last_payment_response_status IS NOT NULL OR OLD.last_payment_response_date IS NOT NULL
        BEGIN SELECT RAISE(ABORT, 'payment has history'); END
    """)
    if set(db.exec_driver_sql("PRAGMA foreign_key_check").fetchall()) != before:
        raise RuntimeError("Foreign key baseline changed during migration")


def downgrade():
    raise RuntimeError("Do not drop delivery history. Roll back application code and keep the additive schema.")
