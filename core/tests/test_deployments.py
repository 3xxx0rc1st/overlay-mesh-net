import os
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

from meshcore.deployments import DeploymentStore
from meshcore.errors import MeshError


class DeploymentStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ds = DeploymentStore(Path(self._tmp.name))

    def code(self, fn, *a):
        with self.assertRaises(MeshError) as cm:
            fn(*a)
        return cm.exception.code

    def test_create_get_list_latest(self):
        first = self.ds.create("demo", pid=os.getpid())
        second = self.ds.create("demo", dry_run=True, pid=os.getpid())
        self.assertEqual(first["state"], "pending")
        self.assertEqual(self.ds.get("demo", first["id"])["id"], first["id"])
        ids = [r["id"] for r in self.ds.list("demo")]
        self.assertEqual(set(ids), {first["id"], second["id"]})
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertEqual(self.ds.get("demo")["id"], ids[0])
        self.assertTrue(self.ds.get("demo", second["id"])["dry_run"])

    def test_files_are_private(self):
        rec = self.ds.create("demo", pid=os.getpid())
        path = Path(self._tmp.name) / "deployments" / "demo" / f"{rec['id']}.json"
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(path.parent.stat().st_mode & 0o777), "0o700")

    def test_errors(self):
        self.assertEqual(self.code(self.ds.get, "demo"), "deployment_not_found")
        self.assertEqual(self.code(self.ds.get, "demo", "20260101T000000Z-aaaaaa"), "deployment_not_found")
        for bad in ("../x", "latest2", "20260101-aaaaaa", ""):
            self.assertEqual(self.code(self.ds.get, "demo", bad), "invalid_input", bad)
        self.assertEqual(self.code(self.ds.list, "../x"), "invalid_input")

    def test_record_of_dead_process_is_reported_failed(self):
        rec = self.ds.create("demo", pid=2**22 + 12345)  # заведомо несуществующий pid
        rec["state"] = "running"
        self.ds.save(rec)
        got = self.ds.get("demo", rec["id"])
        self.assertEqual((got["state"], got["error"]["code"]), ("failed", "process_lost"))
        self.assertTrue(got["finished_at"])
        self.assertEqual(self.ds.get("demo", rec["id"])["state"], "failed")  # исправление сохранено

    def test_record_of_live_process_stays_running(self):
        rec = self.ds.create("demo", pid=os.getpid())
        rec["state"] = "running"
        self.ds.save(rec)
        self.assertEqual(self.ds.get("demo", rec["id"])["state"], "running")

    def test_finished_records_are_not_touched(self):
        rec = self.ds.create("demo", pid=2**22 + 1)
        rec["state"] = "succeeded"
        self.ds.save(rec)
        self.assertEqual(self.ds.get("demo", rec["id"])["state"], "succeeded")

    def test_lock_is_exclusive_and_released(self):
        with self.ds.lock("demo"):
            self.assertEqual(self.code(lambda: self.ds.lock("demo").__enter__()), "deployment_in_progress")
            with self.ds.lock("other"):  # другая сеть не блокируется
                pass
        with self.ds.lock("demo"):  # после выхода блокировка снята
            pass


if __name__ == "__main__":
    unittest.main()
