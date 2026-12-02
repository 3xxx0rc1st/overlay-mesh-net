"""Записи о развёртываниях: чтобы внешний модуль мог запустить deploy и позже спросить его статус.

$STATE/deployments/<network>/<id>.json (0600). Одновременно для сети выполняется не более одного
развёртывания (flock). Запись, процесс которой исчез, при чтении помечается как failed.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from meshcore.config import validate_name
from meshcore.errors import MeshError
from meshcore.state import atomic_write

ID_RE = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")
ACTIVE = ("pending", "running")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class DeploymentStore:
    def __init__(self, state_root: Path) -> None:
        self.root = state_root

    def _dir(self, network: str) -> Path:
        return self.root / "deployments" / validate_name(network)

    def _path(self, network: str, deployment_id: str) -> Path:
        if not ID_RE.fullmatch(deployment_id):
            raise MeshError("invalid_input", "Некорректный идентификатор развёртывания")
        return self._dir(network) / f"{deployment_id}.json"

    def create(self, network: str, *, dry_run: bool = False, pid: int | None = None) -> dict[str, Any]:
        directory = self._dir(network)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        record = {"id": f"{stamp}-{secrets.token_hex(3)}", "network": network, "state": "pending", "dry_run": dry_run,
                  "created_at": now_iso(), "started_at": None, "finished_at": None, "pid": pid,
                  "result": None, "error": None}
        self.save(record)
        return record

    def save(self, record: dict[str, Any]) -> None:
        path = self._path(record["network"], record["id"])
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(path, json.dumps(record, ensure_ascii=False, indent=2), 0o600)

    def _load(self, path: Path) -> dict[str, Any]:
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise MeshError("state_error", "Запись о развёртывании повреждена") from None
        if record.get("state") in ACTIVE and not _pid_alive(record.get("pid")):
            record.update(state="failed", finished_at=record.get("finished_at") or now_iso(),
                          error={"code": "process_lost", "message": "Процесс развёртывания завершился аварийно"})
            self.save(record)
        return record

    def list(self, network: str) -> list[dict[str, Any]]:
        directory = self._dir(network)
        if not directory.is_dir():
            return []
        return [self._load(p) for p in sorted(directory.glob("*.json"), reverse=True)]

    def get(self, network: str, deployment_id: str = "latest") -> dict[str, Any]:
        if deployment_id == "latest":
            records = self.list(network)
            if not records:
                raise MeshError("deployment_not_found", f"У сети «{network}» ещё не было развёртываний")
            return records[0]
        path = self._path(network, deployment_id)
        if not path.exists():
            raise MeshError("deployment_not_found", f"Развёртывание «{deployment_id}» не найдено")
        return self._load(path)

    @contextmanager
    def lock(self, network: str) -> Iterator[None]:
        """Неблокирующая эксклюзивная блокировка сети на время развёртывания."""
        directory = self._dir(network)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(directory / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise MeshError("deployment_in_progress", f"Для сети «{network}» уже выполняется другая операция (развёртывание или вывод хоста)") from None
            yield
        finally:
            os.close(fd)
