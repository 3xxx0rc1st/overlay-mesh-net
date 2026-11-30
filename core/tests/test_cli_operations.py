import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401

from meshcore.backends.base import DeployResult, HostCheck, HostStatus, NetworkStatus, Requirement
from meshcore.cli import main
from meshcore.errors import MeshError

EXAMPLE_TEXT = _bootstrap.EXAMPLE.read_text(encoding="utf-8")


class FakeBackend:
    def __init__(self, ok=True, deploy_state="succeeded", deploy_error=None):
        self.ok, self.deploy_state, self.deploy_error = ok, deploy_state, deploy_error
        self.deploy_calls = []

    def check_hosts(self, network):
        reqs = (Requirement("tun", self.ok, "" if self.ok else "нет tun"),)
        return [HostCheck(h.name, True, reqs) for h in network.hosts]

    def deploy(self, network, *, dry_run=False):
        self.deploy_calls.append(dry_run)
        if self.deploy_error:
            raise self.deploy_error
        return DeployResult(network.name, self.deploy_state, (HostStatus("lh1", "running"),), "сообщение")

    def status(self, network):
        return NetworkStatus(network.name, "running", "2026-11-30T00:00:00+00:00", (HostStatus("lh1", "running"),))

    def topology(self, network):
        return {"network": network.name, "nodes": [], "links": []}


