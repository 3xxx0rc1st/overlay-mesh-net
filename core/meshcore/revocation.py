"""Список отозванных сертификатов Nebula (blocklist) на контроллере.

Файл: $STATE/keys/<network>/nebula/revoked.json (0600). Записи только добавляются: сертификат, однажды отозванный,
остаётся в blocklist до конца срока жизни. Список попадает в inventory (`meshcore_nebula_blocklist`) и в
`pki.blocklist` конфигурации Nebula на всех хостах при каждом `deploy`: поэтому отзыв доезжает и до хостов,
которые были недоступны в момент вывода узла из эксплуатации.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Iterable

from meshcore.deployments import now_iso
from meshcore.errors import MeshError
from meshcore.state import atomic_write

FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
FILE_NAME = "revoked.json"


def revocation_path(secrets_dir: Path) -> Path:
    return secrets_dir / "nebula" / FILE_NAME


def normalize_fingerprint(value: Any) -> str:
    fp = str(value).strip().lower()
    if not FINGERPRINT_RE.fullmatch(fp):
        raise MeshError("state_error", "Некорректный отпечаток сертификата (ожидается 64 hex-символа)")
    return fp


def load_entries(secrets_dir: Path) -> list[dict[str, str]]:
    path = revocation_path(secrets_dir)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data["entries"]
        return [{"host": str(e["host"]), "fingerprint": normalize_fingerprint(e["fingerprint"]),
                 "revoked_at": str(e["revoked_at"])} for e in entries]
    except (OSError, ValueError, KeyError, TypeError):
        raise MeshError("state_error", "Файл со списком отозванных сертификатов повреждён") from None


def blocklist(secrets_dir: Path) -> list[str]:
    """Отпечатки для pki.blocklist: без повторов, в стабильном порядке (конфиг не меняется зря)."""
    return sorted({e["fingerprint"] for e in load_entries(secrets_dir)})


def add_revocations(secrets_dir: Path, host: str, fingerprints: Iterable[str]) -> list[str]:
    """Идемпотентно добавляет отпечатки; возвращает те, что были добавлены именно сейчас."""
    entries = load_entries(secrets_dir)
    known = {e["fingerprint"] for e in entries}
    added: list[str] = []
    for fp in sorted({normalize_fingerprint(f) for f in fingerprints}):
        if fp not in known:
            entries.append({"host": host, "fingerprint": fp, "revoked_at": now_iso()})
            added.append(fp)
    if added:
        path = revocation_path(secrets_dir)
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            raise MeshError("state_error", f"Не удалось создать каталог ключей: {exc.strerror}") from None
        atomic_write(path, json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2), 0o600)
    return added
