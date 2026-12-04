import base64
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface
import json
import logging
import os
from pathlib import Path
import subprocess
import sys


FACTORY_HOST = "192.168.88.1"
KNOWN_PC_ADDRESS = "172.20.6.1"
TEMPORARY_ADDRESSES = ("192.168.88.254", "192.168.88.253", "192.168.88.252")
_WAIT_FOR_LINK = "MIKROTIK_WAIT_FOR_LINK"
LOG = logging.getLogger("mikrotik")


class LanSetupError(Exception):
    pass


class LanNotReady(LanSetupError):
    def __init__(self, message, *, needs_action=False):
        super().__init__(message)
        self.needs_action = needs_action


@dataclass(frozen=True)
class EthernetAdapter:
    index: int
    name: str
    addresses: tuple[IPv4Interface, ...]
    needs_factory_address: bool


def _powershell(script):
    command = """
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding
try {
""" + script + """
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
"""
    encoded = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    powershell = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
        / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    bundled_directory = getattr(sys, "_MEIPASS", None)
    if bundled_directory:
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        result = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
            timeout=30, creationflags=subprocess.CREATE_NO_WINDOW, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LanSetupError("Windows PowerShell не зміг перевірити налаштування Ethernet.") from exc
    finally:
        if bundled_directory:
            ctypes.windll.kernel32.SetDllDirectoryW(bundled_directory)
    if result.returncode:
        message = result.stderr.strip() or f"Код PowerShell {result.returncode}."
        raise LanSetupError(message)
    return result.stdout.strip()


def find_adapter():
    output = _powershell("""
$adapters = @(Get-NetAdapter -Physical | Where-Object {
    $_.InterfaceOperationalStatus -eq 1 -and $_.InterfaceType -eq 6
} | ForEach-Object {
    $adapter = $_
    $ip = Get-NetIPInterface -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 -PolicyStore ActiveStore -ErrorAction SilentlyContinue
    if ($ip) {
        [pscustomobject]@{
            index = $adapter.InterfaceIndex
            name = $adapter.Name
            dhcp = [string]$ip.Dhcp
            addresses = @(Get-NetIPAddress -InterfaceIndex $adapter.InterfaceIndex -AddressFamily IPv4 -PolicyStore ActiveStore -AddressState Preferred -ErrorAction SilentlyContinue |
                Select-Object IPAddress, PrefixLength, SkipAsSource)
        }
    }
})
ConvertTo-Json -InputObject $adapters -Depth 4 -Compress
""")
    try:
        adapters = json.loads(output)
    except ValueError as exc:
        raise LanSetupError("Windows не повернула список мережевих адаптерів Ethernet.") from exc
    if not adapters:
        raise LanNotReady("Очікування Ethernet. Під’єднайте кабель до LAN-порту ввімкненого MikroTik.", needs_action=True)
    factory = IPv4Address(FACTORY_HOST)
    addresses = [address for adapter in adapters for address in adapter["addresses"]]
    if any(address["IPAddress"] == FACTORY_HOST for address in addresses):
        raise LanSetupError(f"Адреса роутера {FACTORY_HOST} уже належить цьому ПК.")
    known = [
        adapter for adapter in adapters
        if any(address["IPAddress"] == KNOWN_PC_ADDRESS for address in adapter["addresses"])
    ]
    candidates = known or adapters
    if len(candidates) != 1:
        names = ", ".join(adapter["name"] for adapter in candidates)
        raise LanNotReady(
            f"Підключено кілька Ethernet-адаптерів ({names}). Залиште підключеним лише кабель до MikroTik.",
            needs_action=True,
        )
    adapter, = candidates
    local_addresses = tuple(
        IPv4Interface(f'{address["IPAddress"]}/{address["PrefixLength"]}')
        for address in adapter["addresses"] if not address["SkipAsSource"]
    )
    needs_factory_address = not any(factory in address.network for address in local_addresses)
    if needs_factory_address and adapter["dhcp"] != "Disabled":
        raise LanNotReady(f"Очікування адреси від DHCP на Ethernet-адаптері {adapter['name']}.")
    return EthernetAdapter(adapter["index"], adapter["name"], local_addresses, needs_factory_address)


def factory_peer_mac(adapter):
    output = _powershell(f"""
Get-NetNeighbor -InterfaceIndex {int(adapter.index)} -IPAddress '{FACTORY_HOST}' `
    -AddressFamily IPv4 -PolicyStore ActiveStore -ErrorAction SilentlyContinue |
    Where-Object {{ $_.State -notin @('Incomplete', 'Unreachable') }} |
    Select-Object -ExpandProperty LinkLayerAddress
""")
    addresses = set(output.splitlines())
    return addresses.pop() if len(addresses) == 1 else None


