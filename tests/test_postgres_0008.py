"""Synthetic SQLite 0007 fixture and opt-in empty PostgreSQL 18 integration test."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
import importlib.util
import os
from pathlib import Path
import sqlite3
from threading import Barrier

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from maintenance import postgres_0008 as transfer
from models import Base, JudgePayment, RegistrationCancellation
from services import dashboard_service, delivery, payment_system
from services.registrations import Conflict, add_registration, cancel_registration, decide
from utils.date_utils import get_today


UID = 5_000_000_001


@pytest.fixture
def sqlite_snapshot(tmp_path):
    path = tmp_path / "synthetic.db"
    engine = sa.create_engine(f"sqlite:///{path.as_posix()}", future=True)
    metadata = sa.MetaData()
    for name in ("users", "tournaments", "registrations", "judge_payments", "registration_cancellations"):
        table = Base.metadata.tables[name].to_metadata(metadata)
        if name in transfer.IDS:
            table.dialect_options["sqlite"]["autoincrement"] = True
        if name in ("registrations", "judge_payments"):
            for fk in table.foreign_key_constraints:
                fk.ondelete = None
    for table in metadata.tables.values():
        for index in table.indexes.copy():
            if index.name in {"uq_registration_pair", "uq_payment_pair", "idx_tournament_status", "idx_user_status"}:
                table.indexes.remove(index)
    metadata.create_all(engine)
    revision = Path(__file__).parents[1] / "alembic/versions/0007_festival_integrity.py"
    spec = importlib.util.spec_from_file_location("integrity", revision)
    old = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE alembic_version(version_num VARCHAR(32) PRIMARY KEY)")
        conn.exec_driver_sql("INSERT INTO alembic_version VALUES (?)", (transfer.OLD,))
        conn.exec_driver_sql(
            "INSERT INTO users (user_id,first_name,last_name,function,category,email_verified,is_admin,is_blocked) "
            "VALUES (?,'Test','Judge','Judge','A',1,0,0)", (UID,))
        conn.exec_driver_sql("INSERT INTO tournaments VALUES(1,'Май',?,'Тест')", (get_today().isoformat(),))
        conn.exec_driver_sql("INSERT INTO registrations VALUES(1,?,1,'approved')", (UID,))
        conn.exec_driver_sql(
            "INSERT INTO judge_payments(payment_id,user_id,tournament_id,amount,is_paid,reminder_sent,created_at) "
            "VALUES(1,?,1,5000.25,1,1,'2026-02-01 01:02:03.123456')", (UID,))
        conn.exec_driver_sql(
            "INSERT INTO registration_cancellations VALUES(?,?,?,?,?,?)",
            [(i, i, UID, i + 10, "approved", "2026-02-01 01:02:03") for i in range(1, 11)])
        conn.exec_driver_sql("INSERT INTO sqlite_sequence(name,seq) VALUES (?,?)",
                             [(name, 3_000_000_000) for name in transfer.IDS])
        with Operations.context(MigrationContext.configure(conn)):
            old.upgrade()
    engine.dispose()
    return path


def test_preflight_guards(sqlite_snapshot):
    with transfer.snapshot(sqlite_snapshot, 10) as src:
        assert len(transfer.exceptions(src)) == 10
        assert transfer.watermark(src, "registrations") == 3_000_000_000
        with pytest.raises(sqlite3.OperationalError):
            src.execute("UPDATE users SET is_admin=1")
    with pytest.raises(transfer.TransferError):
        with transfer.snapshot(sqlite_snapshot, 9):
            pass
    with closing(sqlite3.connect(sqlite_snapshot)) as src:
        src.execute("CREATE TABLE unexpected(id INTEGER)")
    with pytest.raises(transfer.TransferError):
        with transfer.snapshot(sqlite_snapshot, 10):
            pass


@pytest.mark.skipif(not os.environ.get("FESTIVALS_TEST_POSTGRES"), reason="requires empty local festivals_0008_test")
def test_pg_cutover_and_reverse_copy(sqlite_snapshot, tmp_path, monkeypatch):
    url = sa.engine.make_url(os.environ["FESTIVALS_TEST_POSTGRES"])
    assert url.database == "festivals_0008_test" and url.host == "127.0.0.1" and not url.query
    engine = sa.create_engine(url, future=True, hide_parameters=True, connect_args={"options": "-c timezone=UTC"})
    factory = sessionmaker(engine, expire_on_commit=False, autoflush=False, future=True)
    for module in (delivery, payment_system, dashboard_service):
        monkeypatch.setattr(module, "SessionLocal", factory)
    with transfer.snapshot(sqlite_snapshot, 10) as src:
        assert transfer.run(src, engine, "import")["legacy_links"] == 10
        assert transfer.run(src, engine)["indexes"] == 19
        with pytest.raises(transfer.TransferError, match="nonempty"):
            transfer.run(src, engine, "import")
    for sql in [
        "DELETE FROM judge_payments WHERE payment_id=1",
        "DELETE FROM tournaments WHERE tournament_id=1",
        "INSERT INTO tournaments VALUES(11,'Май',CURRENT_DATE,'Новый')",
        f"INSERT INTO registration_cancellations(registration_id,user_id,tournament_id,previous_status,cancelled_at) "
        f"VALUES(5,{UID},20,'approved',CURRENT_TIMESTAMP)",
    ]:
        with pytest.raises(sa.exc.IntegrityError), engine.begin() as conn:
            conn.exec_driver_sql(sql)
    metrics = asyncio.run(dashboard_service.get_dashboard_service().get_dashboard_data())
    assert metrics["missing_tournaments"] == 10
    assert metrics["finances"]["total_paid"] == 5000.25
    assert metrics["refusals"]["season_refusals"] >= 0
    assert metrics["tournaments"]["popular_day"] != "недоступно"
    earnings = payment_system.PaymentSystem(None).get_judge_earnings(UID)
    assert earnings["monthly_earnings"][0][0] == get_today().strftime("%Y-%m")
    with factory() as db:
        tid = delivery.create_event(db, "Второй", get_today(), "test", email=False)
        db.commit()
        assert tid == 3_000_000_001
        assert delivery.create_event(db, "Второй", get_today(), "test", email=False) == tid
        db.commit()
    assert delivery._claim(("test", UID, "telegram")) is not None
    delivery._finish(("test", UID, "telegram"), "sent")
    assert delivery._claim(("test", UID, "telegram")) is None

    barrier = Barrier(2)

    def register(_):
        with factory() as db:
            barrier.wait(timeout=5)
            try:
                reg, _ = add_registration(db, UID, tid, 1)
                db.commit()
                return reg.registration_id
            except Conflict:
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert set(pool.map(register, range(2))) == {None, 3_000_000_001}
    with factory() as db:
        decide(db, 3_000_000_001, "pending", "approved", 1)
        db.commit()
        assert db.get(JudgePayment, 3_000_000_001).user_id == UID
        cancel_registration(db, UID, 3_000_000_001)
        db.commit()
        assert db.query(RegistrationCancellation).count() == 11
        assert db.get(JudgePayment, 1).created_at == datetime(2026, 2, 1, 1, 2, 3, 123456)
    destination = tmp_path / "recovery.db"
    with transfer.snapshot(sqlite_snapshot, 10) as src:
        with pytest.raises(transfer.TransferError, match="row mismatch"):
            transfer.run(src, engine)
        transfer.run(src, engine, "rollback-copy", destination)
        with pytest.raises(FileExistsError):
            transfer.run(src, engine, "rollback-copy", destination)
    with transfer.snapshot(destination, 10) as restored:
        assert len(transfer.rows(restored, "registration_cancellations")) == 11
        assert transfer.watermark(restored, "tournaments") == tid
    engine.dispose()


def test_safe_delta_and_environment_switch(sqlite_snapshot, tmp_path):
    from deploy.festivals_cutover import URL, migrated_env, snapshot
    source = b"FLAG=1\r\nDATABASE_URL=sqlite:///synthetic.db\r\nOTHER=same\n"
    changed = migrated_env(source, sqlite_snapshot)
    assert changed == b"FLAG=1\r\nDATABASE_URL=" + URL.encode() + b"\r\nOTHER=same\n"
    for invalid in (b"", source + source, source.replace(b"synthetic", b"unrelated")):
        with pytest.raises(RuntimeError):
            migrated_env(invalid, sqlite_snapshot)
    dest = tmp_path / "verified.db"
    snapshot(sqlite_snapshot, dest)
    with pytest.raises(FileExistsError):
        snapshot(sqlite_snapshot, dest)
    with transfer.snapshot(dest, 10) as checked:
        assert len(transfer.exceptions(checked)) == 10
    Path(str(sqlite_snapshot) + "-wal").touch()
    with pytest.raises(RuntimeError, match="checkpointed"):
        snapshot(sqlite_snapshot, tmp_path / "unsafe.db")
