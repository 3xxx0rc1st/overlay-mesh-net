import os
import stat
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
import yaml

from meshcore.config import load_network
from meshcore.errors import MeshError
from meshcore.state import StateStore

NET = load_network(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))


class StateStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "state"
        self.store = StateStore(self.root)

    def code(self, fn, *a, **kw):
        with self.assertRaises(MeshError) as cm:
            fn(*a, **kw)
        return cm.exception.code

    def test_empty_store(self):
        self.assertEqual(self.store.list_names(), [])
        self.assertFalse(self.root.exists())  # чтение ничего не создаёт

    def test_create_load_list_delete(self):
        self.store.create(NET)
        self.assertEqual(self.store.list_names(), ["demo-mesh"])
        self.assertEqual(self.store.load("demo-mesh"), NET)
        self.store.delete("demo-mesh")
        self.assertEqual(self.store.list_names(), [])

    def test_permissions(self):
        self.store.create(NET)
        mode = lambda p: stat.S_IMODE(os.stat(p).st_mode)  # noqa: E731
        self.assertEqual(mode(self.root), 0o700)
        self.assertEqual(mode(self.root / "networks"), 0o700)
        self.assertEqual(mode(self.root / "networks" / "demo-mesh.yaml"), 0o600)

    def test_existing_root_permissions_are_not_changed(self):
        self.root.mkdir(mode=0o755)
        self.root.chmod(0o755)
        self.store.create(NET)
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o755)

    def test_no_temp_files_left(self):
        self.store.create(NET)
        self.assertEqual([p.name for p in (self.root / "networks").iterdir()], ["demo-mesh.yaml"])

    def test_errors(self):
        self.assertEqual(self.code(self.store.load, "nope"), "network_not_found")
        self.assertEqual(self.code(self.store.delete, "nope"), "network_not_found")
        self.store.create(NET)
        self.assertEqual(self.code(self.store.create, NET), "network_exists")

    def test_name_cannot_escape_directory(self):
        for bad in ("../x", "a/b", "..", "", "A", "x" * 40):
            self.assertEqual(self.code(self.store.load, bad), "invalid_input", bad)

    def test_update_validates_whole_result_and_keeps_old_on_failure(self):
        self.store.create(NET)
        before = (self.root / "networks" / "demo-mesh.yaml").read_text()
        self.assertEqual(self.code(self.store.update, "demo-mesh", lambda d: {**d, "hosts": d["hosts"][:1]}), "invalid_config")
        self.assertEqual((self.root / "networks" / "demo-mesh.yaml").read_text(), before)

    def test_update_cannot_rename(self):
        self.store.create(NET)
        self.assertEqual(self.code(self.store.update, "demo-mesh", lambda d: {**d, "name": "other"}), "invalid_input")

    def test_corrupted_file_is_reported_as_state_error(self):
        self.store.create(NET)
        path = self.root / "networks" / "demo-mesh.yaml"
        data = yaml.safe_load(path.read_text())
        data["hosts"] = []
        path.write_text(yaml.safe_dump(data))
        self.assertEqual(self.code(self.store.load, "demo-mesh"), "state_error")


if __name__ == "__main__":
    unittest.main()
