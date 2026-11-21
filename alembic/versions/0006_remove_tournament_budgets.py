"""Remove only tournament budgeting; requires a verified backup.

Judge payment records and all other application data remain untouched.
"""

from alembic import op
import sqlalchemy as sa

revision = "0006_remove_tournament_budgets"
down_revision = "0005_payment_reminder_responses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Current metadata does not create the retired table on fresh installations.
    if sa.inspect(op.get_bind()).has_table("tournament_budgets"):
        op.drop_table("tournament_budgets")


def downgrade() -> None:
    raise RuntimeError(
        "Budget removal is irreversible. Recover historical budget data only "
        "from a verified backup after reviewing newer production records."
    )
