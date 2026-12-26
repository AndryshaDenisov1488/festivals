"""On-host DB-only switch. Run as root AFTER release backup and stopping both writers.

snapshot creates a new, non-overwriting SQLite delta and an exact copy of the
environment. activate changes only DATABASE_URL after full verification.
restore-before-write refuses a diverged PostgreSQL database or changed config.
"""
import argparse
from contextlib import closing
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile


ROOT = Path("/opt/judges_bot_v2")
SOURCE = ROOT / "bot_database.db"
ENV = ROOT / ".env"
URL = "postgresql+psycopg2://judges@/festivals?host=/var/run/postgresql&port=5432"
KEY = re.compile(rb"(?m)^[ \t]*DATABASE_URL[ \t]*=[^\r\n]*")


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def migrated_env(raw, source):
    entries = KEY.findall(raw)
    require(len(entries) == 1, "expected exactly one DATABASE_URL")
    old = entries[0].split(b"=", 1)[1].strip().strip(b"\"'").decode()
    require(old.startswith("sqlite:///") and
            (source.parent / old.removeprefix("sqlite:///")).resolve() == source.resolve(),
            "unexpected SQLite path")
    return KEY.sub(b"DATABASE_URL=" + URL.encode(), raw)


def writers_stopped():
    for unit in ("judges-api", "judges-bot"):
        state = subprocess.check_output(
            ["systemctl", "show", "-p", "ActiveState", "--value", unit], text=True
        ).strip()
        require(state == "inactive", "writer not stopped")
    paths = {str(SOURCE) + suffix for suffix in ("", "-wal", "-shm", "-journal")}
    for link in Path("/proc").glob("[0-9]*/fd/*"):
        try:
            target = os.readlink(link)
        except FileNotFoundError:
            continue
        require(target not in paths, "SQLite still has open descriptors")


def database_digest(conn):
    require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "integrity check failed")
    errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    require(len(errors) == 10 and all(row[0] == "registration_cancellations" and row[2] == "tournaments"
                                      for row in errors), "unexpected FK baseline")
    digest = hashlib.sha256()
    for line in conn.iterdump():
        digest.update(line.encode("utf-8") + b"\n")
    return digest.digest()


def frozen(source):
    # Only for a stopped and checkpointed DB. Opening the WAL database as
    # root must not create root-owned sidecars that prevent a rollback.
    require(all(not Path(str(source) + suffix).exists() for suffix in ("-wal", "-journal", "-shm")),
            "SQLite not checkpointed")
    return sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def snapshot(source, target):
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    with closing(frozen(source)) as src:
        src.execute("PRAGMA query_only=ON")
        src.execute("BEGIN")
        before = database_digest(src)
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
    # Open a second time and exercise an actual restoration, not just file existence.
    with closing(sqlite3.connect(target.resolve().as_uri() + "?mode=ro", uri=True)) as saved:
        with closing(sqlite3.connect(":memory:")) as restored:
            saved.backup(restored)
            require(database_digest(restored) == before, "restored SQLite mismatch")


def replace_env(content, uid, gid):
    with tempfile.NamedTemporaryFile(dir=ROOT, prefix=".env.", delete=False) as f:
        f.write(content)
        f.flush()
        os.fchown(f.fileno(), uid, gid)
        os.fchmod(f.fileno(), 0o600)
        os.fsync(f.fileno())
    os.replace(f.name, ENV)
    fd = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def run(action, backup):
    import pwd
    require(os.geteuid() == 0 and Path.cwd().resolve() == ROOT, "run from the project root as root")
    require(backup.is_absolute() and backup.resolve() == backup and Path("/var/backups") in backup.parents,
            "a new private /var/backups/... directory is required")
    require(SOURCE.is_file() and not SOURCE.is_symlink(), "invalid source")
    judges = pwd.getpwnam("judges")
    info = ENV.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == judges.pw_uid and
            stat.S_IMODE(info.st_mode) == 0o600, "unexpected environment permissions")
    writers_stopped()
    current = ENV.read_bytes()
    target, saved = backup / "bot_database.db", backup / "original.env"
    if action == "snapshot":
        migrated_env(current, SOURCE)
        backup.mkdir(mode=0o700)
        os.chown(backup, 0, judges.pw_gid)
        with saved.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(current)
            f.flush()
            os.fsync(f.fileno())
        require(saved.read_bytes() == current, "environment backup mismatch")
        snapshot(SOURCE, target)
        os.chown(target, 0, judges.pw_gid)
        target.chmod(0o440)
        backup.chmod(0o710)
        print("PASS SQLite restore and private configuration backup")
        return
    require(backup.stat().st_uid == 0 and stat.S_IMODE(backup.stat().st_mode) == 0o710
            and not saved.is_symlink() and not target.is_symlink(), "unsafe backup directory")
    original = saved.read_bytes()
    updated = migrated_env(original, SOURCE)
    activate = action == "activate"
    require(current == (original if activate else updated), "environment drift")
    with closing(frozen(SOURCE)) as src:
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro&immutable=1", uri=True)) as copy:
            require(database_digest(src) == database_digest(copy), "SQLite changed after snapshot")
    subprocess.run(["runuser", "-u", "judges", "--", "env", "DATABASE_URL=" + URL,
                    str(ROOT / "venv/bin/python"), "-B", "-m", "maintenance.postgres_0008",
                    "--mode", "verify", "--source", str(target)], check=True)
    writers_stopped()
    require(ENV.read_bytes() == current, "concurrent environment change")
    replacement = updated if activate else original
    replace_env(replacement, info.st_uid, info.st_gid)
    require(ENV.read_bytes() == replacement, "environment replacement failed")
    subprocess.run(["runuser", "-u", "judges", "--", "test", "-r", str(ENV)], check=True)
    print("PASS", action)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("snapshot", "activate", "restore-before-write"))
    parser.add_argument("backup", type=Path)
    args = parser.parse_args()
    try:
        run(args.action, args.backup)
    except Exception as exc:
        raise SystemExit("FAILED: " + type(exc).__name__ + " (details withheld)") from None
