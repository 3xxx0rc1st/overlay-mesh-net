import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401
import yaml

from meshcore.backends.ansible import AnsibleBackend
from meshcore.config import parse_network
from meshcore.errors import MeshError
from meshcore.models import Transport

BASE = yaml.safe_load(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))
NET = parse_network(BASE)
GOOD_REQS = [{"name": "os", "ok": True, "detail": "Debian 12"}, {"name": "tun", "ok": True, "detail": ""}]


def running(host, peers_down=()):
    return {"host": host, "services": {"nebula": "active", "amneziawg": "active"}, "interfaces": {"nebula": True, "amneziawg": True},
            "handshakes": 2, "peers_ok": [h for h in ("lh1", "node1", "node2") if h != host and h not in peers_down],
            "peers_down": list(peers_down), "cert_not_after": "2027-01-01T00:00:00Z"}


class FakeAnsible:
    """Подменяет запуск ansible-playbook: читает сгенерированный inventory и пишет файлы результатов, как это делают плейбуки."""

    def __init__(self, handlers):
        self.handlers = handlers  # playbook -> list/callable(call_no, hosts) -> (rc, output, {host: dict})
        self.calls = []
        self.snapshots = []

    def __call__(self, cmd, env, cwd, timeout):
        playbook = Path(cmd[3]).name
        inv_path = Path(cmd[2])
        inv = json.loads(inv_path.read_text())
        self.snapshots.append({"inventory_mode": stat.S_IMODE(os.stat(inv_path).st_mode),
                               "dir_mode": stat.S_IMODE(os.stat(inv_path.parent).st_mode), "inventory": inv_path})
        self.calls.append({"playbook": playbook, "cmd": cmd, "env": env, "cwd": cwd, "timeout": timeout})
        n = sum(1 for c in self.calls if c["playbook"] == playbook) - 1
        handler = self.handlers[playbook]
        rc, output, results = handler(n) if callable(handler) else handler[min(n, len(handler) - 1)]
        result_dir = Path(inv["all"]["vars"]["meshcore_result_dir"])
        for host, data in results.items():
            (result_dir / f"{host}.json").write_text(json.dumps(data))
        return rc, output

    @property
    def order(self):
        return [c["playbook"] for c in self.calls]


class BackendTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "state"
        self.ansible_dir = Path(__file__).resolve().parents[2] / "automation" / "ansible"

    def backend(self, handlers, **kw):
        self.fake = FakeAnsible(handlers)
        kw.setdefault("status_attempts", 1)
        self.sleeps = []
        return AnsibleBackend(self.root, ansible_dir=self.ansible_dir, ansible_playbook="/usr/bin/ansible-playbook",
                              runner=self.fake, sleep=self.sleeps.append, **kw)


ALL_OK = {h: {"host": h, "requirements": GOOD_REQS} for h in ("lh1", "node1", "node2")}
ALL_RUNNING = {h: running(h) for h in ("lh1", "node1", "node2")}


