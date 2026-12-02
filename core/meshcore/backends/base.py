"""Общий интерфейс взаимодействия с инфраструктурой.

Ядро (модели, конфигурация, CLI) знает только этот интерфейс. Реальные хосты (Ansible) и лаборатория
(netns в Docker) — две его реализации; логика запуска Ansible в моделях не живёт.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Protocol, Sequence

from meshcore.models import Network


@dataclass(frozen=True)
class Requirement:
    """Одна проверка системных требований хоста (ОС, root/sudo, python, tun, ...)."""

    name: str
    ok: bool
    detail: str = ""


@dataclass(frozen=True)
class HostCheck:
    host: str
    reachable: bool  # SSH-подключение удалось
    requirements: tuple[Requirement, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.reachable and all(r.ok for r in self.requirements)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["ok"] = self.ok
        return data


@dataclass(frozen=True)
class HostStatus:
    host: str
    # running | degraded | stopped | unreachable | unknown
    state: str
    services: dict[str, str] = field(default_factory=dict)  # {"nebula": "active", "amneziawg": "active"}
    peers: dict[str, bool] = field(default_factory=dict)  # достижимость остальных хостов по overlay
    details: dict[str, Any] = field(default_factory=dict)  # handshakes, cert_not_after, ...
    diagnostic: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NetworkStatus:
    network: str
    state: str  # running | degraded | stopped | unknown
    observed_at: str  # ISO 8601, UTC
    hosts: tuple[HostStatus, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "state": self.state,
            "observed_at": self.observed_at,
            "hosts": [h.to_dict() for h in self.hosts],
        }


@dataclass(frozen=True)
class DeployResult:
    network: str
    state: str  # succeeded | failed
    hosts: tuple[HostStatus, ...] = ()
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "state": self.state,
            "message": self.message,
            "hosts": [h.to_dict() for h in self.hosts],
        }


@dataclass(frozen=True)
class HostOperation:
    """Итог операции `down` для одного хоста."""

    host: str
    state: str  # stopped | failed | unreachable
    services: dict[str, str] = field(default_factory=dict)  # stopped | not_installed | failed | n/a
    changed: bool = False
    diagnostic: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DownResult:
    network: str
    state: str  # succeeded | partial | failed
    hosts: tuple[HostOperation, ...] = ()
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"network": self.network, "state": self.state, "message": self.message,
                "hosts": [h.to_dict() for h in self.hosts]}


@dataclass(frozen=True)
class PurgeResult:
    """Итог очистки хоста при выводе из эксплуатации. `fingerprints` — отпечатки его сертификатов для отзыва."""

    host: str
    state: str  # purged | failed | unreachable
    changed: bool = False
    fingerprints: tuple[str, ...] = ()
    diagnostic: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "fingerprints": list(self.fingerprints)}


@dataclass(frozen=True)
class FingerprintResult:
    """Отпечатки сертификатов, выпущенных хосту (читаются на контроллере, к хосту backend не подключается)."""

    host: str
    state: str  # read | failed
    fingerprints: tuple[str, ...] = ()
    diagnostic: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "fingerprints": list(self.fingerprints)}


class Backend(Protocol):
    """Что ядро требует от способа управления инфраструктурой."""

    def check_hosts(self, network: Network) -> list[HostCheck]:
        """Проверить SSH-доступность и системные требования хостов. Ничего не меняет."""
        ...

    def deploy(self, network: Network, *, dry_run: bool = False) -> DeployResult:
        """Идемпотентно привести хосты к описанной конфигурации. `dry_run` не вносит изменений."""
        ...

    def status(self, network: Network) -> NetworkStatus:
        """Фактическое состояние сети, снятое с хостов в момент вызова."""
        ...

    def topology(self, network: Network) -> dict[str, Any]:
        """Топология: узлы и связи в JSON-совместимом виде."""
        ...

    def down(self, network: Network, hosts: Sequence[str] | None = None) -> DownResult:
        """Остановить службы Core (без удаления конфигурации) на указанных хостах или на всех. Идемпотентно."""
        ...

    def purge_host(self, network: Network, host: str) -> PurgeResult:
        """Полностью очистить хост от Core (службы, сетевые объекты, конфигурация, ключи, бинарники). Идемпотентно.

        Отзыв сертификатов, правка реестра и применение на остальных хостах — дело ядра, не backend'а.
        """
        ...

    def certificate_fingerprints(self, network: Network, host: str) -> FingerprintResult:
        """Отпечатки всех сертификатов Nebula, выпущенных хосту. Хост может отсутствовать в `network` и быть недоступным."""
        ...
