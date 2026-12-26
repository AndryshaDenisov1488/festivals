"""Festivals 0007 SQLite snapshot -> empty PostgreSQL database.

Run via python -m maintenance.postgres_0008. Never upgrade a live SQLite file.
"""
from alembic import op

revision = "0008_festivals_postgresql"
down_revision = "0007_festival_integrity"
branch_labels = None
depends_on = None


def upgrade():
    db = op.get_bind()
    attrs = op.get_context().config.attributes
    if db.dialect.name != "postgresql" or "festivals_snapshot" not in attrs:
        raise RuntimeError("Run maintenance.postgres_0008 with a checked offline SQLite snapshot.")
    from maintenance.postgres_0008 import build_postgres
    build_postgres(attrs["festivals_snapshot"], db)


def downgrade():
    raise RuntimeError("Preserve PostgreSQL. Build a verified separate SQLite recovery file instead.")
