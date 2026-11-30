"""Маскирование секретов в тексте и логах.

Всё, что Core пишет в лог или в stderr (в том числе вывод Ansible), должно проходить через
`redact`: приватные ключи, пароли и токены не должны попадать в журналы.
"""

from __future__ import annotations

import logging
import re
import sys

MASK = "<redacted>"

_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
    re.DOTALL,
)
# key = value / key: value / "key": "value" для имён, похожих на секреты
_ASSIGN = re.compile(
    r"""(?ix)
    (?P<key>"?[\w.-]*(?:pass(?:word|wd|phrase)?|secret|token|api[_-]?key|private[_-]?key|preshared[_-]?key|psk)"?
        \s*[:=]\s*)
    (?P<val>"[^"\n]*"|'[^'\n]*'|[^\s,;}\]]+)
    """
)


def redact(text: str) -> str:
    text = _PEM.sub(MASK, text)
    return _ASSIGN.sub(lambda m: m.group("key") + MASK, text)


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        if record.exc_info:
            # текст трассировки форматируется позже; заранее превращаем его в замаскированную строку
            record.exc_text = redact(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def setup_logging(verbose: bool = False) -> None:
    """Логи только в stderr (stdout зарезервирован под JSON) и только через маскирование."""
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(RedactingFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("meshcore")
    root.handlers[:] = [handler]
    root.setLevel(logging.DEBUG if verbose else logging.WARNING)
    root.propagate = False
