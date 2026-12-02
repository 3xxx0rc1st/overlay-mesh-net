"""AnsibleBackend: down и purge_host (ansible-playbook подменён, плейбуки как в test_ansible_backend)."""
import json
import unittest

import _bootstrap  # noqa: F401

from meshcore.errors import MeshError
from meshcore.revocation import add_revocations
from meshcore.keys import network_secrets_dir

from test_ansible_backend import NET, BackendTestBase

FP1, FP2 = "1" * 64, "2" * 64


def stopped(host, transport_awg=True, **override):
    services = {"nebula": "stopped", "amneziawg": "stopped" if transport_awg else "n/a", "firewall": "stopped"}
    services.update(override)
    return {"host": host, "changed": True, "services": services}


ALL_STOPPED = {h: stopped(h) for h in ("lh1", "node1", "node2")}
UNREACH = 'fatal: [node2]: UNREACHABLE! => {"changed": false, "msg": "Connection timed out", "unreachable": true}'


class DownTests(BackendTestBase):
    def test_all_hosts_stopped(self):
        backend = self.backend({"down.yml": [(0, "", ALL_STOPPED)]})
        res = backend.down(NET)
        self.assertEqual(res.state, "succeeded")
        self.assertEqual([h.state for h in res.hosts], ["stopped"] * 3)
        self.assertEqual(self.fake.order, ["down.yml"])
        json.dumps(res.to_dict())

    def test_subset_runs_only_selected_hosts(self):
        seen = []
        backend = self.backend({"down.yml": [(0, "", {"node1": stopped("node1")})]})
        fake = backend._runner

        def spy(cmd, env, cwd, timeout):
            with open(cmd[2], encoding="utf-8") as fh:
                seen.append(sorted(json.load(fh)["all"]["children"]["mesh"]["hosts"]))
            return fake(cmd, env, cwd, timeout)

        backend._runner = spy
        res = backend.down(NET, ["node1"])
        self.assertEqual(([h.host for h in res.hosts], seen), (["node1"], [["node1"]]))

    def test_unreachable_host_gives_partial(self):
        results = {h: stopped(h) for h in ("lh1", "node1")}
        backend = self.backend({"down.yml": [(4, UNREACH, results)]})
        res = backend.down(NET)
        self.assertEqual(res.state, "partial")
        node2 = next(h for h in res.hosts if h.host == "node2")
        self.assertEqual(node2.state, "unreachable")
        self.assertIn("Connection timed out", node2.diagnostic)

    def test_service_failure_is_reported_per_host(self):
        results = {**ALL_STOPPED, "node1": stopped("node1", nebula="failed")}
        res = self.backend({"down.yml": [(0, "", results)]}).down(NET)
        self.assertEqual(res.state, "partial")
        node1 = next(h for h in res.hosts if h.host == "node1")
        self.assertEqual((node1.state, node1.diagnostic), ("failed", "не удалось остановить: nebula"))

    def test_task_failure_names_the_task(self):
        out = ("TASK [lifecycle : Остановить и отключить службы Core] ***\n"
               'fatal: [lh1]: FAILED! => {"msg": "Access denied"}')
        res = self.backend({"down.yml": [(2, out, {h: stopped(h) for h in ("node1", "node2")})]}).down(NET)
        lh1 = res.hosts[0]
        self.assertEqual(lh1.state, "failed")
        self.assertIn("Остановить и отключить службы Core", lh1.diagnostic)
        self.assertIn("Access denied", lh1.diagnostic)

    def test_nothing_reached_is_failed(self):
        out = "\n".join(f'fatal: [{h}]: UNREACHABLE! => {{"msg": "no route"}}' for h in ("lh1", "node1", "node2"))
        self.assertEqual(self.backend({"down.yml": [(4, out, {})]}).down(NET).state, "failed")

    def test_unknown_host_is_rejected_before_running(self):
        backend = self.backend({"down.yml": [(0, "", {})]})
        with self.assertRaises(MeshError) as ctx:
            backend.down(NET, ["ghost"])
        self.assertEqual((ctx.exception.code, self.fake.calls), ("host_not_found", []))

    def test_ansible_missing_is_backend_error(self):
        with self.assertRaises(MeshError) as ctx:
            self.backend({"down.yml": [(1, "boom", {})]}).down(NET)
        self.assertEqual(ctx.exception.code, "backend_error")


