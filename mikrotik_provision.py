import argparse
import base64
from contextlib import ExitStack
import hashlib
import io
from ipaddress import IPv4Address, IPv4Network
import json
import logging
import os
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
import time
import uuid

import paramiko

from identity_sequence import IdentitySequenceError, allocate_identity
from routeros_config import IdentityConfigError, numbered_identity, static_ipv4_addresses
from routeros_release import ReleaseError, download_packages, stable_release, version_key
from windows_lan import (
    FACTORY_HOST,
    LanNotReady,
    LanSetupError,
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
LEASE_REFRESH_SECONDS = 15 * 60
SEQUENCE_FILE = "router-sequence.sqlite3"


class ProvisionError(Exception):
    pass


class ImportFailed(ProvisionError):
    pass


class RouterWaitTimeout(ProvisionError):
    pass


class HostKeyMismatch(ProvisionError):
    def __init__(self, hostname, expected, actual):
        self.actual = actual
        super().__init__(
            f"Ключ SSH {hostname} не збігається. Очікувався {expected}, отримано {actual}."
        )


class HostKey(paramiko.MissingHostKeyPolicy):
    def __init__(self, expected):
        self.expected = expected
        self.fingerprint = None

    def missing_host_key(self, client, hostname, key):
        digest = hashlib.sha256(key.asbytes()).digest()
        self.fingerprint = "SHA256:" + base64.b64encode(digest).decode().rstrip("=")
        if self.expected and self.expected != self.fingerprint:
            raise HostKeyMismatch(hostname, self.expected, self.fingerprint)


def connect(address, password, expected_key, *, source_address=None):
    host, port = address
    client = paramiko.SSHClient()
    key = HostKey(expected_key)
    client.set_missing_host_key_policy(key)
    connection = None
    try:
        if source_address:
            connection = socket.create_connection(address, timeout=5, source_address=(source_address, 0))
        client.connect(
            host, port=port, username="admin", password=password,
            look_for_keys=False, allow_agent=False,
            timeout=5, banner_timeout=5, auth_timeout=5, channel_timeout=10,
            sock=connection,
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


def wait_for_lan(prepare):
    next_log = 0
    while True:
        try:
            return prepare()
        except LanNotReady as exc:
            now = time.monotonic()
            if now >= next_log:
                LOG.info("%s Програма продовжує пошук. Щоб зупинити його, натисніть Ctrl+C.", exc)
                next_log = now + 15
            time.sleep(POLL_SECONDS)


def keep_temporary_address(adapter, address):
    next_refresh = time.monotonic() + LEASE_REFRESH_SECONDS
    ready = True

    def keep_alive():
        nonlocal next_refresh, ready
        now = time.monotonic()
        if now < next_refresh:
            return ready
        try:
            refresh_temporary_address(adapter, address)
        except LanSetupError as exc:
            LOG.info("Тимчасова адреса Windows поки недоступна. Спробуємо знову. %s", exc)
            next_refresh = now + 15
            ready = False
        else:
            next_refresh = now + LEASE_REFRESH_SECONDS
            ready = True
        return ready

    return keep_alive


def prepare_windows_lan(args, source, cleanup):
    adapter = find_adapter()
    peers = import_peers(args, source, adapter)
    if not adapter.needs_factory_address:
        return peers, None, None
    if not is_elevated():
        LOG.info("Підтвердьте запит Windows, щоб додати тимчасову IP-адресу для MikroTik.")
        relaunch_elevated()
        return None
    reserved = tuple(host for (host, _), _ in peers)
    address = cleanup.enter_context(temporary_address(adapter, reserved))
    return peers, address, keep_temporary_address(adapter, address)


def wait_for_router(address, password, key, seconds, action, ready=None, *, previous_key=None, auth_hint=None,
                    source_address=None, keep_network=None):
    return wait_for_peers(
        ((address, source_address),), password, key, seconds, action, ready,
        previous_key=previous_key, auth_hint=auth_hint, keep_network=keep_network,
    )


def wait_for_peers(peers, password, key, seconds, action, ready, *, previous_key=None, auth_hint=None,
                   keep_network=None):
    deadline = float("inf") if seconds is None else time.monotonic() + seconds
    next_log = {}
    multiple = len(peers) > 1
    while time.monotonic() < deadline:
        if keep_network is not None and not keep_network():
            time.sleep(POLL_SECONDS)
            continue
        for address, source_address in peers:
            if time.monotonic() >= deadline:
                break
            candidate = None
            try:
                candidate, fingerprint = connect(address, password, key, source_address=source_address)
                if ready is None or ready(candidate):
                    result, candidate = candidate, None
                    LOG.info("SSH %s:%s готовий (%s). %s", *address, fingerprint, action)
                    return result, fingerprint
                status = "SSH доступний, очікуємо завершення етапу"
            except HostKeyMismatch as exc:
                if exc.actual != previous_key and not multiple:
                    raise
                status = "SSH ще показує ключ до скидання" if exc.actual == previous_key else "Ключ SSH не збігається"
            except paramiko.AuthenticationException as exc:
                status = auth_hint or f"Роутер відхилив новий пароль на {address[0]}:{address[1]}."
                if not multiple:
                    raise ProvisionError(status) from exc
            except (OSError, EOFError, paramiko.SSHException) as exc:
                status = f"SSH поки недоступний ({type(exc).__name__})"
            except ImportFailed:
                raise
            except ProvisionError:
                if not multiple:
                    raise
                status = "Не вдалося прочитати мітку імпорту за цією адресою"
            finally:
                if candidate is not None:
                    candidate.close()
            now = time.monotonic()
            if now >= next_log.get(address, 0):
                LOG.info("%s:%s — %s. %s", *address, status, action)
                next_log[address] = now + 15
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_SECONDS, remaining))
    raise RouterWaitTimeout(f"Сплив час очікування. Етап — {action}.")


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
            LOG.info("ВАША ДІЯ. Протягом 5 хвилин вимкніть живлення роутера й увімкніть його знову.")
            LOG.info("Залиште кабель LAN підключеним. Програма продовжить після запуску роутера.")
            return
        if channel.exit_status_ready() and not (stdout or stderr):
            break
        time.sleep(0.05)
    raise ProvisionError("RouterOS не підтвердив, що очікує фізичне підтвердження зміни режиму.")


