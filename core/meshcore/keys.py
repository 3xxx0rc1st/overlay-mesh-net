"""Секретный материал сети на контроллере: параметры обфускации AmneziaWG.

Приватные ключи хостов (AmneziaWG, Nebula) создаются на самих хостах и не покидают их; ключ CA Nebula
создаётся Ansible на контроллере в этом же каталоге. Всё лежит в $STATE/keys/<network> (0700), файлы 0600.
"""

from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

from meshcore.errors import MeshError
from meshcore.state import atomic_write

AWG_PARAM_KEYS = ("Jc", "Jmin", "Jmax", "S1", "S2", "H1", "H2", "H3", "H4")


def network_secrets_dir(state_root: Path, network: str) -> Path:
    return state_root / "keys" / network


def generate_awg_params() -> dict[str, int]:
    """Случайные параметры обфускации. Ограничения AmneziaWG: Jmin < Jmax, S1 + 56 != S2, H1..H4 различны и > 4."""
    rnd = secrets.SystemRandom()
    jmin = rnd.randint(20, 60)
    while True:
        s1, s2 = rnd.randint(15, 150), rnd.randint(15, 150)
        if s1 + 56 != s2:
            break
    headers: set[int] = set()
    while len(headers) < 4:
        headers.add(rnd.randint(5, 2**32 - 1))
    h = list(headers)
    rnd.shuffle(h)
    return {"Jc": rnd.randint(4, 12), "Jmin": jmin, "Jmax": jmin + rnd.randint(30, 120),
            "S1": s1, "S2": s2, "H1": h[0], "H2": h[1], "H3": h[2], "H4": h[3]}


def validate_awg_params(params: Any) -> dict[str, int]:
    ok = (
        isinstance(params, dict) and set(params) == set(AWG_PARAM_KEYS)
        and all(isinstance(v, int) and not isinstance(v, bool) for v in params.values())
        and 1 <= params["Jc"] <= 128 and 0 < params["Jmin"] < params["Jmax"] <= 1280
        and 0 <= params["S1"] <= 1132 and 0 <= params["S2"] <= 1188 and params["S1"] + 56 != params["S2"]
        and len({params[f"H{i}"] for i in range(1, 5)}) == 4 and all(5 <= params[f"H{i}"] < 2**32 for i in range(1, 5))
    )
    if not ok:
        raise MeshError("state_error", "Файл параметров обфускации AmneziaWG повреждён или некорректен")
    return params


def ensure_awg_params(directory: Path) -> Path:
    """Создаёт каталог 0700 и файл параметров 0600, если их ещё нет; существующие параметры не меняет."""
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise MeshError("state_error", f"Не удалось создать каталог ключей: {exc.strerror}") from None
    path = directory / "awg-params.json"
    if path.exists():
        try:
            validate_awg_params(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            raise MeshError("state_error", "Файл параметров обфускации AmneziaWG нечитаем") from None
    else:
        atomic_write(path, json.dumps(generate_awg_params()), 0o600)
    return path
