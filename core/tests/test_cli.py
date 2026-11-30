import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _bootstrap  # noqa: F401
import yaml

from meshcore.cli import main

EXAMPLE_TEXT = _bootstrap.EXAMPLE.read_text(encoding="utf-8")
NEW_HOST = {
    "name": "node3", "address": "198.51.100.23", "overlay_ip": "100.64.0.13", "awg_ip": "10.67.0.13",
    "ssh": {"user": "deploy", "key_file": "~/.ssh/mesh_ed25519"},
}


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.state = str(Path(self._tmp.name) / "state")

    def run_cli(self, *argv, stdin=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            if stdin is not None:
                with mock.patch("sys.stdin", io.StringIO(stdin)):
                    rc = main(["--state-dir", self.state, *argv])
            else:
                rc = main(["--state-dir", self.state, *argv])
        doc = json.loads(out.getvalue())  # stdout — всегда ровно один JSON-документ
        self.assertEqual(doc["contract_version"], "1.0")
        return rc, doc, err.getvalue()

    def create(self):
        return self.run_cli("network", "create", "--file", "-", stdin=EXAMPLE_TEXT)

    def test_validate_from_stdin_and_file(self):
        rc, doc, _ = self.run_cli("validate", "--file", "-", stdin=EXAMPLE_TEXT)
        self.assertEqual((rc, doc["valid"], doc["network"]["name"]), (0, True, "demo-mesh"))
        rc, doc, _ = self.run_cli("validate", "--file", str(_bootstrap.EXAMPLE))
        self.assertEqual(rc, 0)

    def test_validate_does_not_save(self):
        self.run_cli("validate", "--file", "-", stdin=EXAMPLE_TEXT)
        self.assertEqual(self.run_cli("network", "list")[1]["networks"], [])

    def test_invalid_config_returns_details_and_rc2(self):
        bad = yaml.safe_load(EXAMPLE_TEXT)
        bad["hosts"][0]["roles"] = ["node"]
        rc, doc, _ = self.run_cli("validate", "--file", "-", stdin=yaml.safe_dump(bad))
        self.assertEqual(rc, 2)
        self.assertEqual(doc["error"]["code"], "invalid_config")
        self.assertTrue(doc["error"]["details"])

    def test_secret_is_never_echoed(self):
        bad = yaml.safe_load(EXAMPLE_TEXT)
        bad["hosts"][0]["ssh"]["password"] = "TOP-SECRET-VALUE"
        rc, doc, err = self.run_cli("network", "create", "--file", "-", stdin=yaml.safe_dump(bad))
        self.assertEqual((rc, doc["error"]["code"]), (2, "secret_in_config"))
        self.assertNotIn("TOP-SECRET-VALUE", json.dumps(doc) + err)
        self.assertEqual(self.run_cli("network", "list")[1]["networks"], [])

    def test_network_lifecycle(self):
        self.assertEqual(self.create()[0], 0)
        self.assertEqual(self.create()[1]["error"]["code"], "network_exists")
        self.assertEqual(self.run_cli("network", "list")[1]["networks"], [{"name": "demo-mesh", "hosts": 3}])
        self.assertEqual(self.run_cli("network", "show", "demo-mesh")[1]["network"]["name"], "demo-mesh")
        self.assertEqual(self.run_cli("network", "delete", "demo-mesh")[1], {"contract_version": "1.0", "deleted": "demo-mesh"})
        rc, doc, _ = self.run_cli("network", "show", "demo-mesh")
        self.assertEqual((rc, doc["error"]["code"]), (2, "network_not_found"))

    def test_host_add_and_remove(self):
        self.create()
        rc, doc, _ = self.run_cli("host", "add", "demo-mesh", "--file", "-", stdin=json.dumps(NEW_HOST))
        self.assertEqual(rc, 0)
        self.assertEqual(doc["host"]["name"], "node3")
        self.assertEqual(len(doc["network"]["hosts"]), 4)
        self.assertEqual(self.run_cli("network", "list")[1]["networks"][0]["hosts"], 4)

        rc, doc, _ = self.run_cli("host", "remove", "demo-mesh", "node3")
        self.assertEqual((rc, doc["removed"], len(doc["network"]["hosts"])), (0, "node3", 3))

    def test_host_add_errors(self):
        self.create()
        dup = self.run_cli("host", "add", "demo-mesh", "--file", "-", stdin=json.dumps({**NEW_HOST, "name": "node1"}))[1]
        self.assertEqual(dup["error"]["code"], "host_exists")
        clash = self.run_cli("host", "add", "demo-mesh", "--file", "-", stdin=json.dumps({**NEW_HOST, "overlay_ip": "100.64.0.11"}))[1]
        self.assertEqual(clash["error"]["code"], "invalid_config")
        self.assertEqual(self.run_cli("host", "add", "demo-mesh", "--file", "-", stdin="[1]")[1]["error"]["code"], "invalid_input")
        self.assertEqual(self.run_cli("host", "add", "nope", "--file", "-", stdin=json.dumps(NEW_HOST))[1]["error"]["code"], "network_not_found")
        self.assertEqual(self.run_cli("network", "show", "demo-mesh")[1]["network"]["hosts"].__len__(), 3)

    def test_host_remove_errors(self):
        self.create()
        self.assertEqual(self.run_cli("host", "remove", "demo-mesh", "ghost")[1]["error"]["code"], "host_not_found")
        # единственный lighthouse убирать нельзя: сеть стала бы некорректной
        rc, doc, _ = self.run_cli("host", "remove", "demo-mesh", "lh1")
        self.assertEqual((rc, doc["error"]["code"]), (2, "invalid_config"))
        self.assertEqual(len(self.run_cli("network", "show", "demo-mesh")[1]["network"]["hosts"]), 3)

    def test_usage_errors_are_json(self):
        for argv in (["bogus"], ["network"], ["validate"], ["host", "add", "x"]):
            rc, doc, _ = self.run_cli(*argv)
            self.assertEqual((rc, doc["error"]["code"]), (2, "invalid_input"), argv)

    def test_missing_input_file(self):
        rc, doc, _ = self.run_cli("validate", "--file", "/nonexistent/x.yaml")
        self.assertEqual((rc, doc["error"]["code"]), (2, "invalid_input"))

    def test_unexpected_error_is_json_with_rc1(self):
        with mock.patch("meshcore.cli._dispatch", side_effect=RuntimeError("token=hunter2")):
            rc, doc, err = self.run_cli("network", "list")
        self.assertEqual((rc, doc["error"]["code"]), (1, "internal_error"))
        self.assertNotIn("hunter2", err + json.dumps(doc))


if __name__ == "__main__":
    unittest.main()
