"""CLI Core: единственный интерфейс для внешних модулей (в том числе API).

Правила: в stdout — ровно один JSON-документ; логи — только в stderr (с маскированием секретов);
данные для команд читаются из файла или из stdin (`--file -`), а не из аргументов командной строки.
Код возврата: 0 — успех, 2 — ожидаемая ошибка (JSON с полем error), 1 — непредвиденная ошибка.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from meshcore import CONTRACT_VERSION, __version__
from meshcore.config import load_yaml, parse_network, validate_name
from meshcore.errors import MeshError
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


def _dispatch(args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "validate":
        net = parse_network(load_yaml(_read_input(args.file)))
        return {"valid": True, "network": net.to_dict()}

    store = StateStore(args.state_dir)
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
        emit(_dispatch(args))
        return 0
    except MeshError as exc:
        emit({"error": exc.to_dict()})
        return exc.exit_code
    except Exception:  # noqa: BLE001 — любой сбой должен оставаться JSON-ответом, а не трассировкой в stdout
        logging.getLogger("meshcore").exception("непредвиденная ошибка")
        emit({"error": {"code": "internal_error", "message": "Непредвиденная ошибка, подробности в stderr"}})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
