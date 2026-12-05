import argparse
from array import array
import base64
from contextlib import ExitStack
from functools import cache
import hashlib
import io
from ipaddress import IPv4Address, IPv4Network
import json
import logging
from math import sin, tau
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
import time
import uuid
import wave

import paramiko
from paramiko.auth_strategy import AuthStrategy

from console_output import ACTION_COLOR, STAGE_COLOR, SUCCESS_COLOR, ConsoleFormatter, print_action
from factory_passwords import FactoryPasswordFileError, FactoryPasswords
from identity_sequence import IdentitySequenceError, SeriesName, allocate_identity, check_exact_identity
from routeros_config import IdentityConfigError, numbered_identity, override_identity_name, static_ipv4_addresses
from routeros_release import ReleaseError, download_packages, stable_release, version_key
from windows_lan import (
    FACTORY_HOST,
    LanNotReady,
    LanSetupError,
    factory_peer_mac,
    find_adapter,
    is_elevated,
    refresh_temporary_address,
    relaunch_elevated,
    temporary_address,
)


LOG = logging.getLogger("mikrotik")
MODE = "[/system/device-mode/get mode]"
UPTIME = "([:tonsec [/system/resource/get uptime]] / 1000000000)"
VALUE = "MIKROTIK_VALUE="
ACK = "MIKROTIK_ACCEPTED"
ACTIVATION_SECONDS = 300
POLL_SECONDS = 3
NETWORK_RETRY_SECONDS = 15
LEASE_REFRESH_SECONDS = 15 * 60
SEQUENCE_FILE = "router-sequence.sqlite3"
FACTORY_PASSWORD_FILE = "factory-passwords.csv"
DEFAULT_LOG_FILE = "mikrotik-provision.log"
FIRST_NAME_PROMPT = "Початкова назва роутера > "
FACTORY_PASSWORD_PROMPT = "Заводський пароль > "
NEXT_ROUTER_PROMPT = "Під’єднайте наступний роутер і натисніть Enter. > "
ACTION_LOG = {"console_color": ACTION_COLOR}


class ProvisionError(Exception):
    pass


class ImportFailed(ProvisionError):
    pass


class RouterWaitTimeout(ProvisionError):
    pass


class RouterPasswordRejected(ProvisionError):
    pass


class FactoryPasswordUnavailable(ProvisionError):
    pass


class FactoryPasswordAuth(AuthStrategy):
    def __init__(self, passwords, adapter):
        super().__init__(ssh_config=None)
        self.passwords = passwords
        self.adapter = adapter
        self.credential = None

    def authenticate(self, transport):
        # The SSH host-key check has passed, and the TCP connection populated the neighbor cache.
        try:
            mac = factory_peer_mac(self.adapter)
        except LanSetupError:
            mac = None
        if not mac:
            raise FactoryPasswordUnavailable("Windows не визначила MAC-адресу роутера.")
        self.credential = self.passwords.for_mac(mac)
        if self.credential is None:
            raise FactoryPasswordUnavailable("У CSV немає однозначного збігу для цього роутера.")
        transport.auth_password("admin", self.credential.password)
        if not transport.is_authenticated():
            raise paramiko.AuthenticationException("SSH потребує додаткового способу входу.")


class DesktopArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise ProvisionError(message)


class HostKeyMismatch(ProvisionError):
    def __init__(self, hostname, expected, actual):
        self.actual = actual
        super().__init__(
            f"Ключ SSH {hostname} не збігається. Очікувався {expected}, отримано {actual}."
        )


class HostKey(paramiko.MissingHostKeyPolicy):
    def __init__(self, expected, completed_key):
        self.expected = expected
        self.completed_key = completed_key
        self.fingerprint = None

    def missing_host_key(self, client, hostname, key):
        digest = hashlib.sha256(key.asbytes()).digest()
        self.fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if self.fingerprint == self.completed_key or (self.expected and self.expected != self.fingerprint):
            raise HostKeyMismatch(hostname, self.expected, self.fingerprint)


def connect(address, password, expected_key, *, source_address=None, completed_key=None):
    host, port = address
    client = paramiko.SSHClient()
    key = HostKey(expected_key, completed_key)
    client.set_missing_host_key_policy(key)
    connection = None
    try:
        if source_address:
            connection = socket.create_connection(address, timeout=5, source_address=(source_address, 0))
        if isinstance(password, FactoryPasswordAuth):
            authentication = {"auth_strategy": password}
        else:
            authentication = {"username": "admin", "password": password, "look_for_keys": False, "allow_agent": False}
        client.connect(
            host, port=port,
            timeout=5, banner_timeout=5, auth_timeout=5, channel_timeout=10,
            sock=connection, **authentication,
        )
    except Exception:
        client.close()
        if connection is not None:
            connection.close()
        raise
    return client, key.fingerprint


def ros_string(value):
    escaped = []
    for char in value:
        if char in '\\"$':
            escaped.append("\\" + char)
        elif not 32 <= ord(char) <= 126:
            escaped.extend(f"\\{byte:02X}" for byte in char.encode("utf-8"))
        else:
            escaped.append(char)
    return '"' + "".join(escaped) + '"'


def read_available(channel):
    stdout = channel.recv(32768) if channel.recv_ready() else b""
    stderr = channel.recv_stderr(32768) if channel.recv_stderr_ready() else b""
    return stdout, stderr