class CheckHostsTests(BackendTestBase):
    def test_all_ok(self):
        checks = self.backend({"check.yml": [(0, "", ALL_OK)]}).check_hosts(NET)
        self.assertTrue(all(c.ok for c in checks))
        self.assertEqual([c.host for c in checks], ["lh1", "node1", "node2"])

    def test_unreachable_host_reports_reason(self):
        out = ('fatal: [node2]: UNREACHABLE! => {"changed": false, "msg": "Failed to connect to the host via ssh: '
               'Permission denied (publickey).", "unreachable": true}\n')
        res = {h: ALL_OK[h] for h in ("lh1", "node1")}
        checks = self.backend({"check.yml": [(4, out, res)]}).check_hosts(NET)
        bad = [c for c in checks if not c.ok]
        self.assertEqual([c.host for c in bad], ["node2"])
        self.assertFalse(bad[0].reachable)
        self.assertIn("Permission denied", bad[0].error)

    def test_unreachable_reason_is_redacted(self):
        out = ('fatal: [node2]: UNREACHABLE! => {"changed": false, "msg": "ssh: connect failed, ansible_password=hunter2 '
               'PrivateKey = AAAAAAAAAA", "unreachable": true}\n')
        res = {h: ALL_OK[h] for h in ("lh1", "node1")}
        checks = self.backend({"check.yml": [(4, out, res)]}).check_hosts(NET)
        error = next(c for c in checks if c.host == "node2").error
        self.assertIn("connect failed", error)
        self.assertNotIn("hunter2", error)
        self.assertNotIn("AAAAAAAAAA", error)

    def test_failed_task_reason_is_extracted_too(self):
        # настоящий вывод Ansible 2.21, когда на контроллере нет ssh: FAILED!, а не UNREACHABLE!
        out = ('fatal: [node2]: FAILED! => {"changed": false, "msg": "Task failed: Unable to execute ssh command line on a '
               "controller: [Errno 2] No such file or directory: b'ssh'\"}\n")
        res = {h: ALL_OK[h] for h in ("lh1", "node1")}
        error = next(c for c in self.backend({"check.yml": [(2, out, res)]}).check_hosts(NET) if c.host == "node2").error
        self.assertIn("Unable to execute ssh", error)

    def test_missing_ssh_binary_is_reported_before_running(self):
        be = AnsibleBackend(self.root, ansible_dir=self.ansible_dir, ansible_playbook="/x")  # раннер по умолчанию
        with mock.patch("shutil.which", return_value=None):
            with self.assertRaises(MeshError) as cm:
                be.check_hosts(NET)
        self.assertEqual(cm.exception.code, "backend_unavailable")
        self.assertIn("ssh", cm.exception.message)

    def test_failed_requirement(self):
        res = {**ALL_OK, "node1": {"host": "node1", "requirements": [{"name": "tun", "ok": False, "detail": "нет tun"}]}}
        checks = self.backend({"check.yml": [(0, "", res)]}).check_hosts(NET)
        node1 = next(c for c in checks if c.host == "node1")
        self.assertTrue(node1.reachable)
        self.assertFalse(node1.ok)

    def test_ansible_crash_is_backend_error_with_redacted_tail(self):
        out = "ERROR! the role 'x' was not found\nansible_password=hunter2\n"
        be = self.backend({"check.yml": [(1, out, {})]})
        with self.assertRaises(MeshError) as cm:
            be.check_hosts(NET)
        self.assertEqual(cm.exception.code, "backend_error")
        self.assertNotIn("hunter2", json.dumps(cm.exception.to_dict()))
        self.assertIn("role", json.dumps(cm.exception.to_dict(), ensure_ascii=False))

    def test_runner_timeout_propagates(self):
        def boom(cmd, env, cwd, timeout):
            raise MeshError("backend_error", "таймаут")
        be = AnsibleBackend(self.root, ansible_dir=self.ansible_dir, ansible_playbook="/x", runner=boom)
        with self.assertRaises(MeshError):
            be.check_hosts(NET)


class RunHygieneTests(BackendTestBase):
    def test_command_environment_and_files(self):
        (self.root).mkdir(parents=True)
        (self.root / "ansible-vars.yml").write_text("amneziawg_tools_artifacts: {}\n")
        be = self.backend({"check.yml": [(0, "", ALL_OK)]})
        be.check_hosts(NET)
        call, snap = self.fake.calls[0], self.fake.snapshots[0]
        self.assertEqual(call["cmd"][:2], ["/usr/bin/ansible-playbook", "-i"])
        self.assertIn(f"@{self.root / 'ansible-vars.yml'}", call["cmd"])
        self.assertNotIn("--diff", call["cmd"])
        self.assertNotIn("-v", call["cmd"])
        self.assertTrue(call["env"]["ANSIBLE_CONFIG"].endswith("automation/ansible/ansible.cfg"))
        self.assertEqual(call["env"]["ANSIBLE_NOCOLOR"], "1")
        self.assertEqual(call["cwd"], self.ansible_dir)
        self.assertEqual((snap["inventory_mode"], snap["dir_mode"]), (0o600, 0o700))
        self.assertFalse(snap["inventory"].exists(), "каталог запуска должен удаляться")
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    def test_run_directory_is_removed_even_on_failure(self):
        be = self.backend({"check.yml": [(1, "boom", {})]})
        with self.assertRaises(MeshError):
            be.check_hosts(NET)
        self.assertEqual(list((self.root / "tmp").iterdir()), [])

    def test_no_secrets_in_command_line_or_added_env(self):
        be = self.backend({"check.yml": [(0, "", ALL_OK)]})
        be.check_hosts(NET)
        cmd_text = " ".join(self.fake.calls[0]["cmd"]).lower()
        for word in ("password", "private", "token", "psk"):
            self.assertNotIn(word, cmd_text)

    def test_awg_params_created_only_for_amneziawg(self):
        self.backend({"check.yml": [(0, "", ALL_OK)]}).check_hosts(NET)
        params = self.root / "keys" / "demo-mesh" / "awg-params.json"
        self.assertEqual(stat.S_IMODE(os.stat(params).st_mode), 0o600)
        direct = parse_network({**BASE, "name": "direct-net", "transport": "direct",
                                "hosts": [{k: v for k, v in h.items() if k != "awg_ip"} for h in BASE["hosts"]]})
        self.backend({"check.yml": [(0, "", ALL_OK)]}).check_hosts(direct)
        self.assertFalse((self.root / "keys" / "direct-net" / "awg-params.json").exists())

    def test_missing_binary_and_playbooks(self):
        be = AnsibleBackend(self.root, ansible_dir=self.ansible_dir, runner=lambda *a: (0, ""))
        with mock.patch("shutil.which", return_value=None), mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("MESHCORE_ANSIBLE_PLAYBOOK", None)
            with self.assertRaises(MeshError) as cm:
                be.check_hosts(NET)
        self.assertEqual(cm.exception.code, "backend_unavailable")
        with mock.patch.dict(os.environ, {"MESHCORE_ANSIBLE_DIR": "/nonexistent"}):
            be = AnsibleBackend(self.root, ansible_playbook="/x", runner=lambda *a: (0, ""))
            with self.assertRaises(MeshError) as cm:
                be.check_hosts(NET)
        self.assertEqual(cm.exception.code, "backend_unavailable")


