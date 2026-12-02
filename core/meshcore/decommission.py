"""Вывод хоста из сети: `decommission` (с очисткой хоста) и `revoke` (без обращения к хосту).

Обе операции — последовательность шагов, каждый идемпотентен; журнал хранит, какие уже выполнены, поэтому повторный
запуск продолжает с места сбоя.

decommission:  purge → registry → revoke → propagate
revoke:        collect → registry → revoke → propagate

* purge     — очистка хоста backend'ом (службы, сетевые объекты, конфигурация, ключи, бинарники) и чтение отпечатков его
              сертификатов. Хост должен быть доступен: иначе `host_unreachable` и ничего не меняется.
* collect   — только чтение отпечатков сертификатов на контроллере. Хост не трогается и может быть недоступен или
              отсутствовать в сети (уже убран `host remove`): для потерянных, скомпрометированных, уничтоженных узлов.
              Хост остаётся «грязным»: если он вернётся в строй, его нужно очистить вручную.
* registry  — хост убирается из конфигурации сети (сеть без него должна оставаться корректной).
* revoke    — отпечатки заносятся в список отозванных (`revoked.json`), файлы хоста на контроллере удаляются.
* propagate — `deploy` оставшихся хостов: новая топология и `pki.blocklist`. Если часть хостов недоступна, отзыв всё
              равно записан и дойдёт до них при следующем `deploy` (результат `partial`).

Отзыв записывается только после удаления хоста из реестра: так `deploy` никогда не раздаёт blocklist с сертификатом хоста,
который ещё числится в сети.

Журнал: $STATE/decommissions/<network>/<host>.json (0600), один на хост. Операция берёт ту же блокировку сети, что и
`deploy`. Фоновый запуск (`--detach`): синхронная часть (`start_detached`) проверяет всё, что можно проверить сразу, и
создаёт журнал в состоянии `pending`; процесс (`run_detached`) выполняет шаги. Журнал, процесс которого исчез,
при чтении помечается `failed` (`process_lost`); повторный запуск команды продолжит с места сбоя.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from meshcore.backends.base import Backend
from meshcore.config import parse_network, validate_name
from meshcore.deployments import ACTIVE, DeploymentStore, _pid_alive, now_iso
from meshcore.errors import MeshError
from meshcore.keys import network_secrets_dir
from meshcore.revocation import add_revocations
from meshcore.state import StateStore, atomic_write

log = logging.getLogger(__name__)

KINDS = ("decommission", "revoke")
STEPS = {"decommission": ("purge", "registry", "revoke", "propagate"),
         "revoke": ("collect", "registry", "revoke", "propagate")}
FINISHED = ("done", "skipped")
START_GRACE_SECONDS = 120  # сколько ждём, пока фоновый процесс запишет свой pid


def _journal_path(root: Path, network: str, host: str) -> Path:
    return root / "decommissions" / validate_name(network) / f"{validate_name(host)}.json"


def _age_seconds(iso: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds()


def save_journal(root: Path, journal: dict[str, Any]) -> None:
    path = _journal_path(root, journal["network"], journal["host"])
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    atomic_write(path, json.dumps(journal, ensure_ascii=False, indent=2), 0o600)


def load_journal(root: Path, network: str, host: str) -> dict[str, Any] | None:
    path = _journal_path(root, network, host)
    if not path.exists():
        return None
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        kind = journal.get("kind", "decommission")
        if kind not in KINDS or set(journal["steps"]) != set(STEPS[kind]):
            raise ValueError
        journal.setdefault("kind", kind)
        journal.setdefault("id", None)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        raise MeshError("state_error", "Журнал вывода хоста из сети повреждён") from None
    if journal["state"] in ACTIVE + ("in_progress",) and not _process_alive(journal):
        journal.update(state="failed", finished_at=journal.get("finished_at") or now_iso(),
                       error={"code": "process_lost", "message": "Процесс операции завершился аварийно"},
                       message="Процесс операции завершился аварийно; повторите команду, она продолжит с места сбоя")
        save_journal(root, journal)
    return journal


def _process_alive(journal: dict[str, Any]) -> bool:
    pid = journal.get("pid")
    if pid is None:  # фоновый процесс ещё не успел записать pid
        return journal["state"] == "pending" and _age_seconds(journal["created_at"]) < START_GRACE_SECONDS
    return _pid_alive(pid)


def _new_journal(kind: str, network: str, host: str, fingerprints: list[str]) -> dict[str, Any]:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return {"id": f"{stamp}-{secrets.token_hex(3)}", "kind": kind, "network": network, "host": host, "state": "pending",
            "message": None, "created_at": now_iso(), "started_at": None, "finished_at": None, "pid": None,
            "fingerprints": fingerprints, "error": None, "steps": {s: {"state": "pending"} for s in STEPS[kind]}}


def payload(journal: dict[str, Any], **extra: Any) -> dict[str, Any]:
    body = {k: journal[k] for k in ("id", "kind", "network", "host", "state", "message", "created_at", "started_at",
                                    "finished_at", "steps")}
    body["revoked"] = journal["fingerprints"]
    if journal.get("error"):
        body["error"] = journal["error"]
    if journal["kind"] == "revoke":
        body["note"] = "Хост не очищен: если он вернётся в строй, удалите с него Core вручную (или добавьте заново и выполните decommission)"
    return {journal["kind"]: {**body, **extra}}


def _cert_files(root: Path, network: str, host: str) -> list[Path]:
    certs = network_secrets_dir(root, network) / "nebula" / "certs"
    return sorted(certs.glob(f"{host}_*.crt")) if certs.is_dir() else []


def _without_host(net: Any, host_name: str) -> dict[str, Any]:
    return {**net.to_dict(), "hosts": [h.to_dict() for h in net.hosts if h.name != host_name]}


# ---- подготовка (синхронная часть) -------------------------------------------------------------
def prepare(store: StateStore, network_name: str, host_name: str, kind: str) -> tuple[dict[str, Any], bool]:
    """Проверки и журнал. Вызывать под блокировкой сети. Возвращает (журнал, ничего_делать_не_нужно)."""
    validate_name(host_name)
    root = store.root
    net = store.load(network_name)
    journal = load_journal(root, network_name, host_name)
    host = net.host(host_name)

    if host is None:
        if journal is not None:
            if journal["state"] == "succeeded":
                journal["message"] = journal["message"] or "Операция уже выполнена"
                return journal, True
            journal.update(state="pending", pid=None, error=None, created_at=now_iso(), finished_at=None)  # продолжить с места сбоя
            save_journal(root, journal)
            return journal, False
        if kind == "revoke" and _cert_files(root, network_name, host_name):
            journal = _new_journal(kind, network_name, host_name, [])
            journal["steps"]["registry"] = {"state": "skipped", "at": now_iso(), "reason": "хоста уже нет в конфигурации сети"}
            save_journal(root, journal)
            return journal, False
        raise MeshError("host_not_found", f"Хост «{host_name}» не найден в сети" +
                        (" и среди выпущенных ему сертификатов" if kind == "revoke" else ""))

    try:
        parse_network(_without_host(net, host_name))
    except MeshError as exc:
        raise MeshError("invalid_config", f"Нельзя убрать хост «{host_name}»: сеть без него станет некорректной",
                        exc.details) from None
    journal = _new_journal(kind, network_name, host_name, journal["fingerprints"] if journal else [])
    save_journal(root, journal)
    return journal, False


# ---- выполнение --------------------------------------------------------------------------------
def execute(store: StateStore, backend: Backend, journal: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Выполняет шаги журнала. Вызывать под блокировкой сети. Возвращает (ответ, код): 0 — выполнено, 3 — нет."""
    root = store.root
    journal.update(state="in_progress", pid=os.getpid(), started_at=journal.get("started_at") or now_iso(), error=None)
    save_journal(root, journal)
    try:
        return _execute(store, backend, journal)
    except MeshError as exc:  # до изменений (например, хост недоступен): фиксируем в журнале и отдаём как ошибку
        journal.update(state="failed", finished_at=now_iso(), error=exc.to_dict(), message=exc.message)
        save_journal(root, journal)
        raise