def command(client, source, action, timeout=20):
    # Drain both SSH streams. Keep only the tail because dry-run can echo the whole RSC.
    output = bytearray()
    deadline = time.monotonic() + timeout
    with client.get_transport().open_session(timeout=10) as channel:
        channel.settimeout(10)
        channel.exec_command(source)
        while time.monotonic() < deadline:
            stdout, stderr = read_available(channel)
            if stdout or stderr:
                output.extend(stdout + stderr)
                del output[:-16384]
                continue
            if channel.exit_status_ready():
                if not output and channel.recv_exit_status() == -1:
                    raise EOFError("З’єднання SSH перервалося.")
                break
            time.sleep(0.05)
        else:
            raise ProvisionError(f"Сплив час виконання. Етап — {action}.")
    return output.decode("utf-8", errors="replace")


def checked(client, source, action, timeout=20):
    output = command(client, f':onerror e in={{ {source}; :put "{ACK}"; }} do={{ :put "MIKROTIK_REJECTED"; }}',
                     action, timeout)
    if ACK not in output.splitlines():
        # RouterOS error output could include the password or a line from the RSC.
        raise ProvisionError(f"RouterOS не підтвердив операцію. Етап — {action}.")


def query(client, expression, action):
    output = command(client, f':put ("{VALUE}" . ({expression}))', action)
    for line in output.splitlines():
        if line.startswith(VALUE):
            return line[len(VALUE):]
    raise ProvisionError(f"RouterOS не повернув дані. Етап — {action}.")


def uptime(client):
    return int(query(client, UPTIME, "час роботи RouterOS"))


@cache
def operator_chime():
    sample_rate = 24000
    fade_samples = sample_rate * 10 // 1000
    samples = array("h")
    for frequency, milliseconds in ((784, 230), (1175, 320)):
        if samples:
            samples.extend([0] * (sample_rate * 65 // 1000))
        frame_count = sample_rate * milliseconds // 1000
        radians_per_frame = tau * frequency / sample_rate
        for frame in range(frame_count):
            gain = min(frame, frame_count - frame - 1, fade_samples) / fade_samples
            phase = radians_per_frame * frame
            tone = 0.86 * sin(phase) + 0.14 * sin(2 * phase)
            samples.append(round(30000 * gain * tone))

    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(samples)
    return buffer.getvalue()


def signal_operator():
    if sys.platform != "win32":
        return
    try:
        import winsound
    except ImportError:
        return

    try:
        winsound.PlaySound(operator_chime(), winsound.SND_MEMORY | winsound.SND_NODEFAULT)
    except (OSError, RuntimeError):
        try:
            winsound.Beep(1100, 350)
        except (OSError, RuntimeError):
            # Keep prompts usable if audio is unavailable.
            pass


def read_operator_input(prompt):
    signal_operator()
    print_action(prompt, end="")
    return input()


def log_stage(number, message, *args):
    LOG.info(f"[{number}/8] {message}", *args, extra={"console_color": STAGE_COLOR})


def wait_for_lan(prepare):
    reported = set()
    while True:
        try:
            return prepare()
        except LanNotReady as exc:
            message = str(exc)
            if message not in reported:
                LOG.info("%s Зупинити пошук можна через Ctrl+C.", message,
                         extra=ACTION_LOG if exc.needs_action else None)
                reported.add(message)
                if exc.needs_action:
                    signal_operator()
            time.sleep(POLL_SECONDS)


def keep_temporary_address(adapter, address):
    last_refresh = time.monotonic()
    address_error = None

    def keep_alive(source_address, reconnecting=False):
        nonlocal last_refresh, address_error
        if source_address != address:
            return None
        interval = NETWORK_RETRY_SECONDS if reconnecting or address_error is not None else LEASE_REFRESH_SECONDS
        if time.monotonic() - last_refresh < interval:
            return address_error
        try:
            refresh_temporary_address(adapter, address)
        except LanSetupError as exc:
            address_error = str(exc)
        else:
            address_error = None
        last_refresh = time.monotonic()
        return address_error

    return keep_alive


def prepare_windows_lan(args, source, cleanup):
    adapter = find_adapter()
    peers = import_peers(args, source, adapter)
    if not adapter.needs_factory_address:
        return peers, None, None, adapter
    if not is_elevated():
        LOG.info("Підтвердьте запит Windows, щоб додати тимчасову IP-адресу для MikroTik.", extra=ACTION_LOG)
        signal_operator()
        relaunch_elevated()
        return None
    reserved = tuple(host for (host, _), _ in peers)
    address = cleanup.enter_context(temporary_address(adapter, reserved))
    return peers, address, keep_temporary_address(adapter, address), adapter


def wait_for_router(address, password, key, seconds, action, ready=None, *, previous_key=None, auth_hint=None,
                    source_address=None, keep_network=None, report_reconnect=False, completed_key=None):
    return wait_for_peers(
        ((address, source_address),), password, key, seconds, action, ready,
        previous_key=previous_key, auth_hint=auth_hint, keep_network=keep_network, report_reconnect=report_reconnect,
        completed_key=completed_key,
    )


def wait_for_peers(peers, password, key, seconds, action, ready, *, previous_key=None, auth_hint=None,
                   keep_network=None, report_reconnect=False, completed_key=None):
    deadline = float("inf") if seconds is None else time.monotonic() + seconds
    last_status = {}
    disconnected = set()
    reported_outage = False
    reported_return = False
    reported_completed = False
    multiple = len(peers) > 1
    while time.monotonic() < deadline:
        for address, source_address in peers:
            if time.monotonic() >= deadline:
                break
            network_error = keep_network(source_address, address in disconnected) if keep_network is not None else None
            if network_error is not None:
                last_status[address] = f"Windows очікує відновлення тимчасової IPv4-адреси. {network_error}"
                disconnected.add(address)
                continue
            candidate = None
            try:
                candidate, fingerprint = connect(
                    address, password, key, source_address=source_address, completed_key=completed_key,
                )
                disconnected.discard(address)
                if reported_outage and not reported_return:
                    LOG.info("Роутер знову відповідає через SSH.")
                    reported_return = True
                if ready is None or ready(candidate):
                    result, candidate = candidate, None
                    return result, fingerprint
                status = "SSH доступний, етап триває"
            except HostKeyMismatch as exc:
                if exc.actual == completed_key:
                    status = "Попередній роутер ще підключений"
                    if not reported_completed:
                        LOG.info("%s. Очікуємо наступний.", status, extra=ACTION_LOG)
                        reported_completed = True
                        signal_operator()
                else:
                    if exc.actual != previous_key and not multiple:
                        raise
                    status = "SSH ще показує ключ до скидання" if exc.actual == previous_key else "Ключ SSH не збігається"
            except paramiko.BadAuthenticationType as exc:
                status = f"SSH на {address[0]}:{address[1]} не дозволяє вхід за паролем."
                if not multiple:
                    raise ProvisionError(status) from exc
            except paramiko.AuthenticationException as exc:
                status = auth_hint or f"Роутер відхилив новий пароль на {address[0]}:{address[1]}."
                if not multiple:
                    raise RouterPasswordRejected(status) from exc
            except (OSError, EOFError, paramiko.SSHException) as exc:
                error_code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
                reason = type(exc).__name__ if error_code is None else f"{type(exc).__name__}, код {error_code}"
                status = f"SSH поки недоступний ({reason})"
                disconnected.add(address)
            except ImportFailed:
                raise
            except ProvisionError:
                if not multiple:
                    raise
                status = "Не вдалося прочитати мітку імпорту за цією адресою"
            finally:
                if candidate is not None:
                    candidate.close()
            last_status[address] = status
        if report_reconnect and not reported_outage and all(address in disconnected for address, _ in peers):
            LOG.info("Чекаємо, поки роутер знову відповість через SSH.")
            reported_outage = True
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_SECONDS, remaining))
    details = " ".join(f"{host}:{port} — {status.rstrip('.')}." for (host, port), status in last_status.items())
    raise RouterWaitTimeout(f"Сплив час очікування. Етап — {action}. {details}".strip())


