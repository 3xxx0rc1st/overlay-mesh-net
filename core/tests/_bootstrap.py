"""Делает пакет meshcore импортируемым при запуске тестов без установки (по аналогии с lab/tests)."""
import sys
from pathlib import Path

CORE_DIR = Path(__file__).resolve().parents[1]
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))
EXAMPLE = CORE_DIR / "examples" / "network.example.yaml"