class OpsCliTests(unittest.TestCase):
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
        return rc, json.loads(out.getvalue()), err.getvalue()

    def test_check_ok_and_failed_exit_codes(self):
        rc, doc, _ = self.run_cli("check", "demo-mesh")
        self.assertEqual((rc, doc["ok"], len(doc["hosts"])), (0, True, 3))
        self.backend.ok = False
        rc, doc, _ = self.run_cli("check", "demo-mesh")
        self.assertEqual((rc, doc["ok"]), (3, False))
        self.assertFalse(doc["hosts"][0]["requirements"][0]["ok"])

    def test_status_and_topology(self):
        rc, doc, _ = self.run_cli("status", "demo-mesh")
        self.assertEqual((rc, doc["status"]["state"]), (0, "running"))
        rc, doc, _ = self.run_cli("topology", "demo-mesh")
        self.assertEqual((rc, doc["topology"]["network"]), (0, "demo-mesh"))

    def test_unknown_network_and_backend(self):
        self.assertEqual(self.run_cli("status", "nope")[1]["error"]["code"], "network_not_found")
        self.assertEqual(self.run_cli("status", "demo-mesh", "--backend", "x")[1]["error"]["code"], "invalid_input")

    def test_deploy_foreground_records_lifecycle(self):
        rc, doc, _ = self.run_cli("deploy", "demo-mesh")
        rec = doc["deployment"]
        self.assertEqual((rc, rec["state"], rec["dry_run"]), (0, "succeeded", False))
        self.assertTrue(rec["started_at"] and rec["finished_at"])
        self.assertEqual(rec["result"]["hosts"][0]["host"], "lh1")
        shown = self.run_cli("deployment", "show", "demo-mesh")[1]["deployment"]
        self.assertEqual(shown["id"], rec["id"])
        listed = self.run_cli("deployment", "list", "demo-mesh")[1]["deployments"]
        self.assertEqual([d["id"] for d in listed], [rec["id"]])
        self.assertEqual(self.run_cli("deployment", "show", "demo-mesh", rec["id"])[1]["deployment"]["state"], "succeeded")

    def test_deploy_failure_has_exit_code_3_and_dry_run_flag(self):
        self.backend.deploy_state = "failed"
        rc, doc, _ = self.run_cli("deploy", "demo-mesh", "--dry-run")
        self.assertEqual((rc, doc["deployment"]["state"]), (3, "failed"))
        self.assertEqual(self.backend.deploy_calls, [True])
        self.assertTrue(doc["deployment"]["dry_run"])

    def test_backend_error_is_recorded_and_returned(self):
        self.backend.deploy_error = MeshError("backend_unavailable", "ansible не найден")
        rc, doc, _ = self.run_cli("deploy", "demo-mesh")
        self.assertEqual((rc, doc["error"]["code"]), (2, "backend_unavailable"))
        rec = self.run_cli("deployment", "show", "demo-mesh")[1]["deployment"]
        self.assertEqual((rec["state"], rec["error"]["code"]), ("failed", "backend_unavailable"))

    def test_unexpected_backend_exception_is_recorded(self):
        self.backend.deploy_error = RuntimeError("password=hunter2")
        rc, doc, err = self.run_cli("deploy", "demo-mesh")
        self.assertEqual((rc, doc["error"]["code"]), (1, "internal_error"))
        rec = self.run_cli("deployment", "show", "demo-mesh")[1]["deployment"]
        self.assertEqual(rec["state"], "failed")
        self.assertNotIn("hunter2", err + json.dumps(rec) + json.dumps(doc))

    def test_second_deploy_is_refused_while_one_is_running(self):
        from meshcore.deployments import DeploymentStore
        with DeploymentStore(Path(self.state)).lock("demo-mesh"):
            rc, doc, _ = self.run_cli("deploy", "demo-mesh")
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))
        self.assertEqual(self.backend.deploy_calls, [])
        self.assertEqual(self.run_cli("deployment", "list", "demo-mesh")[1]["deployments"], [])

    def test_detach_returns_pending_record_and_starts_child(self):
        proc = mock.Mock(pid=os.getpid())
        with mock.patch("subprocess.Popen", return_value=proc) as popen:
            rc, doc, _ = self.run_cli("deploy", "demo-mesh", "--detach")
        rec = doc["deployment"]
        self.assertEqual((rc, rec["state"], rec["pid"]), (0, "pending", os.getpid()))
        cmd = popen.call_args.args[0]
        self.assertIn("--deployment-id", cmd)
        self.assertEqual(cmd[cmd.index("--deployment-id") + 1], rec["id"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        log = Path(self.state) / "logs" / f"{rec['id']}.log"
        self.assertEqual(oct(log.stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.backend.deploy_calls, [])  # сам backend в родителе не вызывается

        # то, что делает дочерний процесс: докручивает ту же запись
        rc, doc, _ = self.run_cli("deploy", "demo-mesh", "--deployment-id", rec["id"])
        self.assertEqual((rc, doc["deployment"]["id"], doc["deployment"]["state"]), (0, rec["id"], "succeeded"))
        self.assertEqual(len(self.run_cli("deployment", "list", "demo-mesh")[1]["deployments"]), 1)

    def test_child_that_loses_the_lock_marks_its_record_failed(self):
        from meshcore.deployments import DeploymentStore
        ds = DeploymentStore(Path(self.state))
        rec = ds.create("demo-mesh", pid=os.getpid())
        with ds.lock("demo-mesh"):
            rc, doc, _ = self.run_cli("deploy", "demo-mesh", "--deployment-id", rec["id"])
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))
        self.assertEqual(ds.get("demo-mesh", rec["id"])["state"], "failed")

    def test_detach_is_refused_when_deployment_already_running(self):
        from meshcore.deployments import DeploymentStore
        with DeploymentStore(Path(self.state)).lock("demo-mesh"), mock.patch("subprocess.Popen") as popen:
            rc, doc, _ = self.run_cli("deploy", "demo-mesh", "--detach")
        self.assertEqual((rc, doc["error"]["code"]), (2, "deployment_in_progress"))
        popen.assert_not_called()

    def test_deployment_errors(self):
        self.assertEqual(self.run_cli("deployment", "show", "demo-mesh")[1]["error"]["code"], "deployment_not_found")
        self.assertEqual(self.run_cli("deployment", "show", "demo-mesh", "bad")[1]["error"]["code"], "invalid_input")


if __name__ == "__main__":
    unittest.main()