def request_advanced(channel):
    channel.settimeout(10)
    channel.exec_command("/system/device-mode/update mode=advanced activation-timeout=5m")
    output = bytearray()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        stdout, stderr = read_available(channel)
        output.extend(stdout + stderr)
        notice = output.decode("utf-8", errors="replace").lower()
        if "too many" in notice or "cancel" in notice:
            raise ProvisionError(f"RouterOS відхилив запит зміни режиму. {notice.strip()}")
        if ("power" in notice or "button" in notice) and re.search(r"activat|confirm", notice):
            LOG.info("ВАША ДІЯ. Повністю вимкніть живлення роутера. Коли індикатор живлення згасне, зачекайте 3 секунди "
                     "й увімкніть роутер знову. Зробіть це протягом 5 хвилин.", extra=ACTION_LOG)
            signal_operator()
            return
        if channel.exit_status_ready() and not (stdout or stderr):
            break
        time.sleep(0.05)
    raise ProvisionError("RouterOS не підтвердив, що очікує фізичне підтвердження зміни режиму.")


def reboot_to_advanced(client, address, password, key, mode, boot_wait, *, source_address=None, keep_network=None):
    before_uptime = uptime(client)
    before_time = time.monotonic()

    def restarted(candidate):
        expected_uptime = before_uptime + time.monotonic() - before_time
        return uptime(candidate) < expected_uptime - 3

    if mode == "advanced":
        checked(client, ":execute { :delay 2s; /system/reboot; }", "перезавантаження")
        return wait_for_router(
            address, password, key, boot_wait, "перезавантаження", restarted, source_address=source_address,
            keep_network=keep_network, report_reconnect=True,
        )

    with client.get_transport().open_session(timeout=10) as channel:
        request_advanced(channel)
        activation_deadline = time.monotonic() + ACTIVATION_SECONDS + POLL_SECONDS

        def confirmed(candidate):
            current_mode = query(candidate, MODE, "перевірка режиму")
            if current_mode == "advanced":
                return True
            if restarted(candidate):
                raise ProvisionError(
                    f"Роутер перезавантажився, але залишився в режимі {current_mode}. "
                    "Запустіть програму знову з паролем, який вона вже встановила. "
                    "Після підказки вимкніть усі джерела живлення роутера."
                )
            if time.monotonic() >= activation_deadline:
                raise ProvisionError(
                    f"Минуло 5 хвилин. Після запиту роутер не перезавантажився, режим — {current_mode}. "
                    "Запустіть програму знову з паролем, який вона вже встановила. "
                    "Після підказки вимкніть усі джерела живлення роутера."
                )
            return False

        return wait_for_router(
            address, password, key, ACTIVATION_SECONDS + boot_wait,
            "підтвердження та перезавантаження в режимі advanced", confirmed, source_address=source_address,
            keep_network=keep_network, report_reconnect=True,
        )


