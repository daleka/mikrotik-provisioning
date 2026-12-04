from dataclasses import dataclass
from ipaddress import IPv4Interface
import re


_TOKENS = re.compile(
    r'"(?:\\.|[^"\\])*"|\\(?:\r\n|\r|\n)[ \t]*|#[^\r\n]*|\r\n|'
    r'[^\s"\\#;{}\[\]()]+|.',
    re.DOTALL,
)
_GROUP_END = {"{": "}", "[": "]", "(": ")"}
_COMMAND_END = {";", "\r", "\n", "\r\n"}
_NUMBER_SUFFIX = re.compile(r"[0-9]+\Z")


class IdentityConfigError(ValueError):
    pass


@dataclass(frozen=True)
class NumberedIdentity:
    prefix: str
    number: int
    width: int
    _start: int
    _end: int

    def replace(self, source: str, name: str) -> str:
        digits = name[len(self.prefix):]
        if not name.startswith(self.prefix) or _NUMBER_SUFFIX.fullmatch(digits) is None:
            raise IdentityConfigError("Ім’я роутера має зберігати початковий префікс і закінчуватися цифрами.")
        if len(name) > 64:
            raise IdentityConfigError("Ім’я роутера має містити щонайбільше 64 символи.")
        if source[self._start:self._end] != str(self.number).zfill(self.width):
            raise IdentityConfigError("Рядок з іменем роутера змінився після читання .rsc.")
        return source[:self._start] + digits + source[self._end:]


@dataclass(frozen=True)
class _Word:
    text: str
    start: int
    end: int


def _joined_word(parts):
    return _Word("".join(part[0] for part in parts), parts[0].start(), parts[-1].end())


def _command_words(source):
    """Yield the top-level words of each command in a conventional RouterOS export."""
    command = []
    word = []
    groups = []
    for match in _TOKENS.finditer(source, int(source.startswith("\ufeff"))):
        token = match[0]
        if token.startswith("#"):
            continue
        if token in _GROUP_END:
            if not groups:
                word.append(match)
            groups.append(_GROUP_END[token])
            continue
        if groups:
            if token == groups[-1]:
                groups.pop()
                if not groups:
                    word.append(match)
            continue

        if len(token) > 1 and token.startswith("\\"):
            if not word or word[-1][0].endswith("="):
                continue
        elif not token.isspace() and token != ";":
            word.append(match)
            continue

        if word:
            command.append(_joined_word(word))
            word.clear()
        if token in _COMMAND_END and command:
            yield command
            command = []
    if word:
        command.append(_joined_word(word))
    if command and not groups:
        yield command


def _menu_arguments(source, menu, verb):
    full_path = (*menu, verb)
    in_menu = False
    for words in _command_words(source):
        first_word = words[0].text
        if first_word.startswith("/"):
            path = []
            for index, word in enumerate(words[:len(full_path)]):
                path.extend(part for part in word.text.split("/") if part)
                if tuple(path) == full_path:
                    yield words[index + 1:]
                    break
            else:
                in_menu = tuple(path) == menu and all("=" not in word.text for word in words)
        elif in_menu and first_word == verb:
            yield words[1:]


def _identity_name_words(source):
    return [
        word
        for words in _menu_arguments(source, ("system", "identity"), "set")
        for word in words if word.text.startswith("name=")
    ]


def override_identity_name(source, quoted_name):
    assignment = f"name={quoted_name}"
    for word in reversed(_identity_name_words(source)):
        source = source[:word.start] + assignment + source[word.end:]
    # Apply the selected name even if there was no top-level identity command.
    return source + f"\n\n/system/identity/set {assignment}\n"


def numbered_identity(source: str) -> NumberedIdentity | None:
    """Find an explicit, numbered identity in a top-level static RouterOS export."""
    names = _identity_name_words(source)
    for word in names:
        name = word.text.removeprefix("name=")
        quoted = name.startswith('"') and name.endswith('"')
        literal = name[1:-1] if quoted else name
        if any(character in literal for character in '\\$"\r\n[]{}()'):
            continue
        digits = _NUMBER_SUFFIX.search(literal)
        if digits is None:
            continue
        if len(names) != 1:
            raise IdentityConfigError("У .rsc кілька команд змінюють ім’я роутера. Для нумерації залиште одне ім’я в System > Identity.")
        end = word.end - int(quoted)
        width = len(digits[0])
        return NumberedIdentity(literal[:digits.start()], int(digits[0]), width, end - width, end)
    return None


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
    for words in _menu_arguments(source, ("ip", "address"), "add"):
        address = _literal_address(word.text for word in words)
        if address is not None:
            addresses[address] = None
    return tuple(addresses)
