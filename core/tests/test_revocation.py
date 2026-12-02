import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

from meshcore.errors import MeshError
from meshcore.revocation import add_revocations, blocklist, load_entries, revocation_path

FP1, FP2 = "a" * 64, "b" * 64


class RevocationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name) / "keys" / "net"

    def test_empty_when_no_file(self):
        self.assertEqual(blocklist(self.dir), [])
        self.assertEqual(load_entries(self.dir), [])

    def test_add_is_idempotent_and_returns_only_new(self):
        self.assertEqual(add_revocations(self.dir, "node1", [FP2, FP1, FP1]), [FP1, FP2])
        self.assertEqual(add_revocations(self.dir, "node1", [FP1]), [])
        self.assertEqual(blocklist(self.dir), [FP1, FP2])
        self.assertEqual(len(load_entries(self.dir)), 2)

    def test_file_is_private_and_atomic_format(self):
        add_revocations(self.dir, "node1", [FP1])
        path = revocation_path(self.dir)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        data = json.loads(path.read_text())
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["entries"][0]["host"], "node1")

    def test_fingerprint_is_normalised_and_validated(self):
        self.assertEqual(add_revocations(self.dir, "n", [FP1.upper()]), [FP1])
        for bad in ("short", "g" * 64, ""):
            with self.assertRaises(MeshError) as ctx:
                add_revocations(self.dir, "n", [bad])
            self.assertEqual(ctx.exception.code, "state_error")

    def test_corrupted_file_is_state_error(self):
        revocation_path(self.dir).parent.mkdir(parents=True)
        revocation_path(self.dir).write_text("{not json")
        with self.assertRaises(MeshError) as ctx:
            blocklist(self.dir)
        self.assertEqual(ctx.exception.code, "state_error")


if __name__ == "__main__":
    unittest.main()