def installed_package_names(client, version):
    marker = "MIKROTIK_PACKAGE="
    output = command(
        client,
        f':foreach package in=[/system/package/find where version={ros_string(version)}] do={{ '
        f':put ("{marker}" . [/system/package/get $package name]); }}',
        "перевірка встановлених пакетів RouterOS",
    )
    names = tuple(line.removeprefix(marker) for line in output.splitlines() if line.startswith(marker))
    if "routeros" not in names:
        raise ProvisionError(f"RouterOS не повернув список пакетів встановленої версії {version}.")
    return names


def upload_upgrade_and_reboot(client, packages):
    prefix = f"update-{uuid.uuid4().hex[:12]}"
    with client.open_sftp() as sftp:
        sftp.get_channel().settimeout(40)
        pending = [name for name in sftp.listdir(".") if name.lower().endswith(".npk")]
        if pending:
            raise ProvisionError(f"У Files вже є пакети для перезавантаження ({', '.join(pending)}). Перевірте їх перед оновленням.")
        owned = set()
        try:
            staged = []
            for package in packages:
                partial = f"{prefix}-{package.name}.part"
                owned.add(partial)
                sftp.put(str(package), partial, confirm=True)
                staged.append((partial, package.name))
            for partial, name in staged:
                sftp.rename(partial, name)
                owned.remove(partial)
                owned.add(name)
            checked(client, ":execute { :delay 2s; /system/reboot; }", "перезавантаження для оновлення RouterOS")
        except (KeyboardInterrupt, ProvisionError, OSError, EOFError, paramiko.SSHException):
            for name in owned:
                try:
                    sftp.remove(name)
                except FileNotFoundError:
                    pass
                except (OSError, EOFError, paramiko.SSHException):
                    LOG.warning("Перевірте тимчасовий пакет %s у Files.", name)
            raise


def update_routeros(client, address, password, key, current, boot_wait, *, source_address=None, keep_network=None):
    target = stable_release()
    if version_key(current) >= version_key(target):
        LOG.info("RouterOS %s уже актуальна.", current)
        return client

    architecture = query(client, "[/system/resource/get architecture-name]", "архітектура RouterOS")
    names = installed_package_names(client, current.split()[0])
    LOG.info("Оновлюємо RouterOS %s → %s. Залиште живлення та кабель підключеними.", current.split()[0], target)
    with TemporaryDirectory(prefix="mikrotik-update-") as folder:
        packages = download_packages(target, architecture, names, Path(folder))
        before_uptime = uptime(client)
        before_time = time.monotonic()
        upload_upgrade_and_reboot(client, packages)

    def upgraded(candidate):
        version = query(candidate, "[/system/resource/get version]", "версія RouterOS після оновлення")
        if version_key(version) == version_key(target):
            return True
        if uptime(candidate) < before_uptime + time.monotonic() - before_time - 3:
            raise ProvisionError(
                f"Після перезавантаження RouterOS має версію {version}. Очікувалась {target}. Перегляньте Log у WinBox."
            )
        return False

    updated, _ = wait_for_router(
        address, password, key, boot_wait, "оновлення RouterOS", upgraded, source_address=source_address,
        keep_network=keep_network, report_reconnect=True,
    )
    try:
        confirmed = installed_package_names(updated, target)
        missing = [name for name in names if name not in confirmed]
        if missing:
            raise ProvisionError(f"Після оновлення RouterOS бракує пакетів {', '.join(missing)}.")
    except BaseException:
        updated.close()
        raise
    LOG.info("Оновлено до RouterOS %s.", target)
    return updated


def stage_config(client, config, token, startup_delay):
    header = f':delay {startup_delay}s\n:log info "provision-{token}-started"\n'
    footer = f'\n\n:log info "provision-{token}-ok"\n'
    content = header.encode("ascii") + config + footer.encode("ascii")
    with client.open_sftp() as sftp:
        sftp.get_channel().settimeout(30)
        directory = "flash/" if "flash" in sftp.listdir(".") else ""
        config_path = f"{directory}provision-{token}.rsc"
        try:
            sftp.putfo(io.BytesIO(content), config_path, file_size=len(content), confirm=True)
            with sftp.open(config_path, "rb") as uploaded:
                if uploaded.read() != content:
                    raise ProvisionError(f"Не збігаються дані після передачі {config_path}.")
            checked(client, f"/import file-name={ros_string(config_path)} verbose=yes dry-run",
                    "перевірка синтаксису .rsc", timeout=90)
        except (ProvisionError, OSError, EOFError, paramiko.SSHException):
            try:
                sftp.remove(config_path)
            except FileNotFoundError:
                pass
            except (OSError, EOFError, paramiko.SSHException):
                LOG.warning("Перевірте тимчасовий файл у RouterOS. %s", config_path)
            raise
    return config_path


def router_sequence_key(client, *, expected_serial=None):
    for menu in ("routerboard", "license"):
        output = command(client, f"/system/{menu}/print", "визначення ідентифікатора роутера")
        match = re.search(
            r'(?m)^[ \t]*(serial-number|software-id|system-id):[ \t]*"?([A-Za-z0-9_+/=-]+)"?[ \t\r]*$',
            output,
        )
        if menu == "routerboard" and expected_serial is not None:
            if not match or match[1] != "serial-number" or match[2].casefold() != expected_serial.casefold():
                raise FactoryPasswordUnavailable("Серійний номер роутера не збігається із записом у CSV.")
        if match:
            return hashlib.sha256(f"{match[1]}:{match[2]}".encode("ascii")).hexdigest()
    raise ProvisionError("Не вдалося визначити серійний номер або ідентифікатор RouterOS для нумерації.")