def reboot_to_advanced(client, address, password, key, mode, boot_wait, *, source_address=None):
    if mode == "advanced":
        before_uptime = uptime(client)
        before_time = time.monotonic()
        checked(client, ":execute { :delay 2s; /system/reboot; }", "перезавантаження")

        def restarted(candidate):
            expected_uptime = before_uptime + time.monotonic() - before_time
            return uptime(candidate) < expected_uptime - 3

        return wait_for_router(
            address, password, key, boot_wait, "перезавантаження", restarted, source_address=source_address,
        )

    with client.get_transport().open_session(timeout=10) as channel:
        request_advanced(channel)
        return wait_for_router(
            address, password, key, ACTIVATION_SECONDS + boot_wait,
            "підтвердження та перезавантаження в режимі advanced",
            lambda candidate: query(candidate, MODE, "перевірка режиму") == "advanced",
            source_address=source_address,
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
                size = sftp.put(str(package), partial, confirm=True).st_size
                LOG.info("Пакет %s передано через SFTP (%d байтів).", package.name, size)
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


def update_routeros(client, address, password, key, current, boot_wait, *, source_address=None):
    target = stable_release()
    LOG.info("RouterOS · встановлена версія %s · поточна Stable %s.", current, target)
    if version_key(current) >= version_key(target):
        LOG.info("Встановлена версія вже актуальна для каналу Stable.")
        return client

    architecture = query(client, "[/system/resource/get architecture-name]", "архітектура RouterOS")
    names = installed_package_names(client, current.split()[0])
    LOG.info("Завантаження RouterOS %s для %s. Пакети — %s.", target, architecture, ", ".join(names))
    with TemporaryDirectory(prefix="mikrotik-update-") as folder:
        packages = download_packages(target, architecture, names, Path(folder))
        before_uptime = uptime(client)
        before_time = time.monotonic()
        upload_upgrade_and_reboot(client, packages)

    LOG.info("Оновлення RouterOS %s. Дочекайтеся перезавантаження, залиште живлення та кабель підключеними.", target)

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
    )
    try:
        confirmed = installed_package_names(updated, target)
        missing = [name for name in names if name not in confirmed]
        if missing:
            raise ProvisionError(f"Після оновлення RouterOS бракує пакетів {', '.join(missing)}.")
    except BaseException:
        updated.close()
        raise
    LOG.info("Перевірено RouterOS %s і пакети після оновлення.", target)
    return updated


