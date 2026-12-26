"""Read-only evidence for cancellations whose tournament is no longer present.

Run with Python 3.11. Both --database and --snapshot require verified,
offline SQLite copies. This report never authorizes changes to historical rows.
"""
import argparse
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path


@contextmanager
def _reader(path):
    path = path.resolve(strict=True)
    # immutable prevents SQLite from creating sidecars but ignores unflushed WAL.
    for suffix in ("-wal", "-journal"):
        journal = Path(str(path) + suffix)
        if journal.exists() and journal.stat().st_size:
            raise ValueError("Incomplete offline snapshot")
    uri = path.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def _evidence(db, row):
    cid, rid, tid, uid, status, cancelled = row
    card = db.execute(
        "SELECT date, name, month FROM tournaments WHERE tournament_id=?", (tid,)
    ).fetchone()
    cancellation = db.execute(
        "SELECT registration_id, tournament_id, user_id, previous_status, cancelled_at "
        "FROM registration_cancellations WHERE cancellation_id=?", (cid,)
    ).fetchone()
    original = db.execute(
        "SELECT tournament_id, user_id, status FROM registrations WHERE registration_id=?", (rid,)
    ).fetchone()
    # A different status in a prior snapshot may be a valid state transition.
    # It does not prove the final state. A reused ID requires separate review.
    conflict = (
        (cancellation is not None and cancellation != (rid, tid, uid, status, cancelled))
        or (original is not None and original[:2] != (tid, uid))
        or (original is not None and cancellation is not None)
        or (card is not None and not all(card))
    )
    if conflict:
        return card, "conflict"
    if not card:
        return None, "absent"
    if cancellation:
        return card, "direct"
    if original == (tid, uid, status):
        return card, "prior_registration"
    return card, "id_only"


def review(database: Path, snapshots: list[Path]) -> dict:
    with _reader(database) as db:
        rows = db.execute(
            "SELECT c.cancellation_id, c.registration_id, c.tournament_id, c.user_id, "
            "c.previous_status, c.cancelled_at FROM registration_cancellations c "
            "LEFT JOIN tournaments t ON t.tournament_id=c.tournament_id "
            "WHERE t.tournament_id IS NULL ORDER BY c.cancellation_id"
        ).fetchall()
        fk = {rowid for _, rowid, parent, _ in db.execute(
            "PRAGMA foreign_key_check(registration_cancellations)"
        ) if parent == "tournaments"}
        if fk != {row[0] for row in rows}:
            raise ValueError("Foreign key evidence does not match the join")

    def identity(path):
        stat = path.stat()
        return stat.st_dev, stat.st_ino

    seen = {identity(database)}
    counts = {row[0]: Counter() for row in rows}
    variants = {row[2]: set() for row in rows}
    for path in snapshots:
        source = identity(path)
        if source in seen:
            continue
        seen.add(source)
        with _reader(path) as db:
            for row in rows:
                card, result = _evidence(db, row)
                if card:
                    variants[row[2]].add(card)
                counts[row[0]][result] += 1
    if len(seen) == 1:
        raise ValueError("No independent snapshot supplied")

    records, groups = [], {}
    for cid, _, tid, *_ in rows:
        c = counts[cid]
        if len(variants[tid]) > 1 or c["conflict"]:
            status = "conflict"
        else:
            status = next((s for s in ("direct", "prior_registration", "id_only") if c[s]), "missing")
        records.append({
            "cancellation_id": cid,
            "review_group": groups.setdefault(tid, len(groups) + 1),
            "status": status,
            "direct_snapshots": c["direct"],
            "prior_registration_snapshots": c["prior_registration"],
            "id_only_snapshots": c["id_only"],
            "conflicting_snapshots": c["conflict"],
            "distinct_cards": len(variants[tid]),
        })
    return {
        "snapshots": len(seen) - 1, "unresolved_links": len(rows),
        "summary": dict(Counter(r["status"] for r in records)), "records": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path, action="append", required=True)
    args = parser.parse_args()
    try:
        report = review(args.database, args.snapshot)
    except (OSError, sqlite3.Error, ValueError):
        print("Сверка не завершена. Проверьте копии, схему, WAL и доступ на чтение.", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["unresolved_links"] else 0


if __name__ == "__main__":
    sys.exit(main())
