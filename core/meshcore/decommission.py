"""Вывод хоста из эксплуатации: порядок шагов, журнал и повторный запуск.

Шаги (каждый идемпотентен; журнал хранит, какие уже выполнены, поэтому повтор продолжает с места сбоя):

1. purge      — очистка хоста backend'ом (службы, сетевые объекты, конфигурация, ключи, бинарники) и чтение
                отпечатков его сертификатов. Хост должен быть доступен: иначе операция не начинается (`host_unreachable`).
2. registry   — хост убирается из конфигурации сети. Сеть без него должна оставаться корректной.
3. revoke     — отпечатки сертификатов заносятся в список отозванных (`revoked.json`), файлы хоста на контроллере удаляются.
4. propagate  — `deploy` оставшихся хостов: новая топология и `pki.blocklist`. Если часть хостов недоступна, отзыв всё равно
                записан и дойдёт до них при следующем `deploy` (результат `partial`).

Отзыв записывается только после очистки хоста и удаления его из реестра: так `deploy` никогда не раздаёт blocklist с
сертификатом хоста, который ещё числится в сети.
Журнал: $STATE/decommissions/<network>/<host>.json (0600). Операция берёт ту же блокировку сети, что и `deploy`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from meshcore.backends.base import Backend
from meshcore.config import parse_network, validate_name
from meshcore.deployments import DeploymentStore, now_iso
from meshcore.errors import MeshError
from meshcore.keys import network_secrets_dir
from meshcore.revocation import add_revocations
from meshcore.state import StateStore, atomic_write

log = logging.getLogger(__name__)

STEPS = ("purge", "registry", "revoke", "propagate")


def _journal_path(root: Path, network: str, host: str) -> Path:
    return root / "decommissions" / validate_name(network) / f"{validate_name(host)}.json"


def _load_journal(root: Path, network: str, host: str) -> dict[str, Any] | None:
    path = _journal_path(root, network, host)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or set(data.get("steps", {})) != set(STEPS):
            raise ValueError
        return data
    except (OSError, ValueError):
        raise MeshError("state_error", "Журнал вывода хоста из эксплуатации повреждён") from None


def _save(root: Path, journal: dict[str, Any]) -> None:
    path = _journal_path(root, journal["network"], journal["host"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, json.dumps(journal, ensure_ascii=False, indent=2), 0o600)


def _new_journal(network: str, host: str, fingerprints: list[str]) -> dict[str, Any]:
    return {"network": network, "host": host, "state": "in_progress", "started_at": now_iso(), "finished_at": None,
            "fingerprints": fingerprints, "steps": {s: {"state": "pending"} for s in STEPS}}


def _payload(journal: dict[str, Any], message: str, **extra: Any) -> dict[str, Any]:
    return {"decommission": {"network": journal["network"], "host": journal["host"], "state": journal["state"],
                             "message": message, "steps": journal["steps"], "revoked": journal["fingerprints"], **extra}}


def decommission(store: StateStore, backend: Backend, network_name: str, host_name: str) -> tuple[dict[str, Any], int]:
    """Возвращает (JSON-ответ, код возврата): 0 — выполнено, 3 — не выполнено или выполнено частично."""
    validate_name(host_name)
    with DeploymentStore(store.root).lock(network_name):
        return _run(store, backend, network_name, host_name)


def _run(store: StateStore, backend: Backend, network_name: str, host_name: str) -> tuple[dict[str, Any], int]:
    root = store.root
    net = store.load(network_name)
    journal = _load_journal(root, network_name, host_name)
    host = net.host(host_name)

    if host is None:
        if journal is None:
            raise MeshError("host_not_found", f"Хост «{host_name}» не найден в сети")
        if journal["state"] == "succeeded":
            return _payload(journal, "Хост уже выведен из эксплуатации", already_decommissioned=True), 0
    else:
        remaining = [h.to_dict() for h in net.hosts if h.name != host_name]
        try:
            parse_network({**net.to_dict(), "hosts": remaining})
        except MeshError as exc:
            raise MeshError("invalid_config", f"Нельзя вывести хост «{host_name}»: сеть без него станет некорректной",
                            exc.details) from None
        check = backend.check_hosts(net.only([host_name]))[0]
        if not check.reachable:
            raise MeshError("host_unreachable", f"Хост «{host_name}» недоступен: ничего не изменено. Верните связь и повторите",
                            [{"message": check.error}] if check.error else None)
        journal = _new_journal(network_name, host_name, journal["fingerprints"] if journal else [])
        _save(root, journal)

    steps = journal["steps"]

    def finish(state: str, message: str) -> tuple[dict[str, Any], int]:
        journal.update(state=state, finished_at=now_iso())
        _save(root, journal)
        return _payload(journal, message), 0 if state == "succeeded" else 3

    def mark(step: str, state: str, **details: Any) -> None:
        steps[step] = {"state": state, "at": now_iso(), **details}
        _save(root, journal)

    # 1. очистка хоста
    if steps["purge"]["state"] != "done":
        purge = backend.purge_host(net, host_name)
        journal["fingerprints"] = sorted(set(journal["fingerprints"]) | set(purge.fingerprints))
        if purge.state != "purged":
            mark("purge", "failed", error=purge.diagnostic)
            return finish("failed", "Хост не очищен; конфигурация сети и сертификаты не тронуты. Повторите команду")
        mark("purge", "done", changed=purge.changed)

    # 2. удаление из реестра
    if steps["registry"]["state"] != "done":
        def change(data: dict[str, Any]) -> dict[str, Any]:
            return {**data, "hosts": [h for h in data.get("hosts", []) if not (isinstance(h, dict) and h.get("name") == host_name)]}

        try:
            store.update(network_name, change)
        except MeshError as exc:
            mark("registry", "failed", error=exc.to_dict())
            return finish("failed", "Хост очищен, но не удалён из конфигурации сети. Повторите команду")
        mark("registry", "done")

    # 3. отзыв сертификатов
    if steps["revoke"]["state"] != "done":
        secrets = network_secrets_dir(root, network_name)
        try:
            added = add_revocations(secrets, host_name, journal["fingerprints"])
            _remove_controller_files(secrets, host_name)
        except (MeshError, OSError) as exc:
            error = exc.to_dict() if isinstance(exc, MeshError) else {"message": str(exc)}
            mark("revoke", "failed", error=error)
            return finish("failed", "Хост удалён из сети, но отзыв сертификатов не записан. Повторите команду")
        mark("revoke", "done", added=len(added))

    # 4. применение на остальных хостах
    try:
        result = backend.deploy(store.load(network_name))
        ok, detail = result.state == "succeeded", {"message": result.message}
    except MeshError as exc:
        ok, detail = False, {"error": exc.to_dict()}
    if not ok:
        mark("propagate", "failed", **detail)
        return finish("partial", "Хост выведен, сертификаты отозваны, но оставшиеся хосты применили новую конфигурацию "
                                 "не полностью. Отзыв дойдёт до них при следующем `deploy` (или повторите команду)")
    mark("propagate", "done")
    return finish("succeeded", "Хост выведен из эксплуатации, сертификаты отозваны")


def _remove_controller_files(secrets_dir: Path, host: str) -> None:
    """Публичный ключ и выпущенные сертификаты хоста на контроллере больше не нужны (отпечатки уже в списке отозванных)."""
    nebula = secrets_dir / "nebula"
    (nebula / "pub" / f"{host}.pub").unlink(missing_ok=True)
    for cert in (nebula / "certs").glob(f"{host}_*.crt"):  # имена хостов без «_», поэтому чужие файлы не заденем
        cert.unlink(missing_ok=True)