def stage_config(client, config, token, startup_delay):
    header = f':delay {startup_delay}s\n:log info "provision-{token}-started"\n'
    # Record startup runs before RouterOS can clear the runtime counters.
    footer = (
        '\n\n:foreach provisionId in=[/system/script/find] do={ '
        ':if ([/system/script/get $provisionId run-count] > 0) do={ '
        f':log info ("provision-{token}-script-" . '
        '[:convert [/system/script/get $provisionId name] from=raw to=hex]); }; }\n'
        f':log info "provision-{token}-ok"\n'
    )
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
            LOG.info("SFTP перевірив %s (%d байтів)", config_path, len(content))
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
    LOG.info("Синтаксис .rsc пройшов пробну перевірку перед імпортом.")
    return config_path


def router_sequence_key(client):
    for menu in ("routerboard", "license"):
        output = command(client, f"/system/{menu}/print", "визначення ідентифікатора роутера")
        match = re.search(
            r'(?m)^[ \t]*(serial-number|software-id|system-id):[ \t]*"?([A-Za-z0-9_+/=-]+)"?[ \t\r]*$',
            output,
        )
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


def stage_numbered_config(client, source, identity, sequence_file, token, startup_delay):
    router_id = router_sequence_key(client)
    config_path = None
    try:
        with allocate_identity(sequence_file, identity.prefix, identity.number, identity.width, router_id) as name:
            LOG.info("Ім’я цього роутера під час імпорту — %s.", name)
            config = identity.replace(source, name).encode("utf-8")
            config_path = stage_config(client, config, token, startup_delay)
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


def script_state(client, name, marker):
    action = f"стан скрипта {name}"
    name = ros_string(name)
    ids = f"[/system/script/find where name={name}]"
    output = command(
        client,
        f':local ids {ids}; '
        f':if ([:len $ids] = 0) do={{ :put "{VALUE}missing"; }} else={{ '
        f':put ("{VALUE}" . [/system/script/get $ids run-count] . "," . '
        f'[/system/script/job/print count-only as-value where script={name}] . "," . '
        f'[:len [/log/find where message={ros_string(marker)}]]); }}',
        action,
    )
    for line in output.splitlines():
        if line == VALUE + "missing":
            return None
        match = re.fullmatch(re.escape(VALUE) + r"(\d+),(\d+),(\d+)", line)
        if match:
            return int(match[1]), int(match[2]), int(match[3])
    raise ProvisionError(f"RouterOS не повернув дані. Етап — {action}.")


def discover_scripts(client):
    output = command(
        client,
        f':foreach provisionId in=[/system/script/find] do={{ :put ("{VALUE}" . '
        '[:convert [/system/script/get $provisionId name] from=raw to=hex]); }',
        "визначення назв скриптів",
    )
    names = [bytes.fromhex(line[len(VALUE):]).decode("utf-8") for line in output.splitlines() if line.startswith(VALUE)]
    if len(names) != 2:
        raise ProvisionError(
            f"У System > Scripts знайдено {len(names)} скриптів. "
            "Для автоматичного визначення потрібно рівно два. Інакше вкажіть дві назви в полі scripts у settings.json."
        )
    LOG.info("Скрипти визначено після імпорту. %s", ", ".join(names))
    return names


def verify_scripts(client, names, check, wait, token):
    previous = {}
    deadline = time.monotonic() + wait
    while True:
        states = {
            name: script_state(client, name, f"provision-{token}-script-{name.encode('utf-8').hex()}")
            for name in names
        }
        pending = []
        for name, state in states.items():
            if name not in previous or previous[name] != state:
                if state is None:
                    LOG.info("Скрипт %s поки відсутній", name)
                else:
                    LOG.info("Скрипт %s — запусків %d, активних задач %d, міток запуску після імпорту %d",
                             name, *state)
            if state is None or not (state[1] if check == "running" else state[0] or state[2]):
                pending.append(name)
        if not pending:
            return
        if time.monotonic() >= deadline:
            raise ProvisionError(f"Не підтверджено запуск скриптів за {wait} с. {', '.join(pending)}")
        previous = states
        time.sleep(POLL_SECONDS)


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
        LOG.info("У .rsc не знайдено статичної IPv4-адреси. Після імпорту перевіримо початкову адресу %s.", args.host)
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


