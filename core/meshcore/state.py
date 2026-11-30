"""Файловое хранилище конфигураций сетей (реестр управляемых хостов).

Каталог: $MESHCORE_STATE_DIR, иначе $XDG_STATE_HOME/meshcore, иначе ~/.local/state/meshcore.
Создаётся с правами 0700, файлы пишутся атомарно с правами 0600. Изменения защищены flock,
поэтому параллельные вызовы CLI (например, из API) не портят друг другу данные.
Только Linux/macOS (WSL подходит): используется fcntl.
"""

from __future__ import annotations

import fcntl
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

import yaml

from meshcore.config import dump_network, load_network, parse_network, validate_name
from meshcore.errors import MeshError
from meshcore.models import Network

log = logging.getLogger(__name__)


def atomic_write(path: Path, text: str, mode: int = 0o600) -> None:
    """Атомарная запись: временный файл с нужными правами в том же каталоге, fsync, rename."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        raise MeshError("state_error", f"Не удалось записать файл состояния: {exc.strerror}") from None


def default_state_dir() -> Path:
    env = os.environ.get("MESHCORE_STATE_DIR")
    if env:
        return Path(env)
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "meshcore"


class StateStore:
    def __init__(self, root: Path | str | None = None) -> None:
        self.root = Path(root) if root is not None else default_state_dir()
        self._networks = self.root / "networks"

    # ---- служебное -----------------------------------------------------------------------
    def _ensure_dirs(self) -> None:
        try:
            for path in (self.root, self._networks):
                if not path.exists():
                    path.mkdir(mode=0o700, parents=True)
                    path.chmod(0o700)  # не зависеть от umask; чужие существующие каталоги не трогаем
        except OSError as exc:
            raise MeshError("state_error", f"Не удалось подготовить каталог состояния: {exc.strerror}") from None

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._ensure_dirs()
        fd = os.open(self.root / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # закрытие снимает блокировку

    def _path(self, name: str) -> Path:
        return self._networks / f"{validate_name(name)}.yaml"

    def _read_text(self, name: str) -> str:
        path = self._path(name)
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise MeshError("network_not_found", f"Сеть «{name}» не найдена") from None
        except OSError as exc:
            raise MeshError("state_error", f"Не удалось прочитать конфигурацию: {exc.strerror}") from None

    # ---- операции ------------------------------------------------------------------------
    def list_names(self) -> list[str]:
        if not self._networks.is_dir():
            return []
        return sorted(p.stem for p in self._networks.glob("*.yaml") if not p.name.startswith("."))

    def load(self, name: str) -> Network:
        text = self._read_text(name)
        try:
            return load_network(text)
        except MeshError as exc:
            raise MeshError("state_error", f"Сохранённая конфигурация сети «{name}» повреждена", exc.details) from None

    def create(self, network: Network) -> Network:
        with self._locked():
            path = self._path(network.name)
            if path.exists():
                raise MeshError("network_exists", f"Сеть «{network.name}» уже существует")
            atomic_write(path, dump_network(network))
        log.info("создана сеть %s (%d хостов)", network.name, len(network.hosts))
        return network

    def update(self, name: str, change: Callable[[dict[str, Any]], dict[str, Any]]) -> Network:
        """Читает сырой словарь, применяет `change`, проверяет результат целиком и записывает его."""
        with self._locked():
            data = yaml.safe_load(self._read_text(name))
            updated = change(data)
            network = parse_network(updated)
            if network.name != name:
                raise MeshError("invalid_input", "Имя сети менять нельзя")
            atomic_write(self._path(name), dump_network(network))
        log.info("обновлена сеть %s (%d хостов)", name, len(network.hosts))
        return network

    def delete(self, name: str) -> None:
        """Удаляет только конфигурацию. Узлы, на которые уже развёрнуты сервисы, она не затрагивает."""
        with self._locked():
            path = self._path(name)
            if not path.exists():
                raise MeshError("network_not_found", f"Сеть «{name}» не найдена")
            path.unlink()
        log.info("удалена сеть %s", name)