class StatusTests(BackendTestBase):
    def test_running_network(self):
        st = self.backend({"status.yml": [(0, "", ALL_RUNNING)]}).status(NET)
        self.assertEqual(st.state, "running")
        self.assertEqual({h.state for h in st.hosts}, {"running"})
        self.assertEqual(st.hosts[1].peers, {"lh1": True, "node2": True})
        self.assertEqual(st.hosts[0].details["handshakes"], 2)
        json.dumps(st.to_dict())

    def test_peer_down_degrades_only_that_view(self):
        res = {**ALL_RUNNING, "node1": running("node1", peers_down=["node2"])}
        st = self.backend({"status.yml": [(0, "", res)]}).status(NET)
        self.assertEqual({h.host: h.state for h in st.hosts}, {"lh1": "running", "node1": "degraded", "node2": "running"})
        self.assertEqual(st.state, "degraded")
        self.assertIn("node2", st.hosts[1].diagnostic)

    def test_stopped_partial_and_unreachable(self):
        stopped = {"host": "node1", "services": {"nebula": "inactive", "amneziawg": "inactive"}, "interfaces": {}, "peers_ok": [], "peers_down": []}
        partial = {"host": "node2", "services": {"nebula": "active", "amneziawg": "failed"}, "interfaces": {}, "peers_ok": [], "peers_down": []}
        out = 'fatal: [lh1]: UNREACHABLE! => {"msg": "Connection timed out", "unreachable": true}'
        st = self.backend({"status.yml": [(4, out, {"node1": stopped, "node2": partial})]}).status(NET)
        by = {h.host: h for h in st.hosts}
        self.assertEqual((by["lh1"].state, by["node1"].state, by["node2"].state), ("unreachable", "stopped", "degraded"))
        self.assertIn("timed out", by["lh1"].diagnostic)
        self.assertEqual(st.state, "degraded")

    def test_all_unreachable_is_unknown_and_all_stopped_is_stopped(self):
        self.assertEqual(self.backend({"status.yml": [(4, "", {})]}).status(NET).state, "unknown")
        dead = {h: {"host": h, "services": {"nebula": "inactive", "amneziawg": "inactive"}, "peers_ok": [], "peers_down": []} for h in ("lh1", "node1", "node2")}
        self.assertEqual(self.backend({"status.yml": [(0, "", dead)]}).status(NET).state, "stopped")

    def test_down_interface_degrades(self):
        res = {**ALL_RUNNING, "lh1": {**running("lh1"), "interfaces": {"nebula": True, "amneziawg": False}}}
        st = self.backend({"status.yml": [(0, "", res)]}).status(NET)
        self.assertEqual(st.hosts[0].state, "degraded")
        self.assertIn("amneziawg", st.hosts[0].diagnostic)

    def test_direct_transport_ignores_amneziawg_service(self):
        direct = parse_network({**BASE, "transport": "direct", "hosts": [{k: v for k, v in h.items() if k != "awg_ip"} for h in BASE["hosts"]]})
        res = {h: {**running(h), "services": {"nebula": "active", "amneziawg": "n/a"}, "interfaces": {"nebula": True, "amneziawg": None}} for h in ("lh1", "node1", "node2")}
        self.assertEqual(self.backend({"status.yml": [(0, "", res)]}).status(direct).state, "running")
        self.assertIs(direct.transport, Transport.DIRECT)

    def test_topology_is_backend_independent(self):
        self.assertEqual(self.backend({}).topology(NET)["links"][0]["id"], "overlay")