def _execute(store: StateStore, backend: Backend, journal: dict[str, Any]) -> tuple[dict[str, Any], int]:
    root, kind = store.root, journal["kind"]
    network_name, host_name = journal["network"], journal["host"]
    steps = journal["steps"]

    def finish(state: str, message: str) -> tuple[dict[str, Any], int]:
        journal.update(state=state, message=message, finished_at=now_iso())
        save_journal(root, journal)
        return payload(journal), 0 if state == "succeeded" else 3

    def mark(step: str, state: str, **details: Any) -> None:
        steps[step] = {"state": state, "at": now_iso(), **details}
        save_journal(root, journal)

    first = STEPS[kind][0]
    net = store.load(network_name)

    # 1. очистка хоста (decommission) или чтение отпечатков на контроллере (revoke)
    if steps[first]["state"] not in FINISHED:
        if kind == "decommission":
            if net.host(host_name) is None:
                raise MeshError("host_not_found", f"Хост «{host_name}» не найден в сети")
            check = backend.check_hosts(net.only([host_name]))[0]
            if not check.reachable:
                raise MeshError("host_unreachable", f"Хост «{host_name}» недоступен: ничего не изменено. Верните связь и повторите"
                                " (для потерянного хоста есть `revoke`)", [{"message": check.error}] if check.error else None)
            result = backend.purge_host(net, host_name)
            ok, changed, problem = result.state == "purged", result.changed, result.diagnostic
            fingerprints = result.fingerprints
        else:
            result = backend.certificate_fingerprints(net, host_name)
            ok, changed, problem = result.state == "read", False, result.diagnostic
            fingerprints = result.fingerprints
        journal["fingerprints"] = sorted(set(journal["fingerprints"]) | set(fingerprints))
        if not ok:
            mark(first, "failed", error=problem)
            return finish("failed", "Хост не очищен; конфигурация сети и сертификаты не тронуты. Повторите команду"
                          if kind == "decommission" else "Отпечатки сертификатов не прочитаны; сеть не тронута. Повторите команду")
        mark(first, "done", **({"changed": changed} if kind == "decommission" else {"count": len(fingerprints)}))

    # 2. удаление из реестра
    if steps["registry"]["state"] not in FINISHED:
        def change(data: dict[str, Any]) -> dict[str, Any]:
            return {**data, "hosts": [h for h in data.get("hosts", []) if not (isinstance(h, dict) and h.get("name") == host_name)]}

        try:
            if store.load(network_name).host(host_name) is not None:
                store.update(network_name, change)
        except MeshError as exc:
            mark("registry", "failed", error=exc.to_dict())
            return finish("failed", "Хост не удалён из конфигурации сети. Повторите команду")
        mark("registry", "done")

    # 3. отзыв сертификатов
    if steps["revoke"]["state"] not in FINISHED:
        secrets_dir = network_secrets_dir(root, network_name)
        try:
            added = add_revocations(secrets_dir, host_name, journal["fingerprints"])
            _remove_controller_files(secrets_dir, host_name)
        except (MeshError, OSError) as exc:
            mark("revoke", "failed", error=exc.to_dict() if isinstance(exc, MeshError) else {"message": str(exc)})
            return finish("failed", "Хост удалён из сети, но отзыв сертификатов не записан. Повторите команду")
        mark("revoke", "done", added=len(added))

    # 4. применение на остальных хостах
    try:
        result_deploy = backend.deploy(store.load(network_name))
        ok, detail = result_deploy.state == "succeeded", {"message": result_deploy.message}
    except MeshError as exc:
        ok, detail = False, {"error": exc.to_dict()}
    if not ok:
        mark("propagate", "failed", **detail)
        return finish("partial", "Хост удалён из сети, сертификаты отозваны, но оставшиеся хосты применили новую конфигурацию "
                                 "не полностью. Отзыв дойдёт до них при следующем `deploy` (или повторите команду)")
    mark("propagate", "done")
    return finish("succeeded", "Хост выведен из эксплуатации, сертификаты отозваны" if kind == "decommission"
                  else "Сертификаты хоста отозваны, хост удалён из сети")


