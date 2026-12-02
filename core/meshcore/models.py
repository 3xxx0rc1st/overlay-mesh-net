"""Модели сети. Только данные: без Ansible, SSH, Docker и ввода-вывода."""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
from typing import Any, Iterable

SCHEMA_VERSION = 1


class Role(str, Enum):
    LIGHTHOUSE = "lighthouse"
    RELAY = "relay"
    NODE = "node"


class Transport(str, Enum):
    # Nebula работает поверх обфусцированного AmneziaWG-underlay (как в lab/)
    AMNEZIAWG = "amneziawg"
    # Nebula напрямую, без AmneziaWG
    DIRECT = "direct"


@dataclass(frozen=True)
class SshAccess:
    """Как подключаться к хосту. Секретов здесь нет: только путь к ключу на контроллере."""

    user: str = "root"
    port: int = 22
    key_file: str | None = None
    become: bool = False

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"user": self.user, "port": self.port}
        if self.key_file is not None:
            data["key_file"] = self.key_file
        data["become"] = self.become
        return data


@dataclass(frozen=True)
class Host:
    name: str
    address: str
    roles: tuple[Role, ...]
    overlay_ip: str
    awg_ip: str | None = None
    ssh: SshAccess = SshAccess()

    def has_role(self, role: Role) -> bool:
        return role in self.roles

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "name": self.name,
            "address": self.address,
            "roles": [r.value for r in self.roles],
            "overlay_ip": self.overlay_ip,
        }
        if self.awg_ip is not None:
            data["awg_ip"] = self.awg_ip
        data["ssh"] = self.ssh.to_dict()
        return data


@dataclass(frozen=True)
class Network:
    name: str
    overlay_cidr: str
    hosts: tuple[Host, ...]
    transport: Transport = Transport.AMNEZIAWG
    nebula_port: int = 4242
    awg_port: int = 51820
    awg_subnet: str = "10.67.0.0/24"
    nebula_mtu: int = 1300
    awg_mtu: int = 1420

    def host(self, name: str) -> Host | None:
        return next((h for h in self.hosts if h.name == name), None)

    def only(self, names: "Iterable[str]") -> "Network":
        """Та же сеть, но только с указанными хостами. Для операций над частью хостов (не для сохранения: не проверяется)."""
        wanted = set(names)
        return replace(self, hosts=tuple(h for h in self.hosts if h.name in wanted))

    def with_role(self, role: Role) -> tuple[Host, ...]:
        return tuple(h for h in self.hosts if h.has_role(role))

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": SCHEMA_VERSION,
            "name": self.name,
            "overlay_cidr": self.overlay_cidr,
            "transport": self.transport.value,
            "nebula": {"port": self.nebula_port, "mtu": self.nebula_mtu},
            "amneziawg": {"port": self.awg_port, "subnet": self.awg_subnet, "mtu": self.awg_mtu},
            "hosts": [h.to_dict() for h in self.hosts],
        }