def remove_staged_config(client, config_path):
    try:
        with client.open_sftp() as sftp:
            sftp.get_channel().settimeout(20)
            sftp.remove(config_path)
    except FileNotFoundError:
        pass
    except (OSError, EOFError, paramiko.SSHException) as exc:
        LOG.warning("Тимчасовий файл потребує очищення в RouterOS. %s (%s)", config_path, type(exc).__name__)


def stage_numbered_config(client, source, identity, sequence_file, token, startup_delay, *, exact=False, router_id=None):
    if router_id is None:
        router_id = router_sequence_key(client)
    config_path = None
    try:
        with allocate_identity(
            sequence_file, identity.prefix, identity.number, identity.width, router_id, exact=exact,
        ) as name:
            config = override_identity_name(source, ros_string(name)) if exact else identity.replace(source, name)
            config_path = stage_config(client, config.encode("utf-8"), token, startup_delay)
    except IdentitySequenceError:
        if config_path is not None:
            remove_staged_config(client, config_path)
        raise
    return config_path, name


def import_ready(client, token):
    expression = (
        f'([:len [/log/find where message="provision-{token}-ok"]] . "," . '
        f'[:len [/log/find where message="provision-{token}-started"]] . "," . '
        '[:len [/log/find where message~"error while running run-after-reset script"]])'
    )
    done, started, errors = map(int, query(client, expression, "результат імпорту").split(","))
    if not done and started and errors:
        raise ImportFailed(f"Імпорт .rsc перервався. Перегляньте Log у RouterOS після мітки provision-{token}-started.")
    return done > 0


def verify_scripts(client, required_names):
    output = command(
        client,
        f':foreach provisionId in=[/system/script/find] do={{ :put ("{VALUE}" . '
        '[:convert [/system/script/get $provisionId name] from=raw to=hex]); }',
        "визначення назв скриптів",
    )
    names = [bytes.fromhex(line[len(VALUE):]).decode("utf-8") for line in output.splitlines() if line.startswith(VALUE)]
    if required_names:
        missing = [name for name in required_names if name not in names]
        if missing:
            raise ProvisionError(f"У System > Scripts бракує скриптів {', '.join(missing)}.")
        return required_names
    if len(names) != 2:
        raise ProvisionError(
            f"У System > Scripts знайдено {len(names)} скриптів. "
            "Для автоматичного визначення потрібно рівно два. Інакше вкажіть дві назви в полі scripts у settings.json."
        )
    return names


def factory_subnet(host):
    try:
        return IPv4Address(host) in IPv4Network(f"{FACTORY_HOST}/24", strict=False)
    except ValueError:
        return False


def import_peers(args, source, adapter=None):
    port = args.after_port or args.port
    if args.after_host:
        return (((args.after_host, port), None),)

    entries = static_ipv4_addresses(source)
    if not entries:
        return (((args.host, port), None),)

    hosts = tuple(dict.fromkeys(str(entry.ip) for entry in entries))
    if adapter is None:
        if len(hosts) != 1:
            raise ProvisionError(f"У .rsc знайдено кілька IPv4-адрес ({', '.join(hosts)}). Укажіть адресу LAN у параметрі after_host.")
        return (((hosts[0], port), None),)

    direct = {}
    factory = []
    own_addresses = {address.ip for address in adapter.addresses}
    for entry in entries:
        if entry.ip in own_addresses:
            continue
        host = str(entry.ip)
        local = max(
            (address for address in adapter.addresses if entry.ip in address.network
             and (entry.network.prefixlen == 32 or address.ip in entry.network)),
            key=lambda address: address.network.prefixlen,
            default=None,
        )
        if local is not None:
            direct[host] = str(local.ip)
        elif adapter.needs_factory_address and factory_subnet(host):
            factory.append(host)
    for host in factory:
        direct.setdefault(host, None)
    if not direct:
        raise ProvisionError(
            f"На Ethernet-адаптері {adapter.name} немає придатної IP-адреси для підключення після імпорту. "
            f"У .rsc знайдено {', '.join(hosts)}. Перевірте підмережу ПК та адресу LAN роутера в after_host."
        )
    return tuple(((host, port), bind_address) for host, bind_address in direct.items())