def _remove_controller_files(secrets_dir: Path, host: str) -> None:
    """Публичный ключ и выпущенные сертификаты хоста на контроллере больше не нужны (отпечатки уже в списке отозванных)."""
    nebula = secrets_dir / "nebula"
    (nebula / "pub" / f"{host}.pub").unlink(missing_ok=True)
    for cert in (nebula / "certs").glob(f"{host}_*.crt"):  # имена хостов без «_», поэтому чужие файлы не заденем
        cert.unlink(missing_ok=True)


# ---- точки входа --------------------------------------------------------------------------------
def run(store: StateStore, backend: Backend, network_name: str, host_name: str, kind: str) -> tuple[dict[str, Any], int]:
    """Синхронный запуск."""
    with DeploymentStore(store.root).lock(network_name):
        journal, noop = prepare(store, network_name, host_name, kind)
        if noop:
            return payload(journal, already_done=True), 0
        return execute(store, backend, journal)


def start_detached(store: StateStore, network_name: str, host_name: str, kind: str) -> tuple[dict[str, Any], bool]:
    """Синхронная часть фонового запуска: проверки и журнал `pending`. Процесс запускает вызывающий (`run_detached`)."""
    with DeploymentStore(store.root).lock(network_name):  # ранний отказ, если сеть занята
        return prepare(store, network_name, host_name, kind)


def run_detached(store: StateStore, backend: Backend, network_name: str, host_name: str,
                 operation_id: str) -> tuple[dict[str, Any], int]:
    """Фоновый процесс: берёт журнал, созданный `start_detached`, и выполняет его."""
    with DeploymentStore(store.root).lock(network_name):
        journal = load_journal(store.root, network_name, host_name)
        if journal is None or journal["id"] != operation_id or journal["state"] != "pending":
            raise MeshError("operation_not_found", "Операция не найдена или уже запущена")
        return execute(store, backend, journal)


def record_failure(store: StateStore, network_name: str, host_name: str, operation_id: str, exc: MeshError) -> None:
    """Фоновый процесс не смог начать (например, сеть занята): запись об этом остаётся в журнале."""
    journal = load_journal(store.root, network_name, host_name)
    if journal is not None and journal["id"] == operation_id and journal["state"] == "pending":
        journal.update(state="failed", finished_at=now_iso(), error=exc.to_dict(), message=exc.message)
        save_journal(store.root, journal)


def show(store: StateStore, network_name: str, host_name: str) -> dict[str, Any]:
    validate_name(network_name)
    journal = load_journal(store.root, network_name, host_name)
    if journal is None:
        raise MeshError("operation_not_found", f"Для хоста «{host_name}» нет операции вывода из сети")
    return payload(journal)