def provision(args, config, current_password, new_password, *, peers=None, source_address=None, keep_network=None):
    initial = (args.host, args.port)
    source = config.decode("utf-8")
    identity = numbered_identity(source)
    sequence_file = (args.settings or args.config).absolute().with_name(SEQUENCE_FILE)
    if peers is None:
        peers = import_peers(args, source)
    peers = tuple((address, bind or (source_address if factory_subnet(address[0]) else None)) for address, bind in peers)
    post_import = ", ".join(f"{host}:{port}" for (host, port), _ in peers)
    if not new_password:
        raise ProvisionError("MIKROTIK_NEW_PASSWORD має містити новий пароль.")
    token = uuid.uuid4().hex[:12]
    LOG.info("Запуск %s · %s:%s → %s · %s", token, *initial, post_import, args.config)
    LOG.info("[1/8] Підключення до роутера.")
    auth_hint = "Початковий вхід відхилено. Перевірте MIKROTIK_INITIAL_PASSWORD."
    initial_wait = args.boot_wait
    if args.settings is not None:
        LOG.info("Чекаємо, поки MikroTik відповість через SSH. Щоб зупинити пошук, натисніть Ctrl+C.")
        auth_hint = "Роутер відхилив пароль. Звірте його з коробкою або етикеткою та запустіть програму знову."
        initial_wait = None
    client, fingerprint = wait_for_router(
        initial, current_password, args.initial_host_key, initial_wait, "початкове підключення", auth_hint=auth_hint,
        source_address=source_address, keep_network=keep_network,
    )
    with client:
        version = query(client, "[/system/resource/get version]", "версія RouterOS")
        board = query(client, "[/system/resource/get board-name]", "модель MikroTik")
        LOG.info("%s, RouterOS %s, SSH %s", board, version, fingerprint)
        match = re.match(r"(\d+)\.(\d+)", version)
        if not match or tuple(map(int, match.groups())) < (7, 17):
            raise ProvisionError("Потрібен RouterOS 7.17 або новіший.")
        LOG.info("[2/8] Зміна пароля admin та перевірка нового входу")
        if current_password != new_password:
            checked(client, f"/user/set admin password={ros_string(new_password)}", "зміна пароля admin")
    try:
        client, _ = connect(initial, new_password, fingerprint, source_address=source_address)
    except paramiko.AuthenticationException as exc:
        raise ProvisionError("Вхід із новим паролем відхилено.") from exc
    with ExitStack() as sessions:
        sessions.enter_context(client)
        LOG.info("[3/8] Перевірка оновлення RouterOS Stable")
        updated = update_routeros(client, initial, new_password, fingerprint, version, args.boot_wait, source_address=source_address)
        if updated is not client:
            client = sessions.enter_context(updated)
        mode = query(client, MODE, "поточний режим")
        if mode not in {"home", "basic", "advanced", "rose"}:
            raise ProvisionError(f"Не розпізнано режим RouterOS. {mode}")
        LOG.info("[4/8] Поточний режим %s. Підготовка перезавантаження", mode)
        rebooted, _ = reboot_to_advanced(
            client, initial, new_password, fingerprint, mode, args.boot_wait, source_address=source_address,
        )
    with rebooted:
        mode = query(rebooted, MODE, "режим після перезавантаження")
        if mode != "advanced":
            raise ProvisionError(f"Після перезавантаження отримано режим {mode}. Очікувався advanced.")
        LOG.info("[5/8] Підтверджено advanced. Передача .rsc та перевірка синтаксису")
        assigned_name = None
        if identity is None:
            config_path = stage_config(rebooted, config, token, args.startup_delay)
        else:
            config_path, assigned_name = stage_numbered_config(
                rebooted, source, identity, sequence_file, token, args.startup_delay,
            )
        LOG.info("[6/8] Скидання з keep-users=yes і no-defaults=yes")
        reset = f"/system/reset-configuration keep-users=yes no-defaults=yes run-after-reset={ros_string(config_path)}"
        checked(rebooted, f":execute {{ :delay 2s; {reset}; }}", "відправлення команди скидання")
    LOG.info("[7/8] Очікування імпорту .rsc після завантаження за адресами %s", post_import)
    try:
        router, _ = wait_for_peers(
            peers, new_password, args.after_host_key, args.boot_wait,
            "підтвердження імпорту після скидання", lambda candidate: import_ready(candidate, token),
            previous_key=fingerprint,
        )
    except RouterWaitTimeout as exc:
        raise ProvisionError(
            f"Не вдалося підтвердити імпорт через SSH за адресами {post_import}. "
            f"У WinBox за MAC-адресою перевірте IP роутера та мітку provision-{token}-ok у Log."
        ) from exc
    with router:
        LOG.info("Імпорт .rsc підтверджено за міткою provision-%s-ok.", token)
        if assigned_name is not None:
            actual_name = query(router, "[/system/identity/get name]", "ім’я роутера після імпорту")
            if actual_name != assigned_name:
                raise ProvisionError(f"Після імпорту ім’я роутера {actual_name!r}. Очікувалось {assigned_name!r}.")
            LOG.info("Підтверджено ім’я роутера %s.", actual_name)
        if query(router, MODE, "режим після скидання") != "advanced":
            raise ProvisionError("Після скидання режим advanced не підтверджено.")
        LOG.info("[8/8] Перевірка двох скриптів")
        names = args.scripts or discover_scripts(router)
        verify_scripts(router, names, args.script_check, args.script_wait, token)
        remove_staged_config(router, config_path)
    LOG.info("Готово. Роутер налаштовано. Підтверджено запуск обох скриптів.")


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
    settings["log"] = path.parent / settings.get("log", "mikrotik-provision.log")
    return settings


