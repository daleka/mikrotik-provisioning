from ipaddress import IPv4Interface
import re


_TOKENS = re.compile(
    r'"(?:\\.|[^"\\])*"|\\(?:\r\n|\r|\n)[ \t]*|#[^\r\n]*|\r\n|'
    r'[^\s"\\#;{}\[\]()]+|.',
    re.DOTALL,
)
_GROUP_END = {"{": "}", "[": "]", "(": ")"}
_COMMAND_END = {";", "\r", "\n", "\r\n"}


def _command_words(source):
    """Yield the top-level words of each command in a conventional RouterOS export."""
    command = []
    word = []
    groups = []
    for match in _TOKENS.finditer(source.removeprefix("\ufeff")):
        token = match[0]
        if token.startswith("#"):
            continue
        if token in _GROUP_END:
            if not groups:
                word.append(token)
            groups.append(_GROUP_END[token])
            continue
        if groups:
            if token == groups[-1]:
                groups.pop()
            continue

        if len(token) > 1 and token.startswith("\\"):
            if not word or word[-1].endswith("="):
                continue
        elif not token.isspace() and token != ";":
            word.append(token)
            continue

        if word:
            command.append("".join(word))
            word.clear()
        if token in _COMMAND_END and command:
            yield command
            command = []
    if word:
        command.append("".join(word))
    if command and not groups:
        yield command


def _literal_address(words):
    parameters = {
        key: value[1:-1] if value.startswith('"') and value.endswith('"') else value
        for key, _, value in (word.partition("=") for word in words)
    }
    for flag in ("disabled", "dynamic"):
        if flag in parameters and parameters[flag].lower() not in {"no", "false", "0"}:
            return None
    try:
        address = IPv4Interface(parameters.get("address", ""))
    except ValueError:
        return None
    ip = address.ip
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved:
        return None
    return address


def static_ipv4_addresses(source: str) -> tuple[IPv4Interface, ...]:
    """Return literal addresses added by enabled top-level IPv4 address commands."""
    addresses = {}
    in_address_menu = False
    for words in _command_words(source):
        if words[0].startswith("/"):
            path = []
            for index, word in enumerate(words[:3]):
                path.extend(part for part in word.split("/") if part)
                if path == ["ip", "address", "add"]:
                    address = _literal_address(words[index + 1:])
                    if address is not None:
                        addresses[address] = None
                    break
            else:
                in_address_menu = path == ["ip", "address"] and all("=" not in word for word in words)
        elif in_address_menu and words[0] == "add":
            address = _literal_address(words[1:])
            if address is not None:
                addresses[address] = None
    return tuple(addresses)