class PurgeTests(BackendTestBase):
    PURGED = {"node2": {"host": "node2", "state": "purged", "changed": True},
              "fingerprints": {"host": "node2", "fingerprints": [FP2, FP1]}}

    def test_purged_returns_sorted_fingerprints(self):
        backend = self.backend({"decommission.yml": [(0, "", self.PURGED)]})
        res = backend.purge_host(NET, "node2")
        self.assertEqual((res.state, res.changed, res.fingerprints), ("purged", True, (FP1, FP2)))

    def test_host_name_is_passed_as_extra_var_and_playbook_sees_one_host(self):
        backend = self.backend({"decommission.yml": [(0, "", self.PURGED)]})
        backend.purge_host(NET, "node2")
        cmd = self.fake.calls[0]["cmd"]
        self.assertIn("meshcore_decommission_host=node2", cmd)
        self.assertEqual(cmd[cmd.index("meshcore_decommission_host=node2") - 1], "-e")

    def test_unreachable(self):
        res = self.backend({"decommission.yml": [(4, UNREACH, {})]}).purge_host(NET, "node2")
        self.assertEqual((res.state, res.diagnostic), ("unreachable", "Connection timed out"))

    def test_task_failure_is_failed_with_task_name(self):
        out = ('TASK [lifecycle : Убедиться, что на хосте развёрнута именно эта сеть] ***\n'
               'fatal: [node2]: FAILED! => {"msg": "CA не совпадает"}')
        res = self.backend({"decommission.yml": [(2, out, {})]}).purge_host(NET, "node2")
        self.assertEqual(res.state, "failed")
        self.assertIn("CA не совпадает", res.diagnostic)
        self.assertEqual(res.fingerprints, ())

    def test_host_purged_but_fingerprints_unreadable_is_failed(self):
        only_host = {"node2": self.PURGED["node2"]}
        out = ('TASK [nebula : Прочитать отпечатки сертификатов] ***\n'
               'fatal: [ctl]: FAILED! => {"msg": "нет nebula-cert"}')
        res = self.backend({"decommission.yml": [(2, out, only_host)]}).purge_host(NET, "node2")
        self.assertEqual(res.state, "failed")
        self.assertIn("нет nebula-cert", res.diagnostic)

    def test_malformed_fingerprints_file_is_treated_as_unreadable(self):
        bad = {**self.PURGED, "fingerprints": {"host": "node2", "fingerprints": ["zzz"]}}
        res = self.backend({"decommission.yml": [(0, "", bad)]}).purge_host(NET, "node2")
        self.assertEqual(res.state, "failed")

    def test_no_certs_issued_is_fine(self):
        empty = {**self.PURGED, "fingerprints": {"host": "node2", "fingerprints": []}}
        res = self.backend({"decommission.yml": [(0, "", empty)]}).purge_host(NET, "node2")
        self.assertEqual((res.state, res.fingerprints), ("purged", ()))

    def test_unknown_host(self):
        with self.assertRaises(MeshError) as ctx:
            self.backend({"decommission.yml": [(0, "", {})]}).purge_host(NET, "ghost")
        self.assertEqual(ctx.exception.code, "host_not_found")


class FingerprintsTests(BackendTestBase):
    OK = {"fingerprints": {"host": "node2", "fingerprints": [FP2, FP1]}}

    def test_reads_sorted_fingerprints_without_touching_the_host(self):
        backend = self.backend({"revoke.yml": [(0, "", self.OK)]})
        res = backend.certificate_fingerprints(NET, "node2")
        self.assertEqual((res.state, res.fingerprints), ("read", (FP1, FP2)))
        cmd = self.fake.calls[0]["cmd"]
        self.assertIn("meshcore_decommission_host=node2", cmd)
        self.assertEqual(self.fake.order, ["revoke.yml"])

    def test_host_may_be_absent_from_the_network(self):
        backend = self.backend({"revoke.yml": [(0, "", {"fingerprints": {"host": "ghost", "fingerprints": [FP1]}})]})
        res = backend.certificate_fingerprints(NET, "ghost")
        self.assertEqual((res.state, res.fingerprints), ("read", (FP1,)))

    def test_failure_reports_controller_reason(self):
        out = 'TASK [nebula : Прочитать отпечатки сертификатов] ***\nfatal: [ctl]: FAILED! => {"msg": "bad cert"}'
        res = self.backend({"revoke.yml": [(2, out, {})]}).certificate_fingerprints(NET, "node2")
        self.assertEqual(res.state, "failed")
        self.assertIn("bad cert", res.diagnostic)

    def test_malformed_output_is_failed(self):
        bad = {"fingerprints": {"host": "node2", "fingerprints": ["zzz"]}}
        res = self.backend({"revoke.yml": [(0, "", bad)]}).certificate_fingerprints(NET, "node2")
        self.assertEqual(res.state, "failed")

    def test_empty_result_is_valid(self):
        res = self.backend({"revoke.yml": [(0, "", {"fingerprints": {"host": "node2", "fingerprints": []}})]}) \
            .certificate_fingerprints(NET, "node2")
        self.assertEqual((res.state, res.fingerprints), ("read", ()))


class BlocklistInInventoryTests(BackendTestBase):
    def test_revoked_fingerprints_reach_inventory_of_every_run(self):
        add_revocations(network_secrets_dir(self.root, NET.name), "old", [FP1])
        seen = []
        backend = self.backend({"check.yml": [(0, "", {})]})
        fake = backend._runner

        def spy(cmd, env, cwd, timeout):
            with open(cmd[2], encoding="utf-8") as fh:  # inventory существует только во время запуска
                seen.append(json.load(fh)["all"]["vars"]["meshcore_nebula_blocklist"])
            return fake(cmd, env, cwd, timeout)

        backend._runner = spy
        backend.check_hosts(NET)
        self.assertEqual(seen, [[FP1]])

    def test_empty_blocklist_by_default(self):
        seen = []
        backend = self.backend({"check.yml": [(0, "", {})]})
        fake = backend._runner

        def spy(cmd, env, cwd, timeout):
            with open(cmd[2], encoding="utf-8") as fh:
                seen.append(json.load(fh)["all"]["vars"]["meshcore_nebula_blocklist"])
            return fake(cmd, env, cwd, timeout)

        backend._runner = spy
        backend.check_hosts(NET)
        self.assertEqual(seen, [[]])


if __name__ == "__main__":
    unittest.main()
