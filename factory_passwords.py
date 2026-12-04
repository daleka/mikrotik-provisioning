import csv
from dataclasses import dataclass, field
from pathlib import Path
import re


_COLUMNS = ("serial_nr", "mac_first", "mac_last", "user", "password")
_MAC = re.compile(r"[0-9a-f]{12}|[0-9a-f]{2}([:-])(?:[0-9a-f]{2}\1){4}[0-9a-f]{2}", re.IGNORECASE)


class FactoryPasswordFileError(Exception):
    pass


def _mac_number(value):
    value = value.strip()
    if _MAC.fullmatch(value) is None:
        return None
    number = int(value.replace(":", "").replace("-", ""), 16)
    return number if 0 < number < 0xFFFFFFFFFFFF else None


@dataclass(frozen=True)
class FactoryCredential:
    serial: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class FactoryPasswords:
    _ranges: tuple[tuple[int, int, FactoryCredential | None], ...] = field(repr=False)

    @classmethod
    def read(cls, path: Path):
        ranges = []
        try:
            with path.open(encoding="utf-8-sig", newline="") as source:
                reader = csv.reader(source, strict=True)
                header = [name.strip().lower() for name in next(reader, [])]
                if any(header.count(name) != 1 for name in _COLUMNS):
                    raise FactoryPasswordFileError(
                        "Потрібен CSV зі стовпцями serial_nr, mac_first, mac_last, user і password."
                    )
                columns = [header.index(name) for name in _COLUMNS]
                for row in reader:
                    if not row:
                        continue
                    if len(row) != len(header):
                        raise FactoryPasswordFileError(f"У рядку {reader.line_num} CSV неправильна кількість полів.")
                    serial, first, last, user, password = (row[index] for index in columns)
                    if not first.strip() and not last.strip():
                        continue
                    start, end = _mac_number(first), _mac_number(last)
                    if start is None or end is None or start > end:
                        raise FactoryPasswordFileError(f"У рядку {reader.line_num} CSV неправильний діапазон MAC-адрес.")
                    credential = None
                    if user.strip().lower() == "admin" and serial.strip():
                        credential = FactoryCredential(serial.strip(), password)
                    ranges.append((start, end, credential))
        except FileNotFoundError:
            raise
        except OSError:
            raise FactoryPasswordFileError("Не вдалося відкрити CSV із заводськими паролями.") from None
        except (UnicodeError, csv.Error):
            raise FactoryPasswordFileError("Потрібен коректний CSV із заводськими паролями в UTF-8.") from None
        return cls(tuple(ranges))

    def for_mac(self, mac: str) -> FactoryCredential | None:
        address = _mac_number(mac)
        if address is None:
            return None
        matches = [credential for start, end, credential in self._ranges if start <= address <= end]
        return matches[0] if len(matches) == 1 else None