def parse_args(default_settings=None):
    settings_parser = argparse.ArgumentParser(add_help=False)
    settings_parser.add_argument(
        "--settings", type=Path, default=default_settings, help="файл JSON для запуску з одним запитом пароля"
    )
    parser = argparse.ArgumentParser(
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
    parser.add_argument("--script-check", choices=("started", "running"), default="started")
    parser.add_argument("--script-wait", type=int, default=120, help="секунди очікування запуску скриптів")
    parser.add_argument("--boot-wait", type=int, default=240, help="секунди очікування на етапах перезавантаження")
    parser.add_argument("--startup-delay", type=int, default=10, help="затримка перед імпортом на роутері, секунди")
    parser.add_argument("--log", type=Path, default=Path("mikrotik-provision.log"), help="локальний UTF-8 лог")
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
    if args.boot_wait < 15 or args.script_wait < 0 or not 0 <= args.startup_delay <= 60:
        parser.error("--boot-wait >= 15, --script-wait >= 0, --startup-delay від 0 до 60")
    for key in (args.initial_host_key, args.after_host_key):
        if key and not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", key):
            parser.error("відбиток SSH має бути у форматі SHA256:… без завершальних знаків =")
    return args


def main(default_settings=None):
    logging.getLogger("paramiko").setLevel(logging.CRITICAL)
    try:
        args = parse_args(default_settings)
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
            handlers=[logging.StreamHandler(), logging.FileHandler(args.log, encoding="utf-8")],
        )
        if args.config is None:
            args.config = find_config_file(args.settings.absolute().parent)
        if not is_config_file(args.config):
            raise ProvisionError(f"Потрібен файл {args.config}. Попросіть того, хто підготував пакет, додати цей файл.")
        source = args.config.read_bytes().decode("utf-8-sig")
        if not source.strip() or "\x00" in source:
            raise ProvisionError("Потрібен непорожній текстовий файл .rsc у UTF-8.")
        LOG.info("Знайдено локальний файл конфігурації — %s", args.config)
        with ExitStack() as cleanup:
            if args.settings is not None:
                print("\nНалаштування роутера MikroTik\n")
                print("1. Під'єднайте ПК кабелем до LAN-порту роутера та ввімкніть живлення.", flush=True)
            if args.settings is not None and sys.platform == "win32" and args.host == FACTORY_HOST:
                prepared = wait_for_lan(lambda: prepare_windows_lan(args, source, cleanup))
                if prepared is None:
                    return 0
                peers, local_address, keep_network = prepared
            else:
                peers, local_address, keep_network = import_peers(args, source), None, None
            if args.settings is not None:
                print("2. Знайдіть заводський пароль на коробці або на етикетці роутера.")
                print("   Перевірте введений пароль перед Enter. Якщо пароль порожній, просто натисніть Enter.\n", flush=True)
                current_password = input("Заводський пароль > ")
                new_password = "admin"
            else:
                current_password = os.environ.get("MIKROTIK_INITIAL_PASSWORD", "")
                new_password = os.environ.get("MIKROTIK_NEW_PASSWORD", "admin")
            provision(args, source.encode("utf-8"), current_password, new_password,
                      peers=peers, source_address=local_address, keep_network=keep_network)
    except KeyboardInterrupt:
        LOG.error("Виконання перервано.")
        return 130
    except (IdentityConfigError, IdentitySequenceError, LanSetupError, ProvisionError, ReleaseError,
            OSError, ValueError, EOFError, paramiko.SSHException) as exc:
        LOG.error("Налаштування зупинено. %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    standalone_launch = getattr(sys, "frozen", False) and len(sys.argv) == 1
    settings_file = Path(sys.executable).with_name("settings.json") if standalone_launch else None
    result = main(settings_file)
    if standalone_launch and result != 130:
        time.sleep(12)
    raise SystemExit(result)
