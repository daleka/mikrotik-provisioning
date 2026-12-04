import base64
from contextlib import contextmanager
import ctypes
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
LOG = logging.getLogger("mikrotik")


class LanSetupError(Exception):
    pass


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
        raise LanSetupError("Під’єднайте кабель до Ethernet-порту ПК і LAN-порту ввімкненого MikroTik та запустіть програму знову.")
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
        raise LanSetupError(f"Підключено кілька Ethernet-адаптерів ({names}). Залиште підключеним лише кабель до MikroTik і запустіть програму знову.")
    adapter, = candidates
    if any(
        not address["SkipAsSource"] and factory in IPv4Interface(
            f'{address["IPAddress"]}/{address["PrefixLength"]}'
        ).network for address in adapter["addresses"]
    ):
        return None
    if adapter["dhcp"] != "Disabled":
        raise LanSetupError(f"На адаптері {adapter['name']} увімкнено DHCP. Для тимчасової IP-адреси потрібен Ethernet-адаптер зі статичною IPv4.")
    return adapter["index"], adapter["name"]


@contextmanager
def temporary_address(adapter, after_host=None):
    index, name = adapter
    index = int(index)
    candidates = tuple(address for address in TEMPORARY_ADDRESSES if address != after_host)
    address_list = ", ".join(f"'{address}'" for address in candidates)
    address = _powershell(f"""
$ip = Get-NetIPInterface -InterfaceIndex {index} -AddressFamily IPv4 -PolicyStore ActiveStore
if ($ip.Dhcp -ne 'Disabled') {{
    throw 'Для цього Ethernet-адаптера ввімкнено DHCP. Тимчасову адресу не додано.'
}}
$used = (Get-NetIPAddress -AddressFamily IPv4 -PolicyStore ActiveStore).IPAddress
$address = @({address_list}) |
    Where-Object {{ $_ -notin $used }} | Select-Object -First 1
if (-not $address) {{
    throw 'Windows уже використовує всі передбачені тимчасові адреси в мережі MikroTik.'
}}
$lifetime = New-TimeSpan -Hours 1
New-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PrefixLength 24 -AddressFamily IPv4 `
    -PolicyStore ActiveStore -SkipAsSource $true -PreferredLifetime $lifetime -ValidLifetime $lifetime -Confirm:$false | Out-Null
try {{
    for ($attempt = 0; $attempt -lt 20; $attempt++) {{
        $state = (Get-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PolicyStore ActiveStore).AddressState
        if ($state -eq 'Preferred') {{
            $address
            return
        }}
        if ($state -ne 'Tentative') {{
            break
        }}
        Start-Sleep -Milliseconds 500
    }}
    throw 'Windows не змогла активувати тимчасову IP-адресу. Перевірте кабель і перезапустіть програму.'
}} catch {{
    Remove-NetIPAddress -InterfaceIndex {index} -IPAddress $address -PolicyStore ActiveStore -Confirm:$false -ErrorAction SilentlyContinue
    throw
}}
""")
    if address not in candidates:
        raise LanSetupError("Windows не підтвердила додавання тимчасової IP-адреси.")
    LOG.info("Windows · %s · додано тимчасову IPv4-адресу %s/24.", name, address)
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
        else:
            LOG.info("Windows · тимчасову IPv4-адресу %s прибрано.", address)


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
