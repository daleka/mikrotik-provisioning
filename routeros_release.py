import http.client
from pathlib import Path
import re
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


STABLE_FEED = "https://upgrade.mikrotik.com/routeros/NEWESTa7.stable"
PACKAGE_SERVER = "https://download.mikrotik.com/routeros"
_VENDOR_HOSTS = {"upgrade.mikrotik.com", "download.mikrotik.com"}
_STABLE_VERSION = r"7\.[0-9]{1,3}(?:\.[0-9]{1,3})?"
_VERSION = re.compile(
    r"([0-9]{1,3})\.([0-9]{1,3})(?:\.([0-9]{1,3}))?(?:(alpha|beta|rc)([0-9]{1,4}))?"
    r"(?: \((?:stable|long-term|testing|development)\))?"
)
_VERSION_STAGES = {"alpha": 0, "beta": 1, "rc": 2, None: 3}
_SUFFIXED_ARCHITECTURES = {"arm", "arm64", "mipsbe", "mmips", "ppc", "smips", "tile"}
_UNSUFFIXED_ARCHITECTURES = {"x86", "x86_64", "x86-64", "amd64", "chr"}
_PACKAGE_MAGIC = b"\x1e\xf1\xd0\xba"
_MAX_PACKAGE_BYTES = 128 * 1024 * 1024


class ReleaseError(Exception):
    pass


class _VendorRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc not in _VENDOR_HOSTS:
            raise ReleaseError("Сервер MikroTik повернув неприпустиме перенаправлення.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = build_opener(_VendorRedirect())


def version_key(version):
    """Compare RouterOS releases by their numeric version, then alpha/beta/rc/stable."""
    match = _VERSION.fullmatch(version.strip())
    if match is None:
        raise ReleaseError(f"Не вдалося визначити версію RouterOS — {version[:60]!r}.")
    major, minor, patch, stage, revision = match.groups()
    return int(major), int(minor), int(patch or 0), _VERSION_STAGES[stage], int(revision or 0)


def stable_release():
    try:
        with _OPENER.open(STABLE_FEED, timeout=15) as response:
            if response.status != 200:
                raise ReleaseError("MikroTik повернула неповну відповідь про версію RouterOS.")
            manifest = response.read(129).decode("ascii")
    except (OSError, http.client.HTTPException, UnicodeError) as exc:
        raise ReleaseError(f"Не вдалося отримати версію stable з сервера MikroTik. {exc}") from exc
    match = re.fullmatch(rf"({_STABLE_VERSION}) [0-9]{{1,12}}\r?\n?", manifest)
    if match is None:
        raise ReleaseError("MikroTik повернула неочікуваний формат версії RouterOS stable.")
    return match[1]


def _download_package(url, path):
    deadline = time.monotonic() + 180
    try:
        with _OPENER.open(url, timeout=20) as response:
            if response.status != 200:
                raise ReleaseError(f"Сервер MikroTik повернув неповний пакет {path.name}.")
            header = response.read(8)
            size = int.from_bytes(header[4:], "little") + 8
            if len(header) != 8 or header[:4] != _PACKAGE_MAGIC or not 8 < size <= _MAX_PACKAGE_BYTES:
                raise ReleaseError(f"Сервер MikroTik повернув некоректний пакет {path.name}.")
            with path.open("xb") as destination:
                destination.write(header)
                received = len(header)
                while True:
                    if time.monotonic() >= deadline:
                        raise ReleaseError(f"Сплив час завантаження пакета {path.name}.")
                    data = response.read(min(128 * 1024, size - received + 1))
                    if not data:
                        break
                    received += len(data)
                    if received > size:
                        raise ReleaseError(f"Розмір пакета {path.name} не збігається із заголовком.")
                    destination.write(data)
                if received != size:
                    raise ReleaseError(f"Сервер MikroTik повернув неповний пакет {path.name}.")
    except (OSError, http.client.HTTPException) as exc:
        raise ReleaseError(f"Не вдалося завантажити пакет {path.name} з сервера MikroTik. {exc}") from exc


def download_packages(version, architecture, package_names, directory):
    """Download RouterOS and each installed extra into the caller's temporary directory."""
    if re.fullmatch(_STABLE_VERSION, version) is None:
        raise ReleaseError("Пакети можна завантажити лише для стабільної версії RouterOS 7.")
    architecture = architecture.strip().lower()
    if architecture in _SUFFIXED_ARCHITECTURES:
        suffix = f"-{architecture}"
    elif architecture in _UNSUFFIXED_ARCHITECTURES:
        suffix = ""
    else:
        raise ReleaseError(f"Завантаження пакетів MikroTik для архітектури {architecture!r} не підтримується.")

    packages = tuple(dict.fromkeys(("routeros", *package_names)))
    if len(packages) > 32 or any(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None for name in packages):
        raise ReleaseError("Роутер повернув неочікуваний список пакетів RouterOS.")

    paths = tuple(Path(directory) / f"{name}-{version}{suffix}.npk" for name in packages)
    for path in paths:
        _download_package(f"{PACKAGE_SERVER}/{version}/{path.name}", path)
    return paths
