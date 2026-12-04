from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3


_MAX_NUMBER = 2**63 - 1
_CREATE_ASSIGNMENTS = """
    CREATE TABLE IF NOT EXISTS assignments (
        prefix TEXT NOT NULL,
        router_id TEXT NOT NULL,
        number INTEGER NOT NULL,
        name TEXT NOT NULL,
        PRIMARY KEY (prefix, router_id),
        UNIQUE (prefix, number)
    )
"""


class IdentitySequenceError(Exception):
    pass


@contextmanager
def allocate_identity(path: Path, prefix: str, seed: int, width: int, router_id: str):
    """Reserve an identity, committing only when configuration staging succeeds."""
    if not 0 <= seed <= _MAX_NUMBER:
        raise IdentitySequenceError("Початковий номер імені роутера поза доступним діапазоном.")
    try:
        with closing(sqlite3.connect(path, timeout=100)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute(_CREATE_ASSIGNMENTS)
            existing = database.execute(
                "SELECT name FROM assignments WHERE prefix = ? AND router_id = ?",
                (prefix, router_id),
            ).fetchone()
            if existing is not None:
                yield existing[0]
                return

            highest, = database.execute(
                "SELECT MAX(number) FROM assignments WHERE prefix = ?", (prefix,),
            ).fetchone()
            number = seed if highest is None else max(seed, highest + 1)
            if number > _MAX_NUMBER:
                raise IdentitySequenceError("Закінчилися номери для цієї серії імен роутерів.")
            name = prefix + str(number).zfill(width)
            database.execute(
                "INSERT INTO assignments (prefix, router_id, number, name) VALUES (?, ?, ?, ?)",
                (prefix, router_id, number, name),
            )
            yield name
    except sqlite3.Error as exc:
        raise IdentitySequenceError(f"Не вдалося зберегти нумерацію роутерів у файлі {path}. {exc}") from exc
