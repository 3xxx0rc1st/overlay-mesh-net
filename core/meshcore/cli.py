"""CLI Core: единственный интерфейс для внешних модулей (в том числе API).

Правила: в stdout — ровно один JSON-документ; логи — только в stderr (с маскированием секретов);
данные для команд читаются из файла или из stdin (`--file -`), а не из аргументов командной строки.
Код возврата: 0 — успех, 2 — ожидаемая ошибка (JSON с полем error), 3 — операция выполнена, но результат
отрицательный (check не пройден, deploy не удался), 1 — непредвиденная ошибка.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from meshcore import CONTRACT_VERSION, __version__
from meshcore.backends import BACKEND_NAMES, get_backend
from meshcore.config import load_yaml, parse_network, validate_name
from meshcore import decommission as lifecycle
from meshcore.deployments import DeploymentStore, now_iso
from meshcore.errors import MeshError
from meshcore.models import Network
from meshcore.redact import setup_logging
from meshcore.state import StateStore

MAX_INPUT_BYTES = 1024 * 1024
log = logging.getLogger("meshcore.cli")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise MeshError("invalid_input", message)


def emit(payload: dict[str, Any]) -> None:
    json.dump({"contract_version": CONTRACT_VERSION, **payload}, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _read_input(path: str) -> str:
    try:
        if path == "-":
            text = sys.stdin.read(MAX_INPUT_BYTES + 1)
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read(MAX_INPUT_BYTES + 1)
    except OSError as exc:
        raise MeshError("invalid_input", f"Не удалось прочитать входной файл: {exc.strerror}") from None
    except UnicodeDecodeError:
        raise MeshError("invalid_input", "Входные данные должны быть в кодировке UTF-8") from None
    if len(text) > MAX_INPUT_BYTES:
        raise MeshError("invalid_input", "Входные данные слишком велики (максимум 1 МиБ)")
    return text


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="meshcore", description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", action="version", version=f"meshcore {__version__}")
    parser.add_argument("--state-dir", help="каталог состояния (по умолчанию $MESHCORE_STATE_DIR или ~/.local/state/meshcore)")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробные логи в stderr")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    p = sub.add_parser("validate", help="проверить конфигурацию сети, ничего не сохраняя")
    p.add_argument("--file", required=True, metavar="PATH|-", help="YAML/JSON-файл или - для stdin")

    net = sub.add_parser("network", help="управление конфигурациями сетей").add_subparsers(
        dest="action", required=True, parser_class=_Parser)
    p = net.add_parser("create", help="сохранить новую сеть")
    p.add_argument("--file", required=True, metavar="PATH|-")
    net.add_parser("list", help="список сетей")
    p = net.add_parser("show", help="показать конфигурацию сети")
    p.add_argument("name")
    p = net.add_parser("delete", help="удалить конфигурацию (развёрнутые сервисы на хостах не затрагиваются)")
    p.add_argument("name")

    host = sub.add_parser("host", help="управление хостами сети").add_subparsers(
        dest="action", required=True, parser_class=_Parser)
    p = host.add_parser("add", help="добавить хост (объект хоста из схемы конфигурации)")
    p.add_argument("network")
    p.add_argument("--file", required=True, metavar="PATH|-")
    p = host.add_parser("remove", help="убрать хост из конфигурации (сервисы на самом хосте не удаляются)")
    p.add_argument("network")
    p.add_argument("host")

    for name, text in (("check", "проверить SSH-доступность и системные требования хостов"),
                       ("status", "фактическое состояние сети"),
                       ("topology", "топология сети")):
        p = sub.add_parser(name, help=text)
        p.add_argument("network")
        p.add_argument("--backend", choices=BACKEND_NAMES, default="ansible")
    p = sub.add_parser("deploy", help="развернуть сеть на хостах (идемпотентно)")
    p.add_argument("network")
    p.add_argument("--backend", choices=BACKEND_NAMES, default="ansible")
    p.add_argument("--dry-run", action="store_true", help="пробный прогон без изменений на хостах")
    p.add_argument("--detach", action="store_true", help="запустить в фоне и сразу вернуть идентификатор развёртывания")
    p.add_argument("--deployment-id", help=argparse.SUPPRESS)

    p = sub.add_parser("down", help="остановить службы Core без удаления конфигурации (на всех хостах или на выбранных)")
    p.add_argument("network")
    p.add_argument("--host", action="append", metavar="HOST", help="только этот хост (можно повторять)")
    p.add_argument("--backend", choices=BACKEND_NAMES, default="ansible")
    for name, text in (("decommission", "полностью вывести доступный хост: очистка, отзыв сертификатов, удаление из сети"),
                       ("revoke", "отозвать сертификаты и убрать хост из сети, не обращаясь к хосту (потерян, скомпрометирован)")):
        p = sub.add_parser(name, help=text)
        p.add_argument("network")
        p.add_argument("host")
        p.add_argument("--backend", choices=BACKEND_NAMES, default="ansible")
        p.add_argument("--detach", action="store_true", help="запустить в фоне; ход смотреть командой `operation show`")
        p.add_argument("--operation-id", help=argparse.SUPPRESS)
    op = sub.add_parser("operation", help="ход вывода хоста из сети (decommission, revoke)").add_subparsers(
        dest="action", required=True, parser_class=_Parser)
    p = op.add_parser("show", help="состояние и шаги последней операции над хостом")
    p.add_argument("network")
    p.add_argument("host")

    dep = sub.add_parser("deployment", help="записи о развёртываниях").add_subparsers(
        dest="action", required=True, parser_class=_Parser)
    p = dep.add_parser("list", help="развёртывания сети, новые первыми")
    p.add_argument("network")
    p = dep.add_parser("show", help="статус развёртывания (по умолчанию последнего)")
    p.add_argument("network")
    p.add_argument("deployment_id", nargs="?", default="latest")
    return parser


def _host_add(store: StateStore, network: str, payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise MeshError("invalid_input", "Ожидается объект с описанием хоста")

    def change(data: dict[str, Any]) -> dict[str, Any]:
        if any(isinstance(h, dict) and h.get("name") == payload.get("name") for h in data.get("hosts", [])):
            raise MeshError("host_exists", f"Хост «{payload.get('name')}» уже есть в сети")
        return {**data, "hosts": [*data.get("hosts", []), payload]}

    net = store.update(network, change)
    host = net.host(str(payload.get("name")))
    return {"network": net.to_dict(), "host": host.to_dict() if host else None}


def _host_remove(store: StateStore, network: str, name: str) -> dict[str, Any]:
    validate_name(name)

    def change(data: dict[str, Any]) -> dict[str, Any]:
        hosts = data.get("hosts", [])
        rest = [h for h in hosts if not (isinstance(h, dict) and h.get("name") == name)]
        if len(rest) == len(hosts):
            raise MeshError("host_not_found", f"Хост «{name}» не найден в сети")
        return {**data, "hosts": rest}

    try:
        net = store.update(network, change)
    except MeshError as exc:
        if exc.code == "invalid_config":
            raise MeshError("invalid_config", f"Нельзя убрать хост «{name}»: сеть станет некорректной", exc.details) from None
        raise
    return {"network": net.to_dict(), "removed": name}


def _finish(record: dict[str, Any], ds: DeploymentStore, **changes: Any) -> None:
    record.update(finished_at=now_iso(), **changes)
    ds.save(record)


def _deploy(store: StateStore, net: Network, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    ds = DeploymentStore(store.root)
    if args.detach:
        with ds.lock(net.name):  # ранний отказ, если развёртывание уже идёт
            pass
        record = ds.create(net.name, dry_run=args.dry_run)
        logs = store.root / "logs"
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(logs / f"{record['id']}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(
            [str(Path(__file__).resolve().parents[1])] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])))
        cmd = [sys.executable, "-m", "meshcore", "--state-dir", str(store.root), "deploy", net.name,
               "--backend", args.backend, "--deployment-id", record["id"]] + (["--dry-run"] if args.dry_run else [])
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=env, start_new_session=True)
        finally:
            os.close(fd)
        record["pid"] = proc.pid
        ds.save(record)
        return {"deployment": record}, 0

    record = ds.get(net.name, args.deployment_id) if args.deployment_id else None
    try:
        with ds.lock(net.name):
            return _run_deploy(ds, store, net, args, record)
    except MeshError as exc:
        if exc.code == "deployment_in_progress" and record is not None:
            _finish(record, ds, state="failed", error=exc.to_dict())
        raise


def _run_deploy(ds: DeploymentStore, store: StateStore, net: Network, args: argparse.Namespace,
                record: dict[str, Any] | None) -> tuple[dict[str, Any], int]:
    if record is None:
        record = ds.create(net.name, dry_run=args.dry_run)
    record.update(state="running", started_at=now_iso(), pid=os.getpid())
    ds.save(record)
    try:
        result = get_backend(args.backend, store.root).deploy(net, dry_run=args.dry_run)
    except MeshError as exc:
        _finish(record, ds, state="failed", error=exc.to_dict())
        raise
    except Exception:
        _finish(record, ds, state="failed", error={"code": "internal_error", "message": "Непредвиденная ошибка"})
        raise
    _finish(record, ds, state=result.state, result=result.to_dict())
    return {"deployment": record}, 0 if result.state == "succeeded" else 3


def _lifecycle(store: StateStore, args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.operation_id:  # фоновый процесс
        try:
            return lifecycle.run_detached(store, get_backend(args.backend, store.root), args.network, args.host, args.operation_id)
        except MeshError as exc:
            lifecycle.record_failure(store, args.network, args.host, args.operation_id, exc)
            raise
    if not args.detach:
        return lifecycle.run(store, get_backend(args.backend, store.root), args.network, args.host, args.command)

    journal, noop = lifecycle.start_detached(store, args.network, args.host, args.command)
    if noop:
        return lifecycle.payload(journal, already_done=True), 0
    logs = store.root / "logs"
    logs.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(logs / f"{journal['id']}.log", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        [str(Path(__file__).resolve().parents[1])] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])))
    cmd = [sys.executable, "-m", "meshcore", "--state-dir", str(store.root), args.command, args.network, args.host,
           "--backend", args.backend, "--operation-id", journal["id"]]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, env=env, start_new_session=True)
    except OSError as exc:
        lifecycle.record_failure(store, args.network, args.host, journal["id"],
                                 MeshError("internal_error", f"Не удалось запустить фоновый процесс: {exc.strerror}"))
        raise MeshError("internal_error", f"Не удалось запустить фоновый процесс: {exc.strerror}") from None
    finally:
        os.close(fd)
    return lifecycle.payload(journal), 0  # pid фоновый процесс запишет сам: журнал после запуска родитель не трогает


def _dispatch(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    if args.command == "validate":
        net = parse_network(load_yaml(_read_input(args.file)))
        return {"valid": True, "network": net.to_dict()}, 0

    store = StateStore(args.state_dir)
    if args.command == "down":
        net = store.load(args.network)
        with DeploymentStore(store.root).lock(net.name):
            result = get_backend(args.backend, store.root).down(net, args.host)
        return {"down": result.to_dict()}, 0 if result.state == "succeeded" else 3
    if args.command in ("decommission", "revoke"):
        return _lifecycle(store, args)
    if args.command == "operation":
        return lifecycle.show(store, args.network, args.host), 0

    if args.command in ("check", "status", "topology", "deploy"):
        net = store.load(args.network)
        if args.command == "deploy":
            return _deploy(store, net, args)
        backend = get_backend(args.backend, store.root)
        if args.command == "topology":
            return {"topology": backend.topology(net)}, 0
        if args.command == "status":
            return {"status": backend.status(net).to_dict()}, 0
        checks = backend.check_hosts(net)
        ok = all(c.ok for c in checks)
        return {"network": net.name, "ok": ok, "hosts": [c.to_dict() for c in checks]}, 0 if ok else 3

    if args.command == "deployment":
        ds = DeploymentStore(store.root)
        validate_name(args.network)
        if args.action == "list":
            return {"deployments": [{k: r[k] for k in ("id", "state", "dry_run", "created_at", "finished_at")}
                                    for r in ds.list(args.network)]}, 0
        return {"deployment": ds.get(args.network, args.deployment_id)}, 0

    return _registry(args, store), 0


def _registry(args: argparse.Namespace, store: StateStore) -> dict[str, Any]:
    if args.command == "network":
        if args.action == "create":
            net = store.create(parse_network(load_yaml(_read_input(args.file))))
            return {"network": net.to_dict()}
        if args.action == "list":
            entries: list[dict[str, Any]] = []
            for name in store.list_names():
                try:
                    entries.append({"name": name, "hosts": len(store.load(name).hosts)})
                except MeshError as exc:
                    entries.append({"name": name, "error": exc.to_dict()})
            return {"networks": entries}
        if args.action == "show":
            return {"network": store.load(args.name).to_dict()}
        store.delete(args.name)
        return {"deleted": args.name}

    if args.action == "add":
        return _host_add(store, args.network, load_yaml(_read_input(args.file)))
    return _host_remove(store, args.network, args.host)


def main(argv: list[str] | None = None) -> int:
    try:
        args = _build_parser().parse_args(argv)
        setup_logging(args.verbose)
        payload, code = _dispatch(args)
        emit(payload)
        return code
    except MeshError as exc:
        emit({"error": exc.to_dict()})
        return exc.exit_code
    except Exception:  # noqa: BLE001 — любой сбой должен оставаться JSON-ответом, а не трассировкой в stdout
        logging.getLogger("meshcore").exception("непредвиденная ошибка")
        emit({"error": {"code": "internal_error", "message": "Непредвиденная ошибка, подробности в stderr"}})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
