import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401

from meshcore.backends.base import DeployResult, DownResult, FingerprintResult, HostCheck, HostOperation, PurgeResult
from meshcore.cli import main
from meshcore.deployments import DeploymentStore

EXAMPLE_TEXT = _bootstrap.EXAMPLE.read_text(encoding="utf-8")
FP = "d" * 64


class FakeBackend:
    def __init__(self, down_state="succeeded", reachable=True):
        self.down_state, self.reachable = down_state, reachable
        self.down_calls, self.purges = [], []

    def check_hosts(self, network):
        return [HostCheck(h.name, self.reachable, error=None if self.reachable else "timeout") for h in network.hosts]

    def down(self, network, hosts=None):
        self.down_calls.append(hosts)
        names = hosts or [h.name for h in network.hosts]
        ok = self.down_state == "succeeded"
        ops = tuple(HostOperation(n, "stopped" if ok else "failed", {"nebula": "stopped"}) for n in names)
        return DownResult(network.name, self.down_state, ops, "сообщение")

    def purge_host(self, network, host):
        self.purges.append(host)
        return PurgeResult(host, "purged", True, (FP,))

    def certificate_fingerprints(self, network, host):
        return FingerprintResult(host, "read", (FP,))

    def deploy(self, network, *, dry_run=False):
        return DeployResult(network.name, "succeeded")


class LifecycleCliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = str(Path(self._tmp.name) / "state")
        self.backend = FakeBackend()
        patcher = mock.patch("meshcore.cli.get_backend", side_effect=lambda name, root: self.backend)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_cli("network", "create", "--file", "-", stdin=EXAMPLE_TEXT)

    def run_cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if stdin is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin)):
                    rc = main(["--state-dir", self.state, *argv])
            else:
                rc = main(["--state-dir", self.state, *argv])
        return rc, json.loads(out.getvalue())

    def test_down_all(self):
        rc, doc = self.run_cli("down", "demo-mesh")
        self.assertEqual((rc, doc["contract_version"], doc["down"]["state"]), (0, "1.0", "succeeded"))
        self.assertEqual(self.backend.down_calls, [None])
        self.assertEqual(len(doc["down"]["hosts"]), 3)

    def test_down_selected_hosts(self):
        rc, doc = self.run_cli("down", "demo-mesh", "--host", "node1", "--host", "node2")
        self.assertEqual(rc, 0)
        self.assertEqual(self.backend.down_calls, [["node1", "node2"]])

    def test_down_failure_exits_3_with_result(self):
        self.backend.down_state = "failed"
        rc, doc = self.run_cli("down", "demo-mesh")
        self.assertEqual((rc, doc["down"]["state"]), (3, "failed"))

    def test_down_unknown_network(self):
        rc, doc = self.run_cli("down", "nope")
        self.assertEqual((rc, doc["error"]["code"]), (2, "network_not_found"))

    def test_down_is_blocked_while_another_operation_runs(self):
        with DeploymentStore(Path(self.state)).lock("demo-mesh"):
            rc, doc = self.run_cli("down", "demo-mesh")
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))
        self.assertEqual(self.backend.down_calls, [])

    def test_decommission_success(self):
        rc, doc = self.run_cli("decommission", "demo-mesh", "node2")
        d = doc["decommission"]
        self.assertEqual((rc, d["state"], d["revoked"]), (0, "succeeded", [FP]))
        _, shown = self.run_cli("network", "show", "demo-mesh")
        self.assertEqual([h["name"] for h in shown["network"]["hosts"]], ["lh1", "node1"])

    def test_decommission_unreachable_is_error_envelope(self):
        self.backend.reachable = False
        rc, doc = self.run_cli("decommission", "demo-mesh", "node2")
        self.assertEqual((rc, doc["error"]["code"]), (2, "host_unreachable"))
        self.assertEqual(self.backend.purges, [])

    def test_decommission_bad_host_name(self):
        rc, doc = self.run_cli("decommission", "demo-mesh", "Bad Name")
        self.assertEqual((rc, doc["error"]["code"]), (2, "invalid_input"))

    def test_decommission_blocked_by_running_deploy(self):
        with DeploymentStore(Path(self.state)).lock("demo-mesh"):
            rc, doc = self.run_cli("decommission", "demo-mesh", "node2")
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))


    # ---- revoke ----
    def test_revoke_works_for_unreachable_host(self):
        self.backend.reachable = False
        rc, doc = self.run_cli("revoke", "demo-mesh", "node2")
        d = doc["revoke"]
        self.assertEqual((rc, d["state"], d["revoked"]), (0, "succeeded", [FP]))
        self.assertEqual(self.backend.purges, [])

    def test_revoke_unknown_host(self):
        rc, doc = self.run_cli("revoke", "demo-mesh", "ghost")
        self.assertEqual((rc, doc["error"]["code"]), (2, "host_not_found"))

    # ---- --detach ----
    def run_detached(self, command):
        with mock.patch("meshcore.cli.subprocess.Popen") as popen:
            rc, doc = self.run_cli(command, "demo-mesh", "node2", "--detach")
        return rc, doc, popen

    def test_decommission_detach_returns_pending_journal_and_spawns_child(self):
        rc, doc, popen = self.run_detached("decommission")
        d = doc["decommission"]
        self.assertEqual((rc, d["state"]), (0, "pending"))
        cmd = popen.call_args.args[0]
        self.assertEqual(cmd[3:5], ["--state-dir", self.state])
        self.assertEqual(cmd[5:8], ["decommission", "demo-mesh", "node2"])
        self.assertEqual(cmd[cmd.index("--operation-id") + 1], d["id"])
        self.assertNotIn("--detach", cmd)
        self.assertTrue((Path(self.state) / "logs" / f"{d['id']}.log").exists())
        self.assertEqual(self.backend.purges, [])  # родитель сам ничего не выполняет

    def test_revoke_detach_names_the_right_command(self):
        rc, doc, popen = self.run_detached("revoke")
        self.assertEqual((rc, doc["revoke"]["state"]), (0, "pending"))
        self.assertEqual(popen.call_args.args[0][5], "revoke")

    def test_detach_validates_before_spawning(self):
        with mock.patch("meshcore.cli.subprocess.Popen") as popen:
            rc, doc = self.run_cli("decommission", "demo-mesh", "lh1", "--detach")
        self.assertEqual((rc, doc["error"]["code"]), (2, "invalid_config"))
        popen.assert_not_called()

    def test_detach_refuses_when_network_is_busy(self):
        with DeploymentStore(Path(self.state)).lock("demo-mesh"):
            with mock.patch("meshcore.cli.subprocess.Popen") as popen:
                rc, doc = self.run_cli("decommission", "demo-mesh", "node2", "--detach")
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))
        popen.assert_not_called()

    def test_child_process_runs_the_journal_and_operation_show_reports_it(self):
        _, doc, _ = self.run_detached("decommission")
        op_id = doc["decommission"]["id"]
        rc, done = self.run_cli("decommission", "demo-mesh", "node2", "--operation-id", op_id)  # то, что выполнит дочерний процесс
        self.assertEqual((rc, done["decommission"]["state"]), (0, "succeeded"))
        rc, shown = self.run_cli("operation", "show", "demo-mesh", "node2")
        self.assertEqual((rc, shown["decommission"]["state"], shown["decommission"]["id"]), (0, "succeeded", op_id))

    def test_child_with_unknown_id_fails(self):
        rc, doc = self.run_cli("decommission", "demo-mesh", "node2", "--operation-id", "nope")
        self.assertEqual((rc, doc["error"]["code"]), (2, "operation_not_found"))

    def test_child_records_failure_when_network_is_busy(self):
        _, doc, _ = self.run_detached("decommission")
        with DeploymentStore(Path(self.state)).lock("demo-mesh"):
            rc, _ = self.run_cli("decommission", "demo-mesh", "node2", "--operation-id", doc["decommission"]["id"])
        self.assertEqual(rc, 2)
        _, shown = self.run_cli("operation", "show", "demo-mesh", "node2")
        self.assertEqual((shown["decommission"]["state"], shown["decommission"]["error"]["code"]), ("failed", "deployment_in_progress"))

    def test_detach_after_success_is_a_noop_without_spawning(self):
        self.run_cli("decommission", "demo-mesh", "node2")
        rc, doc, popen = self.run_detached("decommission")
        self.assertEqual((rc, doc["decommission"]["state"], doc["decommission"]["already_done"]), (0, "succeeded", True))
        popen.assert_not_called()

    def test_operation_show_unknown(self):
        rc, doc = self.run_cli("operation", "show", "demo-mesh", "node1")
        self.assertEqual((rc, doc["error"]["code"]), (2, "operation_not_found"))


if __name__ == "__main__":
    unittest.main()
