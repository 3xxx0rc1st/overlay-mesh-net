import unittest

import _bootstrap  # noqa: F401

from meshcore.backends.base import Backend, HostCheck, HostStatus, NetworkStatus, Requirement


class ResultTypesTests(unittest.TestCase):
    def test_host_check_ok_requires_reachable_and_all_requirements(self):
        good = HostCheck("h", True, (Requirement("python3", True), Requirement("tun", True)))
        self.assertTrue(good.ok)
        self.assertFalse(HostCheck("h", False, error="timeout").ok)
        self.assertFalse(HostCheck("h", True, (Requirement("tun", False, "нет /dev/net/tun"),)).ok)
        self.assertTrue(good.to_dict()["ok"])

    def test_status_is_json_serialisable(self):
        import json
        st = NetworkStatus("n", "running", "2026-11-29T00:00:00+00:00", (HostStatus("h", "running", {"nebula": "running"}),))
        json.dumps(st.to_dict())

    def test_protocol_is_structural(self):
        class Fake:
            def check_hosts(self, network): return []
            def deploy(self, network, *, dry_run=False): ...
            def status(self, network): ...
            def topology(self, network): return {}

        backend: Backend = Fake()  # ядро не требует наследования, только методы
        self.assertEqual(backend.check_hosts(None), [])


if __name__ == "__main__":
    unittest.main()
