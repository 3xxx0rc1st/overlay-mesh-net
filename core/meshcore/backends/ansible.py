"""AnsibleBackend: управление реальными удалёнными хостами через ansible-playbook.

Логика Ansible живёт в automation/ansible/ (плейбуки и роли); здесь только:
  * формирование inventory и каталога запуска (0700, удаляется после запуска);
  * запуск ansible-playbook подпроцессом без shell, с вычищенным окружением секретов;
  * разбор результатов, которые плейбуки пишут по одному JSON на хост;
  * маскирование любого вывода Ansible перед тем, как он попадёт в сообщения и логи.
Core не передаёт секреты ни аргументами, ни переменными окружения: ключи SSH берутся ssh из файла/агента.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from meshcore.backends.base import DeployResult, HostCheck, HostStatus, NetworkStatus, Requirement
from meshcore.deployments import now_iso
from meshcore.errors import MeshError
from meshcore.inventory import build_inventory
from meshcore.keys import ensure_awg_params, network_secrets_dir
from meshcore.models import Network, Transport
from meshcore.redact import redact
from meshcore.state import default_state_dir
from meshcore.topology import build_topology

log = logging.getLogger(__name__)

Runner = Callable[[list[str], dict[str, str], Path, float], tuple[int, str]]

# fatal: [host]: UNREACHABLE! => {...}   или   fatal: [host]: FAILED! => {...}
_FATAL = re.compile(r"fatal: \[(?P<host>[^\]]+)\]: (?P<kind>UNREACHABLE|FAILED)! => (?P<body>.*)")
_MSG = re.compile(r'"msg":\s*"(?P<msg>(?:[^"\\]|\\.)*)"')
_OK_RC = (0, 2, 4)  # 2 — были упавшие задачи, 4 — были недоступные хосты: результаты читаем из файлов


def _subprocess_runner(cmd: list[str], env: dict[str, str], cwd: Path, timeout: float) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, env=env, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, errors="replace", timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise MeshError("backend_error", f"ansible-playbook не завершился за {int(timeout)} с и был остановлен") from None
    except OSError as exc:
        raise MeshError("backend_unavailable", f"Не удалось запустить ansible-playbook: {exc.strerror}") from None
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def find_ansible_dir() -> Path:
    env = os.environ.get("MESHCORE_ANSIBLE_DIR")
    path = Path(env) if env else Path(__file__).resolve().parents[3] / "automation" / "ansible"
    if not (path / "deploy.yml").is_file():
        raise MeshError("backend_unavailable",
                        f"Каталог с плейбуками не найден: {path}. Укажите MESHCORE_ANSIBLE_DIR (automation/ansible из репозитория)")
    return path


def _tail(text: str, lines: int = 15, limit: int = 2000) -> str:
    out = "\n".join([ln for ln in redact(text).splitlines() if ln.strip()][-lines:])
    return out[-limit:]


@dataclass
class _Run:
    directory: Path
    inventory: Path
    results: Path


class AnsibleBackend:
    def __init__(
        self,
        state_root: Path | str | None = None,
        *,
        ansible_dir: Path | None = None,
        ansible_playbook: str | None = None,
        runner: Runner | None = None,
        sleep: Callable[[float], None] = time.sleep,
        status_attempts: int = 6,
        status_delay: float = 5.0,
        check_timeout: float = 300,
        status_timeout: float = 300,
        deploy_timeout: float = 1800,
    ) -> None:
        self.state_root = Path(state_root) if state_root is not None else default_state_dir()
        self._ansible_dir = ansible_dir
        self._ansible_playbook = ansible_playbook
        self._runner = runner or _subprocess_runner
        self._sleep = sleep
        self.status_attempts, self.status_delay = status_attempts, status_delay
        self.timeouts = {"check.yml": check_timeout, "status.yml": status_timeout, "deploy.yml": deploy_timeout}

    # ---- запуск ---------------------------------------------------------------------------
    def _binary(self) -> str:
        found = self._ansible_playbook or os.environ.get("MESHCORE_ANSIBLE_PLAYBOOK") or shutil.which("ansible-playbook")
        if not found:
            raise MeshError("backend_unavailable", "ansible-playbook не найден: установите ansible-core (pip install ansible-core)")
        if self._runner is _subprocess_runner and not shutil.which("ssh"):
            # без ssh Ansible падает на сборе фактов с невнятным сообщением: говорим причину сразу
            raise MeshError("backend_unavailable", "ssh не найден на контроллере: установите клиент OpenSSH (openssh-client)")
        return found

    @contextmanager
    def _run_dir(self, network: Network) -> Iterator[_Run]:
        base = self.state_root / "tmp"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = Path(tempfile.mkdtemp(prefix="run-", dir=base))  # mkdtemp создаёт каталог с правами 0700
        try:
            results = directory / "results"
            results.mkdir(mode=0o700)
            secrets_dir = network_secrets_dir(self.state_root, network.name)
            awg_params = (ensure_awg_params(secrets_dir) if network.transport is Transport.AMNEZIAWG
                          else secrets_dir / "awg-params.json")
            secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            inventory = build_inventory(
                network, secrets_dir=secrets_dir, controller_cache_dir=self.state_root / "cache",
                result_dir=results, awg_params_file=awg_params)
            inv_path = directory / "inventory.json"
            fd = os.open(inv_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(inventory, fh, ensure_ascii=False)
            yield _Run(directory, inv_path, results)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def _run(self, playbook: str, network: Network, run: _Run, *, check_mode: bool = False) -> tuple[int, str]:
        ansible_dir = self._ansible_dir or find_ansible_dir()
        cmd = [self._binary(), "-i", str(run.inventory), str(ansible_dir / playbook)]
        extra_vars = self.state_root / "ansible-vars.yml"  # артефакты и переопределения; секретов тут быть не должно
        if extra_vars.is_file():
            cmd += ["-e", f"@{extra_vars}"]
        if check_mode:
            cmd.append("--check")
        env = dict(os.environ)
        env.update({
            "ANSIBLE_CONFIG": str(ansible_dir / "ansible.cfg"),
            "ANSIBLE_ROLES_PATH": str(ansible_dir / "roles"),
            "ANSIBLE_NOCOLOR": "1",
            "ANSIBLE_LOCAL_TEMP": str(run.directory / "ansible-tmp"),
        })
        log.info("запуск %s для сети %s", playbook, network.name)
        rc, output = self._runner(cmd, env, ansible_dir, self.timeouts[playbook])
        output = redact(output)
        log.debug("%s завершён с кодом %s", playbook, rc)
        return rc, output

    @staticmethod
    def _read_results(run: _Run, network: Network) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        for host in network.hosts:
            path = run.results / f"{host.name}.json"
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict):
                found[host.name] = data
        return found

    @staticmethod
    def _reasons(output: str) -> dict[str, str]:
        reasons: dict[str, str] = {}
        for line in output.splitlines():
            m = _FATAL.search(line)
            if m:
                msg = _MSG.search(m.group("body"))
                default = "хост недоступен" if m.group("kind") == "UNREACHABLE" else "задача завершилась ошибкой"
                reasons[m.group("host")] = (msg.group("msg") if msg else default).replace("\\n", " ")[:300]
        return reasons

    def _guard(self, rc: int, output: str, results: dict[str, Any], what: str) -> None:
        if rc not in _OK_RC and not results:
            raise MeshError("backend_error", f"ansible-playbook ({what}) завершился с кодом {rc}",
                            [{"message": _tail(output)}])

    # ---- интерфейс Backend ----------------------------------------------------------------
    def check_hosts(self, network: Network) -> list[HostCheck]:
        with self._run_dir(network) as run:
            rc, output = self._run("check.yml", network, run)
            results = self._read_results(run, network)
        self._guard(rc, output, results, "проверка хостов")
        reasons = self._reasons(output)
        checks: list[HostCheck] = []
        for host in network.hosts:
            res = results.get(host.name)
            if res is None:
                checks.append(HostCheck(host.name, False, error=reasons.get(
                    host.name, "SSH недоступен или не удалось собрать данные о хосте")))
                continue
            reqs = tuple(Requirement(str(r.get("name")), bool(r.get("ok")), str(r.get("detail", "")))
                         for r in res.get("requirements", []) if isinstance(r, dict))
            checks.append(HostCheck(host.name, True, reqs))
        return checks

    def status(self, network: Network) -> NetworkStatus:
        with self._run_dir(network) as run:
            rc, output = self._run("status.yml", network, run)
            results = self._read_results(run, network)
        self._guard(rc, output, results, "состояние сети")
        reasons = self._reasons(output)
        hosts = tuple(self._host_status(h.name, results.get(h.name), network.transport, reasons.get(h.name))
                      for h in network.hosts)
        return NetworkStatus(network.name, self._network_state(hosts), now_iso(), hosts)

    def deploy(self, network: Network, *, dry_run: bool = False) -> DeployResult:
        checks = self.check_hosts(network)
        bad = [c for c in checks if not c.ok]
        if bad:
            hosts = tuple(HostStatus(c.host, "unreachable" if not c.reachable else "unknown",
                                     diagnostic=c.error or "; ".join(f"{r.name}: {r.detail}" for r in c.requirements if not r.ok))
                          for c in checks)
            return DeployResult(network.name, "failed", hosts,
                                "Проверка хостов не пройдена: " + ", ".join(c.host for c in bad))
        with self._run_dir(network) as run:
            rc, output = self._run("deploy.yml", network, run, check_mode=dry_run)
        if dry_run:
            return DeployResult(network.name, "succeeded" if rc == 0 else "failed", (),
                                "Пробный прогон (--check): шаги, зависящие от ключей и сертификатов, пропущены"
                                + ("" if rc == 0 else f". Код ansible-playbook: {rc}\n{_tail(output)}"))
        status = self.status_until_ready(network) if rc == 0 else self.status(network)
        ok = rc == 0 and status.state == "running"
        if ok:
            message = "Сеть развёрнута и работает"
        elif rc != 0:
            message = f"ansible-playbook завершился с кодом {rc}\n{_tail(output)}"
        else:
            message = f"Развёртывание выполнено, но сеть в состоянии «{status.state}»"
        return DeployResult(network.name, "succeeded" if ok else "failed", status.hosts, message)

    def status_until_ready(self, network: Network) -> NetworkStatus:
        """После развёртывания handshake'и и маршруты поднимаются не мгновенно: повторяем с паузой."""
        status = self.status(network)
        for _ in range(self.status_attempts - 1):
            if status.state == "running":
                break
            self._sleep(self.status_delay)
            status = self.status(network)
        return status

    def topology(self, network: Network) -> dict[str, Any]:
        return build_topology(network)

    # ---- разбор состояния -----------------------------------------------------------------
    @staticmethod
    def _host_status(name: str, res: dict[str, Any] | None, transport: Transport, reason: str | None) -> HostStatus:
        if res is None:
            return HostStatus(name, "unreachable", diagnostic=reason or "нет данных от хоста")
        services = {k: str(v) for k, v in (res.get("services") or {}).items()}
        required = ["nebula"] + (["amneziawg"] if transport is Transport.AMNEZIAWG else [])
        active = [services.get(s) == "active" for s in required]
        peers = {**{p: True for p in res.get("peers_ok", [])}, **{p: False for p in res.get("peers_down", [])}}
        details = {k: res.get(k) for k in ("interfaces", "handshakes", "cert_not_after") if res.get(k) not in (None, "")}
        diagnostic = None
        if all(active):
            down = res.get("peers_down") or []
            links_down = [i for i, up in (res.get("interfaces") or {}).items() if up is False]
            if down or links_down:
                state = "degraded"
                diagnostic = ("недоступны по overlay: " + ", ".join(down)) if down else "не поднят интерфейс: " + ", ".join(links_down)
            else:
                state = "running"
        elif not any(active):
            state, diagnostic = "stopped", "службы не запущены: " + ", ".join(f"{k}={v}" for k, v in services.items() if v != "n/a")
        else:
            state, diagnostic = "degraded", "запущены не все службы: " + ", ".join(f"{k}={v}" for k, v in services.items() if v != "n/a")
        return HostStatus(name, state, services, peers, details, diagnostic)

    @staticmethod
    def _network_state(hosts: tuple[HostStatus, ...]) -> str:
        states = {h.state for h in hosts}
        if states == {"running"}:
            return "running"
        if states == {"unreachable"}:
            return "unknown"
        if states == {"stopped"}:
            return "stopped"
        return "degraded"
