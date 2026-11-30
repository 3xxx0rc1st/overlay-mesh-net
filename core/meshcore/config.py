"""Загрузка и проверка конфигурации сети (YAML; JSON тоже подходит, это подмножество YAML).

Схема строгая: неизвестные поля — ошибка (опечатки не должны молча игнорироваться).
Секреты в конфигурации запрещены: допускается только путь к SSH-ключу (`ssh.key_file`).
Все найденные ошибки собираются в `details`, чтобы их можно было исправить за один проход.
"""

from __future__ import annotations

import ipaddress
import re
from typing import Any

import yaml

from meshcore.errors import MeshError
from meshcore.models import SCHEMA_VERSION, Host, Network, Role, SshAccess, Transport

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
_USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
# Имена полей, похожие на секреты: pass/password/passwd/passphrase, secret, token, psk, private key
_SECRET_KEY_RE = re.compile(
    r"(^|[_-])(pass|password|passwd|passphrase|secret|token|psk|presharedkey)($|[_-])|private[_-]?key",
    re.IGNORECASE,
)

_TOP_KEYS = {"version", "name", "overlay_cidr", "transport", "nebula", "amneziawg", "hosts"}
_HOST_KEYS = {"name", "address", "roles", "overlay_ip", "awg_ip", "ssh"}
_SSH_KEYS = {"user", "port", "key_file", "become"}
_DEFAULT_AWG_SUBNET = "10.67.0.0/24"


def validate_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise MeshError(
            "invalid_input",
            "Имя должно состоять из строчных латинских букв, цифр и дефисов "
            "(1–32 символа, без дефиса в начале и в конце)",
        )
    return name


