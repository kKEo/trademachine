"""Write a consistent copy of a tradesignals database to stdout, even while the engine is writing to it.

    python3 db-snapshot.py PATH > copy.db       # used by `make vm-backup`, over SSH
    python3 db-snapshot.py --check copy.db      # is this a complete, undamaged database?

Standard library only: it runs on the VM's own Python, without tradesignals installed.
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


def snapshot(db: Path) -> None:
    # Next to the database: that disk has room for a copy, /tmp may be memory.
    with tempfile.NamedTemporaryFile(dir=db.parent, prefix=".snapshot-", suffix=".db") as tmp:
        source = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True, timeout=30)
        copy = sqlite3.connect(tmp.name)
        try:
            source.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")  # one self-contained file, no -wal beside it
        finally:
            copy.close()
            source.close()
        with open(tmp.name, "rb") as f:
            shutil.copyfileobj(f, sys.stdout.buffer)


def check(db: Path) -> None:
    con = sqlite3.connect(f"{db.absolute().as_uri()}?mode=ro", uri=True)
    try:
        result = con.execute("PRAGMA integrity_check").fetchone()[0]
        con.execute("SELECT count(*) FROM runs")  # an empty file is a valid, but useless, database
    finally:
        con.close()
    if result != "ok":
        raise sqlite3.DatabaseError(result)


def main() -> None:
    args = sys.argv[1:]
    checking = args[:1] == ["--check"]
    if len(args) != (2 if checking else 1):
        raise SystemExit(__doc__)
    path = Path(args[-1])
    try:
        check(path) if checking else snapshot(path)
    except (OSError, sqlite3.Error) as e:
        raise SystemExit(f"check that {path} exists and is a tradesignals database\n  Detail: {e}") from e


if __name__ == "__main__":
    main()
