"""Реализации интерфейса Backend. Выбираются по имени через get_backend()."""

from __future__ import annotations

from pathlib import Path

from meshcore.backends.base import Backend
from meshcore.errors import MeshError

BACKEND_NAMES = ("ansible",)


def get_backend(name: str, state_root: Path) -> Backend:
    if name == "ansible":
        from meshcore.backends.ansible import AnsibleBackend

        return AnsibleBackend(state_root)
    raise MeshError("invalid_input", f"Неизвестный backend «{name}» (доступно: {', '.join(BACKEND_NAMES)})")