def provision(args, config, current_password, new_password, *, peers=None, source_address=None, keep_network=None,
              completed_key=None, requested_identity=None, factory_auth=None):
    initial = (args.host, args.port)
    source = config.decode("utf-8")
    identity = requested_identity or numbered_identity(source)
    sequence_file = (args.settings or args.config).absolute().with_name(SEQUENCE_FILE)
    if peers is None:
        peers = import_peers(args, source)
    peers = tuple((address, bind or (source_address if factory_subnet(address[0]) else None)) for address, bind in peers)
    post_import = ", ".join(f"{host}:{port}" for (host, port), _ in peers)
    if not new_password:
        raise ProvisionError("MIKROTIK_NEW_PASSWORD має містити новий пароль.")
    token = uuid.uuid4().hex[:12]
    interactive_password = current_password is None
    if interactive_password and factory_auth is None:
        print_action("Заводський пароль указано на роутері або коробці. Для порожнього пароля натисніть Enter.")
        current_password = read_operator_input(FACTORY_PASSWORD_PROMPT)
    log_stage(1, "Чекаємо на підключення до MikroTik (%s:%s).", *initial)
    auth_hint = "Роутер відхилив пароль." if interactive_password else (
        "Початковий вхід відхилено. Перевірте MIKROTIK_INITIAL_PASSWORD."
    )
    initial_wait = None if args.settings is not None else args.boot_wait
    router_id = None
    while True:
        try:
            client, fingerprint = wait_for_router(
                initial, factory_auth or current_password, args.initial_host_key, initial_wait, "початкове підключення",
                auth_hint=auth_hint, source_address=source_address, keep_network=keep_network, completed_key=completed_key,
            )
            if factory_auth is not None:
                with ExitStack() as verification:
                    verification.enter_context(client)
                    credential = factory_auth.credential
                    router_id = router_sequence_key(client, expected_serial=credential.serial)
                    current_password = credential.password
                    verification.pop_all()
                LOG.info("Заводський пароль взято з CSV.")
        except (RouterPasswordRejected, FactoryPasswordUnavailable) as exc:
            if not interactive_password:
                raise
            if factory_auth is not None:
                reason = "Роутер відхилив пароль із CSV." if isinstance(exc, RouterPasswordRejected) else str(exc)
                LOG.warning("%s Введіть заводський пароль з етикетки. Для порожнього пароля натисніть Enter.", reason)
                factory_auth = None
            else:
                LOG.warning("Роутер відхилив пароль. Звірте його з етикеткою та введіть ще раз.")
            current_password = read_operator_input(FACTORY_PASSWORD_PROMPT)
        else:
            break
    with client:
        version = query(client, "[/system/resource/get version]", "версія RouterOS")
        board = query(client, "[/system/resource/get board-name]", "модель MikroTik")
        match = re.match(r"(\d+)\.(\d+)", version)
        if not match or tuple(map(int, match.groups())) < (7, 17):
            raise ProvisionError(f"{board}, RouterOS {version}. Потрібен RouterOS 7.17 або новіший.")
        if requested_identity is not None:
            if router_id is None:
                router_id = router_sequence_key(client)
            check_exact_identity(sequence_file, requested_identity, router_id)
        if current_password != new_password:
            checked(client, f"/user/set admin password={ros_string(new_password)}", "зміна пароля admin")
    try:
        client, _ = connect(initial, new_password, fingerprint, source_address=source_address)
    except paramiko.AuthenticationException as exc:
        raise ProvisionError("Вхід із новим паролем відхилено.") from exc
    with ExitStack() as sessions:
        sessions.enter_context(client)
        log_stage(2, "%s. Вхід із новим паролем підтверджено.", board)
        log_stage(3, "Перевіряємо версію RouterOS Stable.")
        updated = update_routeros(
            client, initial, new_password, fingerprint, version, args.boot_wait,
            source_address=source_address, keep_network=keep_network,
        )
        if updated is not client:
            client = sessions.enter_context(updated)
        mode = query(client, MODE, "поточний режим")
        if mode not in {"home", "basic", "advanced", "rose"}:
            raise ProvisionError(f"Не розпізнано режим RouterOS. {mode}")
        if mode == "advanced":
            log_stage(4, "Режим advanced активний. Перезавантажуємо роутер.")
        else:
            log_stage(4, "Перемикаємо режим %s → advanced.", mode)
        rebooted, _ = reboot_to_advanced(
            client, initial, new_password, fingerprint, mode, args.boot_wait,
            source_address=source_address, keep_network=keep_network,
        )
    with rebooted:
        mode = query(rebooted, MODE, "режим після перезавантаження")
        if mode != "advanced":
            raise ProvisionError(f"Після перезавантаження отримано режим {mode}. Очікувався advanced.")
        log_stage(5, "Режим advanced підтверджено. Передаємо й перевіряємо .rsc.")
        assigned_name = None
        if identity is None:
            config_path = stage_config(rebooted, config, token, args.startup_delay)
        else:
            config_path, assigned_name = stage_numbered_config(
                rebooted, source, identity, sequence_file, token, args.startup_delay,
                exact=requested_identity is not None, router_id=router_id,
            )
        log_stage(6, "Скидаємо конфігурацію й перезавантажуємо роутер.")
        reset = f"/system/reset-configuration keep-users=yes no-defaults=yes run-after-reset={ros_string(config_path)}"
        checked(rebooted, f":execute {{ :delay 2s; {reset}; }}", "відправлення команди скидання")
    log_stage(7, "Чекаємо імпорт і підключення через SSH (%s).", post_import)
    try:
        router, final_key = wait_for_peers(
            peers, new_password, args.after_host_key, args.boot_wait,
            "підтвердження імпорту після скидання", lambda candidate: import_ready(candidate, token),
            previous_key=fingerprint, keep_network=keep_network, report_reconnect=True,
        )
    except RouterWaitTimeout as exc:
        raise ProvisionError(
            f"{exc} "
            f"У WinBox за MAC-адресою перевірте IP роутера та мітку provision-{token}-ok у Log."
        ) from exc
    with router:
        actual_ip = router.get_transport().getpeername()[0]
        if query(router, MODE, "режим після скидання") != "advanced":
            raise ProvisionError("Після скидання режим advanced не підтверджено.")
        LOG.info("Імпорт підтверджено.")
        names = verify_scripts(router, args.scripts)
        log_stage(8, "Знайдено обидва скрипти. %s.", ", ".join(names))
        actual_name = query(router, "[/system/identity/get name]", "ім’я роутера після імпорту")
        if assigned_name is not None and actual_name != assigned_name:
            raise ProvisionError(f"Після імпорту ім’я роутера {actual_name!r}. Очікувалось {assigned_name!r}.")
        remove_staged_config(router, config_path)
    LOG.info("Конфігурацію завершено. Назва — %s. IP — %s.", actual_name, actual_ip,
             extra={"console_color": SUCCESS_COLOR})
    return final_key


