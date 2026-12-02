import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401

from meshcore.backends.base import DeployResult, HostCheck, PurgeResult
from meshcore.config import parse_network
from meshcore.decommission import decommission
from meshcore.errors import MeshError
from meshcore.keys import network_secrets_dir
from meshcore.revocation import blocklist
from meshcore.state import StateStore

import yaml

FP = "c" * 64
BASE = yaml.safe_load(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))


class FakeBackend:
    def __init__(self, store, reachable=True, purge=None, deploy=None):
        self.store, self.reachable = store, reachable
        self.purge_script = list(purge or [])
        self.deploy_script = list(deploy or [])
        self.calls = []
        self.at_deploy = []  # что видно в момент deploy: хосты реестра и blocklist

    def check_hosts(self, network):
        self.calls.append(("check", [h.name for h in network.hosts]))
        return [HostCheck(h.name, self.reachable, error=None if self.reachable else "timeout") for h in network.hosts]

    def purge_host(self, network, host):
        self.calls.append(("purge", host))
        step = self.purge_script.pop(0) if self.purge_script else PurgeResult(host, "purged", True, (FP,))
        return step

    def deploy(self, network, *, dry_run=False):
        self.calls.append(("deploy", [h.name for h in network.hosts]))
        self.at_deploy.append(([h.name for h in self.store.load(network.name).hosts],
                               blocklist(network_secrets_dir(self.store.root, network.name))))
        step = self.deploy_script.pop(0) if self.deploy_script else DeployResult(network.name, "succeeded")
        if isinstance(step, Exception):
            raise step
        return step

    @property
    def kinds(self):
        return [c[0] for c in self.calls]


class DecommissionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = StateStore(Path(self._tmp.name) / "state")
        self.store.create(parse_network(BASE))
        self.secrets = network_secrets_dir(self.store.root, "demo-mesh")
        nebula = self.secrets / "nebula"
        (nebula / "certs").mkdir(parents=True)
        (nebula / "pub").mkdir()
        (nebula / "pub" / "node2.pub").write_text("pub")
        (nebula / "certs" / "node2_100.64.0.13_abc.crt").write_text("crt")
        (nebula / "certs" / "node1_100.64.0.12_abc.crt").write_text("crt")

    def run_op(self, backend, host="node2"):
        return decommission(self.store, backend, "demo-mesh", host)

    def names(self):
        return [h.name for h in self.store.load("demo-mesh").hosts]

    def test_happy_path_order_and_effects(self):
        backend = FakeBackend(self.store)
        payload, code = self.run_op(backend)
        d = payload["decommission"]
        self.assertEqual((code, d["state"]), (0, "succeeded"))
        self.assertEqual(backend.kinds, ["check", "purge", "deploy"])
        self.assertNotIn("node2", self.names())
        self.assertEqual(d["revoked"], [FP])
        self.assertEqual({s["state"] for s in d["steps"].values()}, {"done"})
        # к моменту deploy хост уже убран из реестра, а blocklist записан
        self.assertEqual(backend.at_deploy, [(["lh1", "node1"], [FP])])
        # файлы хоста на контроллере убраны, чужие остались
        self.assertFalse((self.secrets / "nebula" / "pub" / "node2.pub").exists())
        self.assertFalse(list((self.secrets / "nebula" / "certs").glob("node2_*")))
        self.assertTrue(list((self.secrets / "nebula" / "certs").glob("node1_*")))

    def test_unreachable_host_changes_nothing(self):
        backend = FakeBackend(self.store, reachable=False)
        with self.assertRaises(MeshError) as ctx:
            self.run_op(backend)
        self.assertEqual(ctx.exception.code, "host_unreachable")
        self.assertEqual(backend.kinds, ["check"])
        self.assertIn("node2", self.names())
        self.assertEqual(blocklist(self.secrets), [])
        self.assertFalse((self.store.root / "decommissions").exists())

    def test_purge_failure_keeps_network_and_is_retryable(self):
        backend = FakeBackend(self.store, purge=[PurgeResult("node2", "failed", diagnostic="boom")])
        payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (3, "failed"))
        self.assertEqual(payload["decommission"]["steps"]["purge"]["state"], "failed")
        self.assertIn("node2", self.names())
        self.assertEqual(blocklist(self.secrets), [])
        self.assertNotIn("deploy", backend.kinds)
        payload, code = self.run_op(backend)  # повтор
        self.assertEqual((code, payload["decommission"]["state"]), (0, "succeeded"))
        self.assertNotIn("node2", self.names())

    def test_fingerprints_from_failed_purge_are_kept_for_retry(self):
        backend = FakeBackend(self.store, purge=[PurgeResult("node2", "failed", True, (FP,), "ctl не ответил")])
        self.run_op(backend)
        backend.purge_script.append(PurgeResult("node2", "purged", False, ()))  # сертификатов уже не видно
        payload, _ = self.run_op(backend)
        self.assertEqual(payload["decommission"]["revoked"], [FP])
        self.assertEqual(blocklist(self.secrets), [FP])

    def test_cannot_remove_the_only_lighthouse(self):
        backend = FakeBackend(self.store)
        with self.assertRaises(MeshError) as ctx:
            self.run_op(backend, "lh1")
        self.assertEqual(ctx.exception.code, "invalid_config")
        self.assertEqual(backend.calls, [])
        self.assertEqual(len(self.names()), 3)

    def test_unknown_host(self):
        with self.assertRaises(MeshError) as ctx:
            self.run_op(FakeBackend(self.store), "ghost")
        self.assertEqual(ctx.exception.code, "host_not_found")

    def test_propagation_failure_is_partial_and_resumes_with_deploy_only(self):
        backend = FakeBackend(self.store, deploy=[DeployResult("demo-mesh", "failed", message="node1 недоступен")])
        payload, code = self.run_op(backend)
        d = payload["decommission"]
        self.assertEqual((code, d["state"]), (3, "partial"))
        self.assertEqual(d["steps"]["propagate"]["state"], "failed")
        self.assertEqual(blocklist(self.secrets), [FP])  # отзыв записан, дойдёт при следующем deploy
        self.assertNotIn("node2", self.names())
        backend.calls.clear()
        payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (0, "succeeded"))
        self.assertEqual(backend.kinds, ["deploy"])  # очистка и проверка хоста не повторяются

    def test_deploy_exception_is_partial_not_a_crash(self):
        backend = FakeBackend(self.store, deploy=[MeshError("backend_error", "ansible упал")])
        payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (3, "partial"))
        self.assertEqual(payload["decommission"]["steps"]["propagate"]["error"]["code"], "backend_error")

    def test_repeat_after_success_is_a_noop(self):
        backend = FakeBackend(self.store)
        self.run_op(backend)
        backend.calls.clear()
        payload, code = self.run_op(backend)
        self.assertEqual(code, 0)
        self.assertTrue(payload["decommission"]["already_decommissioned"])
        self.assertEqual(backend.calls, [])

    def test_registry_failure_resumes_without_losing_fingerprints(self):
        backend = FakeBackend(self.store)
        real_update = self.store.update
        with mock.patch.object(self.store, "update", side_effect=MeshError("state_error", "диск")):
            payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (3, "failed"))
        self.assertEqual(blocklist(self.secrets), [])  # отзыв не записан, пока хост числится в сети
        self.store.update = real_update
        payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (0, "succeeded"))
        self.assertEqual(blocklist(self.secrets), [FP])

    def test_journal_is_private_and_valid_json(self):
        self.run_op(FakeBackend(self.store))
        path = self.store.root / "decommissions" / "demo-mesh" / "node2.json"
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(json.loads(path.read_text())["state"], "succeeded")

    def test_readd_after_decommission_starts_fresh(self):
        backend = FakeBackend(self.store)
        self.run_op(backend)
        host = BASE["hosts"][2]
        self.store.update("demo-mesh", lambda d: {**d, "hosts": [*d["hosts"], host]})
        backend.calls.clear()
        payload, code = self.run_op(backend)
        self.assertEqual((code, payload["decommission"]["state"]), (0, "succeeded"))
        self.assertEqual(backend.kinds, ["check", "purge", "deploy"])


if __name__ == "__main__":
    unittest.main()
