"""Synthetic SQLite fixtures. No application import, credentials or external I/O."""
import json
import sqlite3
import sys
from contextlib import closing

import pytest

from maintenance.review_cancellations import main, review


def _fixture(path, cards=(), cancellations=(), active=()):
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE tournaments(tournament_id INTEGER PRIMARY KEY, date TEXT, name TEXT, month TEXT);
            CREATE TABLE registration_cancellations(
                cancellation_id INTEGER PRIMARY KEY, registration_id INTEGER,
                tournament_id INTEGER REFERENCES tournaments(tournament_id), user_id INTEGER,
                previous_status TEXT, cancelled_at TEXT
            );
            CREATE TABLE registrations(registration_id INTEGER PRIMARY KEY, tournament_id INTEGER,
                                       user_id INTEGER, status TEXT);
        """)
        db.executemany("INSERT INTO tournaments VALUES(?, '2026-12-01', ?, 'Декабрь')", cards)
        db.executemany("INSERT INTO registration_cancellations VALUES(?,?,?,?,?,?)", cancellations)
        db.executemany("INSERT INTO registrations VALUES(?,?,?,?)", active)
        db.commit()
    return path


def test_cancellation_evidence_is_read_only_and_minimal(tmp_path, monkeypatch, capsys):
    rows = [(i, i + 10, i + 20, 7654321, "approved", "2026-11-09") for i in range(1, 7)]
    current = _fixture(tmp_path / "live.db", [(26, "private")], rows)
    first = _fixture(tmp_path / "before.db",
                     [(i, "private") for i in (21, 22, 23, 25)], [rows[0]],
                     [(12, 22, 7654321, "approved"), (15, 25, 777, "approved")])
    earlier = _fixture(tmp_path / "older.db", [(21, "private")],
                       active=[(11, 21, 7654321, "approved")])
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    monkeypatch.setattr(sys, "argv", ["review", "--database", str(current),
                                     "--snapshot", str(first), "--snapshot", str(first),
                                     "--snapshot", str(earlier)])
    assert main() == 1
    text = capsys.readouterr().out
    assert all(value not in text for value in ("private", "7654321", "2026-", "user_id", "live.db"))
    report = json.loads(text)
    assert report["snapshots"] == 2 and report["unresolved_links"] == 5
    assert [row["status"] for row in report["records"]] == [
        "direct", "prior_registration", "id_only", "missing", "conflict"
    ]
    assert report["records"][0]["prior_registration_snapshots"] == 1
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_conflicting_card_or_reused_cancellation_prevents_automatic_choice(tmp_path):
    rows = [(1, 11, 21, 10, "approved", "time"), (2, 12, 21, 20, "approved", "time")]
    current = _fixture(tmp_path / "base.db", cancellations=rows)
    first = _fixture(tmp_path / "one.db", [(21, "A")], rows)
    other = _fixture(tmp_path / "two.db", [(21, "B")], rows)
    different_owner = _fixture(tmp_path / "bad.db", [(21, "A")],
                               [(1, 11, 21, 99, "approved", "time")])
    assert review(current, [first, other])["summary"] == {"conflict": 2}
    result = review(current, [first, different_owner])["records"]
    assert result[0]["status"] == "conflict" and result[1]["status"] == "direct"
    assert result[0]["review_group"] == result[1]["review_group"]


def test_incomplete_or_same_source_refused(tmp_path):
    current = _fixture(tmp_path / "base.db")
    snapshot = _fixture(tmp_path / "copy.db")
    assert review(current, [snapshot])["unresolved_links"] == 0
    with pytest.raises(ValueError):
        review(current, [current])
    (tmp_path / "copy.db-wal").write_bytes(b"unfinished")
    with pytest.raises(ValueError):
        review(current, [snapshot])
    with pytest.raises(FileNotFoundError):
        review(current, [tmp_path / "absent.db"])
    assert not (tmp_path / "absent.db").exists()


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_offline_wal_database_never_creates_sidecars(tmp_path, suffix):
    row = (1, 11, 21, 10, "approved", "time")
    current = _fixture(tmp_path / "current.db", cancellations=[row])
    snapshot = _fixture(tmp_path / "snapshot.db", [(21, "A")], [row])
    for path in (current, snapshot):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    assert set(before) == {current, snapshot}
    assert review(current, [snapshot])["summary"] == {"direct": 1}
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
    (tmp_path / ("current.db" + suffix)).write_bytes(b"unfinished")
    with pytest.raises(ValueError, match="Incomplete offline snapshot"):
        review(current, [snapshot])