def is_config_file(path):
    return path is not None and path.suffix.lower() == ".rsc" and path.is_file()


def find_config_file(folder):
    candidates = sorted(
        (path for path in folder.iterdir() if is_config_file(path)),
        key=lambda path: path.name.casefold(),
    )
    if not candidates:
        raise ProvisionError(
            f"У папці {folder} немає файлу .rsc. Додайте один файл конфігурації поруч із програмою та запустіть її знову."
        )
    if len(candidates) > 1:
        names = ", ".join(f"«{path.name}»" for path in candidates)
        raise ProvisionError(
            f"Знайдено кілька файлів .rsc — {names}. Видаліть або перенесіть зайві файли з папки програми, "
            "щоб залишився один, і запустіть програму знову."
        )
    return candidates[0]


def read_settings(path, *, allow_missing=False):
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if not allow_missing:
            raise
        settings = {}
    if not isinstance(settings, dict):
        raise ProvisionError(f"Файл {path} має містити об’єкт JSON.")
    fields = {
        "config": (str,), "host": (str,), "port": (int,),
        "after_host": (str, type(None)), "after_port": (int, type(None)),
        "scripts": (list,), "log": (str,),
    }
    for name, value in settings.items():
        if name not in fields:
            raise ProvisionError(f"Невідомий параметр {name} у файлі {path}.")
        if type(value) not in fields[name]:
            raise ProvisionError(f"Некоректне значення параметра {name} у файлі {path}.")
    if "config" in settings:
        config_name = settings["config"]
        if not config_name or any(character in config_name for character in "/\\:"):
            raise ProvisionError(f"У полі config укажіть лише ім’я файлу .rsc у папці програми. Файл налаштувань — {path}.")
        settings["config"] = path.parent / config_name
    settings["log"] = path.parent / settings.get("log", DEFAULT_LOG_FILE)
    return settings