def load_yaml(text: str) -> Any:
    """Разбирает YAML/JSON. В сообщение об ошибке не попадает содержимое документа (там могут быть секреты)."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        where = f" (строка {mark.line + 1})" if mark is not None else ""
        problem = getattr(exc, "problem", None) or "синтаксическая ошибка"
        raise MeshError("invalid_config", f"Не удалось разобрать YAML{where}: {problem}") from None


def load_network(text: str) -> Network:
    return parse_network(load_yaml(text))


def dump_network(network: Network) -> str:
    return yaml.safe_dump(network.to_dict(), sort_keys=False, allow_unicode=True)


class _Errors:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    def add(self, path: str, message: str) -> None:
        self.items.append({"path": path, "message": message})

    def raise_if_any(self) -> None:
        if self.items:
            raise MeshError("invalid_config", f"Конфигурация некорректна, найдено ошибок: {len(self.items)}", self.items)


def _join(path: str, key: Any) -> str:
    return f"{path}.{key}" if path else str(key)


def _find_secret_keys(value: Any, path: str, found: list[dict[str, Any]]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            sub = _join(path, key)
            if _SECRET_KEY_RE.search(str(key)):
                found.append({
                    "path": sub,
                    "message": "секреты нельзя хранить в конфигурации: храните их вне её, "
                               "для SSH укажите ssh.key_file (путь к ключу на контроллере)",
                })
            _find_secret_keys(item, sub, found)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _find_secret_keys(item, f"{path}[{i}]", found)


def _unknown(raw: dict, allowed: set[str], path: str, errs: _Errors) -> None:
    for key in raw:
        if key not in allowed:
            errs.add(_join(path, key), "неизвестное поле")


def _port(value: Any, path: str, errs: _Errors) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        errs.add(path, "порт должен быть целым числом от 1 до 65535")
        return None
    return value


def _mtu(value: Any, path: str, errs: _Errors) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 576 <= value <= 9000:
        errs.add(path, "MTU должен быть целым числом от 576 до 9000")
        return None
    return value


def _network(value: Any, path: str, errs: _Errors) -> ipaddress.IPv4Network | None:
    try:
        net = ipaddress.ip_network(value, strict=True) if isinstance(value, str) else None
    except ValueError as exc:
        errs.add(path, f"некорректная подсеть: {exc}")
        return None
    if net is None or net.version != 4 or net.prefixlen > 30:
        errs.add(path, "ожидается IPv4-подсеть вида 100.64.0.0/16 (префикс не длиннее /30)")
        return None
    return net  # type: ignore[return-value]


def _host_ip(value: Any, net: ipaddress.IPv4Network | None, path: str, errs: _Errors) -> str | None:
    try:
        ip = ipaddress.ip_address(value) if isinstance(value, str) else None
    except ValueError:
        ip = None
    if ip is None or ip.version != 4:
        errs.add(path, "ожидается IPv4-адрес")
        return None
    if net is not None and (ip not in net or ip in (net.network_address, net.broadcast_address)):
        errs.add(path, f"адрес должен принадлежать подсети {net} и не быть её сетевым или широковещательным адресом")
        return None
    return str(ip)


def _address(value: Any, path: str, errs: _Errors) -> str | None:
    if not isinstance(value, str) or not value:
        errs.add(path, "ожидается IP-адрес или DNS-имя")
        return None
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        # строка из цифр и точек, не ставшая IP, — это опечатка в адресе, а не DNS-имя
        if re.fullmatch(r"[0-9.]+", value) or not _HOSTNAME_RE.fullmatch(value):
            errs.add(path, "некорректный IP-адрес или DNS-имя")
            return None
        return value.lower()
    if ip.is_unspecified or ip.is_multicast:
        errs.add(path, "адрес не может быть неопределённым или многоадресным")
        return None
    return str(ip)


def _ssh(raw: Any, path: str, errs: _Errors) -> SshAccess:
    if raw is None:
        return SshAccess()
    if not isinstance(raw, dict):
        errs.add(path, "ожидается объект с полями user, port, key_file, become")
        return SshAccess()
    _unknown(raw, _SSH_KEYS, path, errs)
    user = raw.get("user", "root")
    if not isinstance(user, str) or not _USER_RE.fullmatch(user):
        errs.add(_join(path, "user"), "некорректное имя пользователя")
        user = "root"
    port = _port(raw["port"], _join(path, "port"), errs) if "port" in raw else 22
    key_file = raw.get("key_file")
    if key_file is not None and (
        not isinstance(key_file, str) or not key_file.strip()
        or any(ch in key_file for ch in ("\n", "\0", "{{", "{%", "{#"))
    ):
        errs.add(_join(path, "key_file"), "ожидается путь к файлу ключа на контроллере (без переводов строк и шаблонных конструкций)")
        key_file = None
    become = raw.get("become", user != "root")
    if not isinstance(become, bool):
        errs.add(_join(path, "become"), "ожидается true или false")
        become = user != "root"
    return SshAccess(user=user, port=port or 22, key_file=key_file, become=become)


def _roles(raw: Any, path: str, errs: _Errors) -> tuple[Role, ...]:
    if raw is None:
        return (Role.NODE,)
    if not isinstance(raw, list) or not raw:
        errs.add(path, "ожидается непустой список ролей: lighthouse, relay, node")
        return (Role.NODE,)
    roles: list[Role] = []
    for i, item in enumerate(raw):
        try:
            role = Role(item)
        except ValueError:
            errs.add(f"{path}[{i}]", "неизвестная роль (допустимо: lighthouse, relay, node)")
            continue
        if role in roles:
            errs.add(f"{path}[{i}]", "роль указана повторно")
            continue
        roles.append(role)
    return tuple(roles) or (Role.NODE,)


def _host(
    raw: Any, path: str, overlay: ipaddress.IPv4Network | None,
    awg: ipaddress.IPv4Network | None, transport: Transport, errs: _Errors,
) -> Host | None:
    if not isinstance(raw, dict):
        errs.add(path, "ожидается объект с описанием хоста")
        return None
    _unknown(raw, _HOST_KEYS, path, errs)
    before = len(errs.items)

    name = raw.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        errs.add(_join(path, "name"), "имя хоста: строчные латинские буквы, цифры и дефисы, 1–32 символа")
        name = None
    address = _address(raw.get("address"), _join(path, "address"), errs) if "address" in raw else None
    if "address" not in raw:
        errs.add(_join(path, "address"), "обязательное поле")
    overlay_ip = _host_ip(raw.get("overlay_ip"), overlay, _join(path, "overlay_ip"), errs) if "overlay_ip" in raw else None
    if "overlay_ip" not in raw:
        errs.add(_join(path, "overlay_ip"), "обязательное поле")

    awg_ip = None
    if transport is Transport.AMNEZIAWG:
        if "awg_ip" not in raw:
            errs.add(_join(path, "awg_ip"), "обязательное поле при transport=amneziawg")
        else:
            awg_ip = _host_ip(raw["awg_ip"], awg, _join(path, "awg_ip"), errs)
    elif "awg_ip" in raw:
        errs.add(_join(path, "awg_ip"), "не используется при transport=direct")

    roles = _roles(raw.get("roles"), _join(path, "roles"), errs)
    ssh = _ssh(raw.get("ssh"), _join(path, "ssh"), errs)

    if len(errs.items) > before or name is None or address is None or overlay_ip is None:
        return None
    return Host(name=name, address=address, roles=roles, overlay_ip=overlay_ip, awg_ip=awg_ip, ssh=ssh)


def _check_unique(hosts: list[tuple[int, Host]], errs: _Errors) -> None:
    for field in ("name", "address", "overlay_ip", "awg_ip"):
        seen: dict[str, int] = {}
        for idx, host in hosts:
            value = getattr(host, field)
            if value is None:
                continue
            if value in seen:
                errs.add(f"hosts[{idx}].{field}", f"значение «{value}» уже используется хостом hosts[{seen[value]}]")
            else:
                seen[value] = idx


def parse_network(data: Any) -> Network:
    """Проверяет структуру и содержимое конфигурации и возвращает модель сети."""
    if not isinstance(data, dict):
        raise MeshError("invalid_config", "Конфигурация должна быть YAML/JSON-объектом верхнего уровня")

    secrets: list[dict[str, Any]] = []
    _find_secret_keys(data, "", secrets)
    if secrets:
        raise MeshError("secret_in_config", "В конфигурации найдены поля, похожие на секреты", secrets)

    errs = _Errors()
    _unknown(data, _TOP_KEYS, "", errs)

    if data.get("version") != SCHEMA_VERSION or isinstance(data.get("version"), bool):
        errs.add("version", f"поддерживается только версия схемы {SCHEMA_VERSION}")

    name = data.get("name")
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        errs.add("name", "имя сети: строчные латинские буквы, цифры и дефисы, 1–32 символа")
        name = None

    overlay = _network(data.get("overlay_cidr"), "overlay_cidr", errs) if "overlay_cidr" in data else None
    if "overlay_cidr" not in data:
        errs.add("overlay_cidr", "обязательное поле")

    try:
        transport = Transport(data.get("transport", Transport.AMNEZIAWG.value))
    except ValueError:
        errs.add("transport", "допустимо: amneziawg, direct")
        transport = Transport.AMNEZIAWG

    nebula_port, nebula_mtu, awg_mtu = 4242, 1300, 1420
    nebula = data.get("nebula")
    if nebula is not None:
        if not isinstance(nebula, dict):
            errs.add("nebula", "ожидается объект с полем port")
        else:
            _unknown(nebula, {"port", "mtu"}, "nebula", errs)
            if "port" in nebula:
                nebula_port = _port(nebula["port"], "nebula.port", errs) or 4242
            if "mtu" in nebula:
                nebula_mtu = _mtu(nebula["mtu"], "nebula.mtu", errs) or nebula_mtu

    awg_port, awg_subnet_raw = 51820, _DEFAULT_AWG_SUBNET
    awg_section = data.get("amneziawg")
    if awg_section is not None:
        if not isinstance(awg_section, dict):
            errs.add("amneziawg", "ожидается объект с полями port, subnet")
        else:
            _unknown(awg_section, {"port", "subnet", "mtu"}, "amneziawg", errs)
            if "port" in awg_section:
                awg_port = _port(awg_section["port"], "amneziawg.port", errs) or 51820
            if "mtu" in awg_section:
                awg_mtu = _mtu(awg_section["mtu"], "amneziawg.mtu", errs) or awg_mtu
            awg_subnet_raw = awg_section.get("subnet", _DEFAULT_AWG_SUBNET)
    awg = _network(awg_subnet_raw, "amneziawg.subnet", errs)
    if transport is Transport.AMNEZIAWG and overlay is not None and awg is not None and overlay.overlaps(awg):
        errs.add("amneziawg.subnet", f"подсеть пересекается с overlay_cidr {overlay}")

    if transport is Transport.AMNEZIAWG and nebula_mtu > awg_mtu - 60:
        errs.add("nebula.mtu", f"Nebula идёт внутри AmneziaWG: mtu не должен превышать amneziawg.mtu - 60 ({awg_mtu - 60})")

    raw_hosts = data.get("hosts")
    parsed: list[tuple[int, Host]] = []
    if not isinstance(raw_hosts, list):
        errs.add("hosts", "ожидается список хостов")
    else:
        for idx, raw in enumerate(raw_hosts):
            host = _host(raw, f"hosts[{idx}]", overlay, awg, transport, errs)
            if host is not None:
                parsed.append((idx, host))
        _check_unique(parsed, errs)
        if len(raw_hosts) < 2:
            errs.add("hosts", "нужно минимум два хоста")
        if len(parsed) == len(raw_hosts) and not any(h.has_role(Role.LIGHTHOUSE) for _, h in parsed):
            errs.add("hosts", "нужен минимум один хост с ролью lighthouse")

    errs.raise_if_any()
    assert name is not None and overlay is not None and awg is not None
    return Network(
        name=name,
        overlay_cidr=str(overlay),
        hosts=tuple(h for _, h in parsed),
        transport=transport,
        nebula_port=nebula_port,
        awg_port=awg_port,
        awg_subnet=str(awg),
        nebula_mtu=nebula_mtu,
        awg_mtu=awg_mtu,
    )