class DeployTests(BackendTestBase):
    def test_happy_path_runs_check_deploy_status_in_order(self):
        be = self.backend({"check.yml": [(0, "", ALL_OK)], "deploy.yml": [(0, "ok", {})], "status.yml": [(0, "", ALL_RUNNING)]})
        result = be.deploy(NET)
        self.assertEqual(self.fake.order, ["check.yml", "deploy.yml", "status.yml"])
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(len(result.hosts), 3)
        self.assertNotIn("--check", self.fake.calls[1]["cmd"])
        self.assertEqual(self.fake.calls[1]["timeout"], 1800)

    def test_failed_check_stops_before_any_change(self):
        res = {h: ALL_OK[h] for h in ("lh1", "node1")}
        be = self.backend({"check.yml": [(4, "", res)]})
        result = be.deploy(NET)
        self.assertEqual(self.fake.order, ["check.yml"])
        self.assertEqual(result.state, "failed")
        self.assertIn("node2", result.message)
        self.assertEqual({h.host: h.state for h in result.hosts}["node2"], "unreachable")

    def test_requirement_failure_names_the_requirement(self):
        res = {**ALL_OK, "node1": {"host": "node1", "requirements": [{"name": "tun", "ok": False, "detail": "нет tun"}]}}
        result = self.backend({"check.yml": [(0, "", res)]}).deploy(NET)
        self.assertEqual(self.fake.order, ["check.yml"])
        self.assertIn("tun", next(h for h in result.hosts if h.host == "node1").diagnostic)

    def test_waits_until_network_is_ready(self):
        degraded = {**ALL_RUNNING, "node1": running("node1", peers_down=["lh1"])}
        be = self.backend({"check.yml": [(0, "", ALL_OK)], "deploy.yml": [(0, "", {})],
                           "status.yml": [(0, "", degraded), (0, "", degraded), (0, "", ALL_RUNNING)]},
                          status_attempts=6, status_delay=5)
        result = be.deploy(NET)
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(self.fake.order.count("status.yml"), 3)
        self.assertEqual(self.sleeps, [5, 5])

    def test_gives_up_after_attempts_and_reports_degraded(self):
        degraded = {**ALL_RUNNING, "node1": running("node1", peers_down=["lh1"])}
        be = self.backend({"check.yml": [(0, "", ALL_OK)], "deploy.yml": [(0, "", {})], "status.yml": [(0, "", degraded)]},
                          status_attempts=3, status_delay=1)
        result = be.deploy(NET)
        self.assertEqual(result.state, "failed")
        self.assertEqual(self.fake.order.count("status.yml"), 3)
        self.assertIn("degraded", result.message)

    def test_playbook_failure_message_is_redacted(self):
        out = "TASK [nebula : sign]\nfatal: [ctl]: FAILED! => password=hunter2 and PrivateKey = AAAAAAAAAA\n"
        be = self.backend({"check.yml": [(0, "", ALL_OK)], "deploy.yml": [(2, out, {})], "status.yml": [(0, "", ALL_RUNNING)]})
        result = be.deploy(NET)
        self.assertEqual(result.state, "failed")
        self.assertIn("FAILED", result.message)
        self.assertNotIn("hunter2", result.message)
        self.assertNotIn("AAAAAAAAAA", result.message)

    def test_dry_run_uses_check_mode_and_does_not_poll_status(self):
        be = self.backend({"check.yml": [(0, "", ALL_OK)], "deploy.yml": [(0, "", {})]})
        result = be.deploy(NET, dry_run=True)
        self.assertEqual(self.fake.order, ["check.yml", "deploy.yml"])
        self.assertIn("--check", self.fake.calls[1]["cmd"])
        self.assertNotIn("--check", self.fake.calls[0]["cmd"])
        self.assertEqual(result.state, "succeeded")
        self.assertIn("Пробный прогон", result.message)


if __name__ == "__main__":
    unittest.main()
