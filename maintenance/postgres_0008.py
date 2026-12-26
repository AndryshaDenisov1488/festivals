"""Transactional, offline transfer of festivals 0007. No outbound integrations.

Only aggregate counts and fixed diagnostic codes are emitted. Never point the
SQLite argument at a live WAL. The PostgreSQL target must be empty for import.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import date, datetime
import logging
from pathlib import Path
import os
import re
import sqlite3
import subprocess

from alembic import command
from alembic.config import Config
import sqlalchemy as sa
from psycopg2.extras import execute_values


OLD = "0007_festival_integrity"
NEW = "0008_festivals_postgresql"
TABLES = (
    "users", "tournaments", "registrations", "judge_payments", "registration_cancellations",
    "identifier_sequences", "notification_batches", "notification_deliveries",
)
IDS = {
    "tournaments": "tournament_id",
    "registrations": "registration_id",
    "judge_payments": "payment_id",
    "registration_cancellations": "cancellation_id",
}
TRIGGERS = {"protect_cancellation_history", "protect_historical_id", "protect_payment_history"}
HISTORICAL_FK = "fk_cancellation_tournament"
COLUMNS = {
    "users": "user_id first_name last_name function category email email_verified is_admin "
             "email_verification_code email_verification_expires_at password_hash is_blocked",
    "tournaments": "tournament_id month date name",
    "registrations": "registration_id user_id tournament_id status",
    "judge_payments": "payment_id user_id tournament_id amount is_paid payment_date reminder_sent "
                      "reminder_date created_at last_payment_response_status last_payment_response_date "
                      "last_ignore_reminder_date",
    "registration_cancellations": "cancellation_id registration_id user_id tournament_id previous_status cancelled_at",
    "identifier_sequences": "name last_id",
    "notification_batches": "event_id fingerprint tournament_id payload created_at",
    "notification_deliveries": "event_id recipient_id channel status updated_at attempts",
    "sqlite_sequence": "rowid name seq",
}
TYPES = {"INTEGER": "BIGINT", "BOOLEAN": "BOOLEAN", "DATE": "DATE",
         "DATETIME": "TIMESTAMP WITHOUT TIME ZONE", "FLOAT": "DOUBLE PRECISION"}
EXPECTED_INDEXES = {
    "idx_cancellation_cancelled_at", "idx_cancellation_previous_status", "idx_cancellation_tournament",
    "idx_cancellation_user", "idx_delivery_queue", "idx_payment_response_date", "idx_payment_response_status",
    "idx_payment_status", "idx_reminder_status", "idx_tournament_payment", "idx_user_payment",
    "ix_judge_payments_payment_id", "ix_registration_cancellations_cancellation_id",
    "ix_registrations_registration_id", "ix_tournaments_tournament_id", "ix_users_email", "ix_users_user_id",
    "uq_payment_pair", "uq_registration_pair",
}


class TransferError(RuntimeError):
    """Fixed diagnostics only, no source values or driver details."""


def require(condition, reason):
    if not condition:
        raise TransferError(reason)


def source_info(src, table):
    info = src.execute(f'PRAGMA table_info("{table}")').fetchall()
    require({c[1] for c in info} == set(COLUMNS[table].split()), "column mismatch: " + table)
    return info


def source_indexes(src):
    result = {}
    for table in TABLES:
        for _, name, unique, origin, partial in src.execute(f'PRAGMA index_list("{table}")'):
            if origin == "pk":
                continue
            require(name in EXPECTED_INDEXES and not partial, "unexpected SQLite index")
            columns = tuple(row[2] for row in src.execute(f'PRAGMA index_info("{name}")'))
            require(set(columns) <= set(COLUMNS[table].split()), "unsupported SQLite index expression")
            result[name] = (table, bool(unique), columns)
    require(set(result) == EXPECTED_INDEXES, "SQLite index inventory changed")
    return result


def foreign_keys(src):
    keys = set()
    for table in TABLES:
        for _, _, parent, col, remote, on_update, on_delete, _ in src.execute(f'PRAGMA foreign_key_list("{table}")'):
            require(parent in TABLES and col in COLUMNS[table].split() and remote in COLUMNS[parent].split(),
                    "unexpected foreign key columns")
            require(on_update == "NO ACTION" and on_delete in ("CASCADE", "NO ACTION"), "unexpected FK action")
            keys.add((table, col, parent, remote, on_delete))
    require(len(keys) == 7, "unexpected number of foreign keys")
    return keys


def exceptions(src):
    return list(src.execute(
        "SELECT cancellation_id,tournament_id FROM registration_cancellations c "
        "WHERE NOT EXISTS (SELECT 1 FROM tournaments t WHERE t.tournament_id=c.tournament_id) "
        "ORDER BY cancellation_id"
    ))


def validate_source(src, expected):
    require(src.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
    actual = {name for name, in src.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    require(actual == set(COLUMNS) | {"alembic_version"}, "unexpected SQLite table inventory")
    require(src.execute("SELECT version_num FROM alembic_version").fetchall() == [(OLD,)], "expected revision 0007")
    for table in TABLES:
        source_info(src, table)
    source_indexes(src)
    foreign_keys(src)
    triggers = {row[0] for row in src.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    require(triggers == TRIGGERS, "SQLite trigger inventory changed")
    violations = list(src.execute("PRAGMA foreign_key_check"))
    require(len(violations) == expected and all(
        table == "registration_cancellations" and parent == "tournaments"
        for table, _, parent, _ in violations
    ), "unexpected SQLite FK baseline")
    require({row for _, row, _, _ in violations} == {row[0] for row in exceptions(src)}, "FK baseline mismatch")
    require({r[0] for r in src.execute("SELECT name FROM sqlite_sequence")} == set(IDS), "sequence set mismatch")
    require({r[0] for r in src.execute("SELECT name FROM identifier_sequences")} ==
            {"payment_id", "registration_id", "tournament_id"}, "counter set mismatch")


@contextmanager
def snapshot(path, expected):
    path = Path(path).resolve(strict=True)
    require(path.is_file() and all(not Path(str(path) + sidecar).exists()
                                  for sidecar in ("-wal", "-journal", "-shm")), "offline SQLite snapshot required")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as src:
        src.execute("PRAGMA query_only=ON")
        src.execute("PRAGMA trusted_schema=OFF")
        src.execute("BEGIN")
        validate_source(src, expected)
        yield src


def pg_type(dtype):
    if re.fullmatch(r"VARCHAR(?:\(\d+\))?", dtype):
        return dtype
    require(dtype in TYPES, "unsupported SQLite type")
    return TYPES[dtype]


def primary_key(info):
    return [c[1] for c in sorted(info, key=lambda c: c[5]) if c[5]]


def normalize(value, dtype):
    if value is None:
        return None
    if dtype == "BOOLEAN":
        require(value in (0, 1), "invalid boolean")
        return bool(value)
    if dtype == "DATE":
        return date.fromisoformat(value)
    if dtype == "DATETIME":
        value = datetime.fromisoformat(value)
        require(value.tzinfo is None, "unexpected timestamp offset")
        return value
    return value


def rows(src, table):
    columns = COLUMNS[table].split()
    if table == "sqlite_sequence":
        return list(src.execute("SELECT rowid, name, seq FROM sqlite_sequence"))
    types = {c[1]: c[2] for c in source_info(src, table)}
    return [tuple(normalize(v, types[col]) for col, v in zip(columns, row, strict=True))
            for row in src.execute(f'SELECT {", ".join(columns)} FROM "{table}"')]


def watermark(src, table):
    pk = IDS[table]
    limits = [
        src.execute(f'SELECT MAX({pk}) FROM "{table}"').fetchone()[0],
        src.execute("SELECT MAX(seq) FROM sqlite_sequence WHERE name=?", (table,)).fetchone()[0],
        src.execute("SELECT MAX(last_id) FROM identifier_sequences WHERE name=?", (pk,)).fetchone()[0],
    ]
    if table in ("registrations", "tournaments"):
        limits.append(src.execute(f"SELECT MAX({pk}) FROM registration_cancellations").fetchone()[0])
    return max(0, *(n for n in limits if n is not None))


def create_table(src, db, table):
    info = source_info(src, table)
    declarations = []
    for _, name, dtype, required, default, _ in info:
        spec = f'"{name}" {pg_type(dtype)}'
        if name == IDS.get(table):
            spec += " GENERATED BY DEFAULT AS IDENTITY"
        if required:
            spec += " NOT NULL"
        if default is not None:
            require(dtype == "BOOLEAN" and default.strip("()") == "0", "unexpected SQLite column default")
            spec += " DEFAULT FALSE"
        declarations.append(spec)
    declarations.append("PRIMARY KEY (" + ", ".join(primary_key(info)) + ")")
    db.exec_driver_sql(f'CREATE TABLE "{table}" ({", ".join(declarations)})')


def history_triggers(db):
    condition = """is_paid OR amount IS NOT NULL OR payment_date IS NOT NULL
                   OR last_payment_response_status IS NOT NULL OR last_payment_response_date IS NOT NULL"""
    paid = re.sub(r"\b(is_paid|amount|payment_date|last_payment_response_status|last_payment_response_date)\b",
                  r"OLD.\1", condition)
    guards = {
        "protect_cancellation_history": (
            "BEFORE DELETE", "tournaments",
            "EXISTS (SELECT 1 FROM registration_cancellations WHERE tournament_id = OLD.tournament_id) "
            f"OR EXISTS (SELECT 1 FROM judge_payments WHERE tournament_id = OLD.tournament_id AND ({condition}))",
        ),
        "protect_historical_id": (
            "AFTER INSERT OR UPDATE OF tournament_id", "tournaments",
            "EXISTS (SELECT 1 FROM registration_cancellations WHERE tournament_id = NEW.tournament_id)",
        ),
        "protect_payment_history": ("BEFORE DELETE", "judge_payments", paid),
    }
    for name, (event, table, test) in guards.items():
        result = "OLD" if event == "BEFORE DELETE" else "NEW"
        db.exec_driver_sql(f"""
            CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql SET search_path = public AS $guard$
            BEGIN
                IF {test} THEN
                    RAISE EXCEPTION 'protected festival history' USING ERRCODE = '23514';
                END IF;
                RETURN {result};
            END
            $guard$
        """)
        db.exec_driver_sql(f"CREATE TRIGGER {name} {event} ON {table} FOR EACH ROW EXECUTE FUNCTION {name}()")


def build_postgres(src, db):
    for table in TABLES:
        create_table(src, db, table)
    # Keep every original sqlite_sequence row, including duplicate names. The
    # native identity sequence uses the highest observed watermark per table.
    db.exec_driver_sql("CREATE TABLE sqlite_sequence(rowid BIGINT PRIMARY KEY, name TEXT, seq BIGINT)")
    with db.connection.driver_connection.cursor() as cursor:
        for table, fields in COLUMNS.items():
            execute_values(cursor, f'INSERT INTO "{table}" ({", ".join(fields.split())}) VALUES %s',
                           rows(src, table), page_size=500)
    for name, (table, unique, cols) in source_indexes(src).items():
        db.exec_driver_sql(f'CREATE {"UNIQUE " if unique else ""}INDEX "{name}" ON "{table}" ({", ".join(cols)})')
    for table, col, parent, remote, action in foreign_keys(src):
        history = (table, parent) == ("registration_cancellations", "tournaments")
        name = HISTORICAL_FK if history else f"fk_{table}_{col}"
        db.exec_driver_sql(
            f"ALTER TABLE {table} ADD CONSTRAINT {name} FOREIGN KEY ({col}) "
            f"REFERENCES {parent} ({remote}) ON DELETE {action}" + (" NOT VALID" if history else "")
        )
    for table, key in IDS.items():
        high = watermark(src, table)
        db.exec_driver_sql("SELECT setval(pg_get_serial_sequence(%s,%s),%s,%s)",
                           (table, key, max(high, 1), bool(high)))
    history_triggers(db)


def pg_watermark(db, table):
    name = db.exec_driver_sql("SELECT pg_get_serial_sequence(%s,%s)", (table, IDS[table])).scalar_one()
    require(name == f"public.{table}_{IDS[table]}_seq", "unexpected identity sequence")
    value, called = db.exec_driver_sql(f"SELECT last_value, is_called FROM {name}").one()
    return value if called else 0


def verify(src, db, *, recovery=False):
    require(db.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [NEW],
            "incorrect PostgreSQL revision")
    inspect = sa.inspect(db)
    require(set(inspect.get_table_names()) == set(COLUMNS) | {"alembic_version"}, "PostgreSQL table mismatch")
    totals, actual_indexes, actual_fks = {}, {}, set()
    for table, fields in COLUMNS.items():
        cols = fields.split()
        require(set(cols) == {c["name"] for c in inspect.get_columns(table)}, "PostgreSQL column mismatch: " + table)
        if table == "sqlite_sequence" and recovery:
            continue
        expected = rows(src, table)
        copied = [tuple(row) for row in db.exec_driver_sql(f'SELECT {", ".join(cols)} FROM "{table}"')]
        require(len(expected) == len(copied) and set(expected) == set(copied), "row mismatch: " + table)
        totals[table] = len(copied)
        if table == "sqlite_sequence":
            continue
        require(inspect.get_pk_constraint(table)["constrained_columns"] == primary_key(source_info(src, table)),
                "PK mismatch: " + table)
        for index in inspect.get_indexes(table):
            actual_indexes[index["name"]] = (table, index["unique"], tuple(index["column_names"]))
        for fk in inspect.get_foreign_keys(table):
            actual_fks.add((table, fk["constrained_columns"][0], fk["referred_table"], fk["referred_columns"][0],
                            fk["options"].get("ondelete", "NO ACTION")))
    require(source_indexes(src) == actual_indexes, "index mismatch")
    require(foreign_keys(src) == actual_fks, "foreign key mismatch")
    unvalidated = db.exec_driver_sql(
        "SELECT conname FROM pg_constraint WHERE connamespace='public'::regnamespace "
        "AND contype='f' AND NOT convalidated"
    ).scalars().all()
    require(unvalidated == [HISTORICAL_FK], "unexpected unvalidated keys")
    missing = db.exec_driver_sql(
        "SELECT cancellation_id,tournament_id FROM registration_cancellations c "
        "WHERE NOT EXISTS (SELECT 1 FROM tournaments t WHERE t.tournament_id=c.tournament_id) "
        "ORDER BY cancellation_id"
    ).all()
    require(exceptions(src) == [tuple(row) for row in missing], "historical links changed")
    triggers = db.exec_driver_sql(
        "SELECT tgname FROM pg_trigger JOIN pg_class ON tgrelid=pg_class.oid "
        "WHERE relnamespace='public'::regnamespace AND NOT tgisinternal AND tgenabled='O'"
    ).scalars().all()
    require(set(triggers) == TRIGGERS, "trigger mismatch")
    for table in IDS:
        require(pg_watermark(db, table) == watermark(src, table), "identity mismatch: " + table)
    return {"rows": totals, "indexes": len(actual_indexes), "triggers": len(triggers),
            "foreign_keys": len(actual_fks), "legacy_links": len(missing), "identities": len(IDS)}


def recovery_copy(src, db, destination):
    """Write all committed PG rows to a NEW 0007 file. Never open the original for writing."""
    require(db.exec_driver_sql("SELECT version_num FROM alembic_version").scalars().all() == [NEW],
            "incorrect PostgreSQL revision")
    destination = Path(destination)
    require(not any(Path(str(destination) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")),
            "destination has SQLite sidecars")
    fd = os.open(destination, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    os.close(fd)
    # The source supplies only the verified original schema. No application
    # state is restored from a stale SQLite snapshot.
    with closing(sqlite3.connect(destination)) as dst:
        dst.execute("PRAGMA foreign_keys=OFF")
        dst.execute("PRAGMA trusted_schema=OFF")
        dst.execute("BEGIN IMMEDIATE")
        objects = src.execute(
            "SELECT type,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' "
            "ORDER BY rowid"
        ).fetchall()
        for kind, ddl in objects:
            if kind == "table":
                dst.execute(ddl)
        dst.execute("INSERT INTO alembic_version VALUES (?)", (OLD,))
        for table in TABLES:
            fields = ", ".join(COLUMNS[table].split())
            params = ", ".join("?" for _ in COLUMNS[table].split())
            copied = db.exec_driver_sql(f"SELECT {fields} FROM {table}")
            dst.executemany(f"INSERT INTO {table} ({fields}) VALUES ({params})", (
                tuple(item.isoformat(" ", "microseconds") if isinstance(item, datetime)
                      else item.isoformat() if isinstance(item, date) else item for item in row)
                for row in copied
            ))
        # Only the empty destination's generated sequence metadata is replaced.
        dst.execute("DELETE FROM sqlite_sequence")
        dst.executemany("INSERT INTO sqlite_sequence(rowid,name,seq) VALUES (?,?,?)", (
            tuple(row) for row in db.exec_driver_sql("SELECT rowid,name,seq FROM sqlite_sequence ORDER BY rowid")
        ))
        for table in IDS:
            high = pg_watermark(db, table)
            require(high >= watermark(dst, table), "identity below data watermark: " + table)
            dst.execute("UPDATE sqlite_sequence SET seq=? WHERE rowid=("
                        "SELECT MIN(rowid) FROM sqlite_sequence WHERE name=?)", (high, table))
        for kind, ddl in objects:
            if kind in ("index", "trigger"):
                dst.execute(ddl)
        require(exceptions(src) == exceptions(dst), "historical links changed")
        validate_source(dst, len(exceptions(src)))
        result = verify(dst, db, recovery=True)
        dst.commit()
        return result


def run(src, engine, mode="verify", destination=None):
    require(engine.dialect.name == "postgresql", "PostgreSQL target required")
    with engine.begin() as db:
        if mode != "import":
            db.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        db.exec_driver_sql("SET LOCAL search_path = public")
        db.exec_driver_sql("SET LOCAL TIME ZONE 'UTC'")
        db.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        actual = db.exec_driver_sql(
            "SELECT current_database(), current_user, current_setting('server_version_num')::integer, "
            "inet_server_addr() IS NULL, current_setting('port'), "
            "(SELECT rolsuper FROM pg_roles WHERE rolname=current_user)"
        ).one()
        require(actual[0] == engine.url.database and actual[1] == engine.url.username, "unexpected role or database")
        if actual[0] == "festivals":
            require(actual[1] == "judges" and actual[2] // 10000 == 18 and actual[3] and actual[4] == "5432"
                    and not actual[5], "unexpected working PostgreSQL cluster")
            if mode != "verify":
                for service in ("judges-api", "judges-bot"):
                    state = subprocess.check_output(
                        ["systemctl", "show", "-p", "ActiveState", "--value", service], text=True
                    ).strip()
                    require(state == "inactive", "stop writers before transfer")
        if mode == "import":
            db.exec_driver_sql("SELECT pg_advisory_xact_lock(1162167636, 8)")
            require(not db.exec_driver_sql(
                "SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace LIMIT 1"
            ).first(), "nonempty target refused")
            db.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
            db.exec_driver_sql("INSERT INTO alembic_version VALUES (%s)", (OLD,))
            cfg = Config()
            cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "alembic"))
            cfg.attributes.update(connection=db, festivals_snapshot=src)
            command.upgrade(cfg, NEW)
        if mode == "rollback-copy":
            return recovery_copy(src, db, destination)
        return verify(src, db)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--mode", choices=["import", "verify", "rollback-copy"], required=True)
    parser.add_argument("--destination", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        require((args.mode == "rollback-copy") == bool(args.destination), "invalid destination option")
        url = sa.engine.make_url(os.environ["DATABASE_URL"])
        require(url.drivername == "postgresql+psycopg2" and url.host in (None, "", "localhost", "127.0.0.1")
                and set(url.query) <= {"host", "port"} and url.query.get("host") in (None, "/var/run/postgresql")
                and url.username and
                bool(re.fullmatch(r"festivals(?:_[a-z0-9_]+)?", url.database or "")), "unexpected PostgreSQL target")
        engine = sa.create_engine(url, future=True, hide_parameters=True, poolclass=sa.pool.NullPool,
                                  connect_args={"connect_timeout": 5})
        with snapshot(args.source, 10) as src:
            totals = run(src, engine, args.mode, args.destination)
        print("PASS", args.mode, totals)
    except TransferError as err:
        raise SystemExit("FAILED: " + str(err)) from None
    except Exception as err:
        raise SystemExit("FAILED: " + type(err).__name__ + " (details withheld)") from None


if __name__ == "__main__":
    main()
