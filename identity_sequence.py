from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import re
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


@dataclass(frozen=True)
class SeriesName:
    prefix: str
    number: int
    width: int

    def __post_init__(self):
        if not 0 <= self.number <= _MAX_NUMBER:
            raise IdentitySequenceError("Номер імені роутера поза доступним діапазоном.")
        if len(self.name) > 64:
            raise IdentitySequenceError("Ім’я роутера має містити щонайбільше 64 символи.")

    @property
    def name(self):
        return self.prefix + str(self.number).zfill(self.width)

    @classmethod
    def parse(cls, name):
        if len(name) > 64:
            raise IdentitySequenceError("Ім’я роутера має містити щонайбільше 64 символи.")
        suffix = re.search(r"[0-9]+\Z", name)
        if suffix is None or not name.isprintable():
            raise IdentitySequenceError("Введіть ім’я з числом у кінці, наприклад S-10945.")
        return cls(name[:suffix.start()], int(suffix[0]), len(suffix[0]))

    def next(self):
        return SeriesName(self.prefix, self.number + 1, self.width)


def _existing_name(database, prefix, router_id):
    row = database.execute(
        "SELECT name FROM assignments WHERE prefix = ? AND router_id = ?", (prefix, router_id),
    ).fetchone()
    return row[0] if row is not None else None


def _check_exact_identity(database, identity, router_id, existing):
    if existing is not None and existing != identity.name:
        raise IdentitySequenceError(f"За цим роутером у серії вже закріплено ім’я {existing}.")
    if database.execute(
        "SELECT 1 FROM assignments WHERE prefix = ? AND number = ? AND router_id <> ?",
        (identity.prefix, identity.number, router_id),
    ).fetchone():
        raise IdentitySequenceError(f"Номер {identity.name} уже закріплено за іншим роутером.")


def check_exact_identity(path, identity, router_id):
    try:
        with closing(sqlite3.connect(path, timeout=100)) as database:
            database.execute(_CREATE_ASSIGNMENTS)
            existing = _existing_name(database, identity.prefix, router_id)
            _check_exact_identity(database, identity, router_id, existing)
    except sqlite3.Error as exc:
        raise IdentitySequenceError(f"Не вдалося перевірити нумерацію роутерів у файлі {path}. {exc}") from exc


@contextmanager
def allocate_identity(path: Path, prefix: str, seed: int, width: int, router_id: str, *, exact=False):
    """Reserve an identity, committing only when configuration staging succeeds."""
    if not 0 <= seed <= _MAX_NUMBER:
        raise IdentitySequenceError("Початковий номер імені роутера поза доступним діапазоном.")
    try:
        with closing(sqlite3.connect(path, timeout=100)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute(_CREATE_ASSIGNMENTS)
            existing = _existing_name(database, prefix, router_id)
            if exact:
                _check_exact_identity(database, SeriesName(prefix, seed, width), router_id, existing)
            if existing is not None:
                yield existing
                return

            number = seed
            if not exact:
                highest, = database.execute(
                    "SELECT MAX(number) FROM assignments WHERE prefix = ?", (prefix,),
                ).fetchone()
                if highest is not None:
                    number = max(seed, highest + 1)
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