def parse_args(default_settings=None):
    settings_parser = argparse.ArgumentParser(add_help=False)
    settings_parser.add_argument(
        "--settings", type=Path, default=default_settings, help="файл JSON для запуску з одним запитом пароля"
    )
    parser_class = DesktopArgumentParser if default_settings is not None else argparse.ArgumentParser
    parser = parser_class(
        description="Первинне налаштування MikroTik RouterOS через SSH/SFTP.", parents=[settings_parser]
    )
    parser.add_argument("--host", default=FACTORY_HOST, help="початкова IP-адреса або DNS-ім’я")
    parser.add_argument("--port", type=int, default=22, help="початковий порт SSH")
    parser.add_argument("--after-host", help="IP-адреса або DNS-ім’я після імпорту")
    parser.add_argument("--after-port", type=int, help="порт SSH після імпорту")
    parser.add_argument("--initial-host-key", help="початковий відбиток SSH у форматі SHA256:…")
    parser.add_argument("--after-host-key", help="окремий відбиток SSH після скидання, якщо відомий")
    parser.add_argument("--config", type=Path, help="локальний шлях до файлу .rsc")
    parser.add_argument("--scripts", nargs=2, metavar=("SCRIPT_1", "SCRIPT_2"))
    # Accept invocation arguments from older versions. The script check only reads the list of names.
    parser.add_argument("--script-check", choices=("started", "running"), help=argparse.SUPPRESS)
    parser.add_argument("--script-wait", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--boot-wait", type=int, default=240, help="секунди очікування на етапах перезавантаження")
    parser.add_argument("--startup-delay", type=int, default=10, help="затримка перед імпортом на роутері, секунди")
    parser.add_argument("--log", type=Path, default=Path(DEFAULT_LOG_FILE), help="локальний UTF-8 лог")
    settings_path, _ = settings_parser.parse_known_args()
    if settings_path.settings is not None:
        is_default_settings = settings_path.settings == default_settings
        settings = read_settings(settings_path.settings, allow_missing=is_default_settings)
        if is_default_settings:
            settings.pop("config", None)
        parser.set_defaults(**settings)
    args = parser.parse_args()
    if args.settings is None and (args.config is None or args.scripts is None):
        parser.error("укажіть --config і --scripts або скористайтеся --settings")
    if args.settings is None and not is_config_file(args.config):
        parser.error(f"потрібен наявний файл .rsc. Вказаний шлях — {args.config}")
    if args.config is not None and args.config.resolve() == args.log.resolve():
        parser.error("файл .rsc і журнал мають різні шляхи")
    if args.config is None and args.log.resolve().suffix.lower() == ".rsc":
        parser.error("журнал не може мати розширення .rsc")
    if args.settings is not None and args.settings.resolve() == args.log.resolve():
        parser.error("файл налаштувань і журнал мають різні шляхи")
    if default_settings is not None and default_settings.with_name(FACTORY_PASSWORD_FILE).resolve() == args.log.resolve():
        parser.error(f"назва {FACTORY_PASSWORD_FILE} використовується для заводських паролів")
    sequence_file = (args.settings or args.config).absolute().with_name(SEQUENCE_FILE)
    if sequence_file.resolve() == args.log.resolve():
        parser.error(f"назва {SEQUENCE_FILE} використовується для нумерації роутерів")
    if args.scripts:
        if len(args.scripts) != 2 or not all(isinstance(name, str) and name.strip() for name in args.scripts):
            parser.error("параметр scripts вимагає дві непорожні назви")
        if args.scripts[0] == args.scripts[1]:
            parser.error("назви скриптів мають бути різними")
    if not args.host.strip():
        parser.error("потрібна початкова IP-адреса або DNS-ім’я")
    for port in (args.port, args.after_port):
        if port is not None and not 1 <= port <= 65535:
            parser.error("порт SSH має бути в межах 1–65535")
    if args.boot_wait < 15 or not 0 <= args.startup_delay <= 60:
        parser.error("--boot-wait >= 15, --startup-delay від 0 до 60")
    for key in (args.initial_host_key, args.after_host_key):
        if key and not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", key):
            parser.error("відбиток SSH має бути у форматі SHA256:… без завершальних знаків =")
    return args


def append_log(path):
    handler = logging.FileHandler(path, mode="a", encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(handler)


def read_first_router_name():
    print_action("Введіть назву першого роутера з числом у кінці, наприклад S-10945.")
    while True:
        name = read_operator_input(FIRST_NAME_PROMPT).strip()
        try:
            return SeriesName.parse(name)
        except IdentitySequenceError as exc:
            LOG.warning("%s", exc)


def wait_for_next_router():
    try:
        while read_operator_input(NEXT_ROUTER_PROMPT):
            pass
    except EOFError:
        return False
    return True


def read_factory_passwords(folder):
    try:
        return FactoryPasswords.read(folder / FACTORY_PASSWORD_FILE)
    except FileNotFoundError:
        return None
    except FactoryPasswordFileError as exc:
        LOG.warning("%s Програма попросить ввести заводський пароль.", exc)
        return None


def main(default_settings=None):
    """Return an exit code, or None when an elevated instance takes over."""
    logging.getLogger("paramiko").setLevel(logging.CRITICAL)
    console = logging.StreamHandler()
    console.setFormatter(ConsoleFormatter(console.stream))
    logging.basicConfig(level=logging.INFO, handlers=[console])
    log_open = False
    try:
        args = parse_args(default_settings)
        append_log(args.log)
        log_open = True
        if args.config is None:
            args.config = find_config_file(args.settings.absolute().parent)
        if not is_config_file(args.config):
            raise ProvisionError(f"Потрібен файл {args.config}. Попросіть того, хто підготував пакет, додати цей файл.")
        source = args.config.read_bytes().decode("utf-8-sig")
        if not source.strip() or "\x00" in source:
            raise ProvisionError("Потрібен непорожній текстовий файл .rsc у UTF-8.")
        LOG.info("Файл конфігурації — %s", args.config.name)
        config = source.encode("utf-8")
        interactive = args.settings is not None
        direct_windows_lan = interactive and sys.platform == "win32" and args.host == FACTORY_HOST
        if interactive:
            print_action("Під’єднайте ПК до LAN-порту MikroTik і ввімкніть роутер.")
            signal_operator()
        current_password = None if interactive else os.environ.get("MIKROTIK_INITIAL_PASSWORD", "")
        new_password = "admin" if interactive else os.environ.get("MIKROTIK_NEW_PASSWORD", "admin")
        completed_key = None
        requested_identity = None
        passwords = None
        while True:
            with ExitStack() as cleanup:
                factory_auth = None
                if direct_windows_lan:
                    prepared = wait_for_lan(lambda: prepare_windows_lan(args, source, cleanup))
                    if prepared is None:
                        return None
                    peers, local_address, keep_network, adapter = prepared
                    if default_settings is not None and requested_identity is None:
                        passwords = read_factory_passwords(default_settings.parent)
                    if passwords is not None:
                        factory_auth = FactoryPasswordAuth(passwords, adapter)
                        if local_address is None:
                            factory_host = IPv4Address(FACTORY_HOST)
                            local_address = str(max(
                                (address for address in adapter.addresses if factory_host in address.network),
                                key=lambda address: address.network.prefixlen,
                            ).ip)
                else:
                    peers, local_address, keep_network = import_peers(args, source), None, None
                if default_settings is not None and requested_identity is None:
                    requested_identity = read_first_router_name()
                completed_key = provision(
                    args, config, current_password, new_password, peers=peers, source_address=local_address,
                    keep_network=keep_network, completed_key=completed_key, requested_identity=requested_identity,
                    factory_auth=factory_auth,
                )
            if default_settings is None or not wait_for_next_router():
                break
            requested_identity = requested_identity.next()
    except KeyboardInterrupt:
        message = "Виконання перервано."
        result = 130
    except (IdentityConfigError, IdentitySequenceError, LanSetupError, ProvisionError, ReleaseError,
            OSError, ValueError, EOFError, paramiko.SSHException) as exc:
        message = f"Налаштування зупинено. {exc}"
        result = 1
    except Exception as exc:
        if default_settings is None:
            raise
        message = f"Налаштування зупинено через неочікувану помилку ({type(exc).__name__})."
        result = 1
    else:
        return 0

    if default_settings is not None and not log_open:
        try:
            append_log(default_settings.with_name(DEFAULT_LOG_FILE))
        except OSError:
            LOG.warning("Не вдалося записати журнал у папку програми.")
    LOG.error("%s", message)
    return result


def hold_result_window():
    logging.shutdown()
    print()
    print_action("Щоб закрити вікно, натисніть ×.")
    signal_operator()
    while True:
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            continue


if __name__ == "__main__":
    standalone_launch = getattr(sys, "frozen", False) and len(sys.argv) == 1
    settings_file = Path(sys.executable).with_name("settings.json") if standalone_launch else None
    result = main(settings_file)
    if standalone_launch and result is not None:
        hold_result_window()
    raise SystemExit(result)