def _configure_temporary_address(adapter, candidates, *, renew=False):
    index = int(adapter.index)
    interface_name = adapter.name.replace("'", "''")
    address_list = ", ".join(f"'{address}'" for address in candidates)
    renew_flag = "$true" if renew else "$false"
    address = _powershell(f"""
$ip = Get-NetIPInterface -InterfaceIndex {index} -AddressFamily IPv4 -ConnectionState Connected -PolicyStore ActiveStore -ErrorAction SilentlyContinue
if (-not $ip -or $ip.InterfaceAlias -ne '{interface_name}') {{
    '{_WAIT_FOR_LINK}'
    return
}}
if ($ip.Dhcp -ne 'Disabled') {{
    '{_WAIT_FOR_LINK}'
    return
}}
$used = @(Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore)
$lifetime = New-TimeSpan -Hours 1
$renewThreshold = New-TimeSpan -Minutes 45
$existing = @()
$created = $false
if ({renew_flag}) {{
    $address = @({address_list})[0]
    $existing = @($used | Where-Object {{ $_.IPAddress -eq $address }})
    if ($existing) {{
        $entry = $existing[0]
        if ($existing.Count -ne 1 -or $entry.InterfaceIndex -ne {index} -or $entry.PrefixLength -ne 24 `
                -or -not $entry.SkipAsSource -or $entry.ValidLifetime -gt $lifetime) {{
            throw 'Windows уже використовує тимчасову IP-адресу з іншими параметрами.'
        }}
        if ($entry.ValidLifetime -le $renewThreshold -or $entry.PreferredLifetime -le $renewThreshold) {{
            Set-NetIPAddress -InputObject $entry -PreferredLifetime $lifetime -ValidLifetime $lifetime -Confirm:$false
        }}
    }}
}} else {{
    $address = @({address_list}) |
        Where-Object {{ $_ -notin $used.IPAddress }} | Select-Object -First 1
    if (-not $address) {{
        throw 'Windows уже використовує всі передбачені тимчасові адреси в мережі MikroTik.'
    }}
}}
if (-not $existing) {{
    New-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PrefixLength 24 -AddressFamily IPv4 `
        -PolicyStore ActiveStore -SkipAsSource $true -PreferredLifetime $lifetime -ValidLifetime $lifetime -Confirm:$false | Out-Null
    $created = $true
}}
try {{
    for ($attempt = 0; $attempt -lt 20; $attempt++) {{
        $state = (Get-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PolicyStore ActiveStore -ErrorAction SilentlyContinue).AddressState
        if ($state -eq 'Preferred') {{
            $address
            return
        }}
        if ($state -eq 'Duplicate') {{
            throw 'Тимчасова IP-адреса вже використовується в мережі.'
        }}
        Start-Sleep -Milliseconds 500
    }}
    '{_WAIT_FOR_LINK}'
}} finally {{
    if ($created -and $state -ne 'Preferred') {{
        Remove-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PolicyStore ActiveStore -Confirm:$false -ErrorAction SilentlyContinue
    }}
}}
""")
    if address == _WAIT_FOR_LINK:
        raise LanNotReady("Очікування Ethernet. Windows ще готує мережеве підключення до MikroTik.")
    if address not in candidates:
        raise LanSetupError("Windows не підтвердила тимчасову IP-адресу.")
    return address


def refresh_temporary_address(adapter, address):
    if address not in TEMPORARY_ADDRESSES:
        raise LanSetupError("Windows отримала невідому тимчасову IP-адресу.")
    _configure_temporary_address(adapter, (address,), renew=True)


@contextmanager
def temporary_address(adapter, reserved_addresses=()):
    index = int(adapter.index)
    candidates = tuple(address for address in TEMPORARY_ADDRESSES if address not in reserved_addresses)
    if not candidates:
        raise LanSetupError("Усі тимчасові адреси в заводській підмережі зарезервовані для роутера.")
    address = _configure_temporary_address(adapter, candidates)
    try:
        yield address
    finally:
        try:
            _powershell(f"""
Get-NetIPAddress -InterfaceIndex {index} -AddressFamily IPv4 -PolicyStore ActiveStore |
    Where-Object {{ $_.IPAddress -eq '{address}' -and $_.PrefixLength -eq 24 -and $_.SkipAsSource -and $_.ValidLifetime -le (New-TimeSpan -Hours 1) }} |
    Remove-NetIPAddress -Confirm:$false
""")
        except LanSetupError as exc:
            LOG.warning("Тимчасова адреса %s має обмежений строк дії. Windows не підтвердила її видалення. %s", address, exc)


def is_elevated():
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def relaunch_elevated():
    frozen = getattr(sys, "frozen", False)
    args = sys.argv[1:] if frozen else sys.argv
    command = subprocess.list2cmdline(args) if args else None
    run = ctypes.windll.shell32.ShellExecuteW
    run.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int]
    run.restype = ctypes.c_ssize_t
    # The relaunched executable needs its own extracted files after the parent exits.
    if frozen:
        os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    result = run(None, "runas", sys.executable, command, os.getcwd(), 1)
    if result <= 32:
        raise LanSetupError("Windows не надала права адміністратора. Потрібне підтвердження для додавання тимчасової IP-адреси.")
