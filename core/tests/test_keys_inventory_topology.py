import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
import yaml

from meshcore.config import parse_network
from meshcore.errors import MeshError
from meshcore.inventory import build_inventory
from meshcore.keys import AWG_PARAM_KEYS, ensure_awg_params, generate_awg_params, validate_awg_params
from meshcore.topology import build_topology

BASE = yaml.safe_load(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))


def net(**over):
    import copy
    data = copy.deepcopy(BASE)
    data.update(over)
    return parse_network(data)


def inv_of(network, tmp="/s"):
    p = Path(tmp)
    return build_inventory(network, secrets_dir=p / "keys", controller_cache_dir=p / "cache",
                           result_dir=p / "res", awg_params_file=p / "keys" / "awg-params.json")


class AwgParamsTests(unittest.TestCase):
    def test_generated_params_always_satisfy_constraints(self):
        for _ in range(500):
            params = generate_awg_params()
            self.assertEqual(set(params), set(AWG_PARAM_KEYS))
            validate_awg_params(params)

    def test_validator_rejects_bad_sets(self):
        good = generate_awg_params()
        bad_sets = [
            {**good, "Jmin": good["Jmax"]},
            {**good, "S2": good["S1"] + 56},
            {**good, "H2": good["H1"]},
            {**good, "H3": 4},
            {**good, "Jc": 0},
            {**good, "Jc": True},
            {k: v for k, v in good.items() if k != "H4"},
            "not a dict",
        ]
        for bad in bad_sets:
            with self.assertRaises(MeshError, msg=str(bad)):
                validate_awg_params(bad)

    def test_ensure_creates_private_file_and_is_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "keys" / "net"
            path = ensure_awg_params(d)
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            first = path.read_text()
            self.assertEqual(ensure_awg_params(d).read_text(), first)  # существующие параметры не перегенерируются

    def test_corrupted_file_is_an_error_not_silently_regenerated(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "awg-params.json").write_text("{broken")
            with self.assertRaises(MeshError) as cm:
                ensure_awg_params(d)
            self.assertEqual(cm.exception.code, "state_error")
            self.assertEqual((d / "awg-params.json").read_text(), "{broken")


class InventoryTests(unittest.TestCase):
    def test_structure_and_roles(self):
        inv = inv_of(net())
        hosts = inv["all"]["children"]["mesh"]["hosts"]
        self.assertEqual(set(hosts), {"lh1", "node1", "node2"})
        self.assertTrue(hosts["lh1"]["mesh_is_hub"] and hosts["lh1"]["mesh_is_lighthouse"] and hosts["lh1"]["mesh_is_relay"])
        self.assertFalse(hosts["node1"]["mesh_is_hub"])
        self.assertEqual(hosts["node1"]["ansible_user"], "deploy")
        self.assertTrue(hosts["node1"]["mesh_become"])
        self.assertFalse(hosts["lh1"]["mesh_become"])
        self.assertIn("ctl", inv["all"]["children"]["controller"]["hosts"])
        self.assertEqual(inv["all"]["children"]["controller"]["hosts"]["ctl"]["ansible_connection"], "local")

    def test_group_vars(self):
        v = inv_of(net())["all"]["vars"]
        self.assertEqual(v["meshcore_overlay_prefix"], 16)
        self.assertEqual(v["meshcore_hub_awg_ips"], ["10.67.0.1"])
        self.assertEqual(v["meshcore_lighthouses"], [{"name": "lh1", "overlay_ip": "100.64.0.1", "nebula_endpoint": "10.67.0.1:4242"}])
        self.assertEqual(v["meshcore_relays"], [{"name": "lh1", "overlay_ip": "100.64.0.1"}])
        self.assertEqual((v["meshcore_nebula_mtu"], v["meshcore_awg_mtu"]), (1300, 1420))

    def test_ipv6_endpoints_are_bracketed(self):
        data = {**BASE, "hosts": [dict(h) for h in BASE["hosts"]]}
        data["hosts"][0]["address"] = "2001:db8::10"
        inv = inv_of(parse_network(data))
        self.assertEqual(inv["all"]["children"]["mesh"]["hosts"]["lh1"]["mesh_awg_endpoint"], "[2001:db8::10]:443")

    def test_direct_transport_has_no_underlay_and_uses_public_address(self):
        data = {**BASE, "transport": "direct", "hosts": [{k: v for k, v in h.items() if k != "awg_ip"} for h in BASE["hosts"]]}
        inv = inv_of(parse_network(data))
        v = inv["all"]["vars"]
        self.assertEqual(v["meshcore_hub_awg_ips"], [])
        self.assertEqual(v["meshcore_lighthouses"][0]["nebula_endpoint"], "203.0.113.10:4242")
        self.assertNotIn("mesh_awg_ip", inv["all"]["children"]["mesh"]["hosts"]["lh1"])

    def test_key_file_is_expanded_and_inventory_has_no_secrets(self):
        inv = inv_of(net())
        text = json.dumps(inv).lower()
        self.assertEqual(inv["all"]["children"]["mesh"]["hosts"]["lh1"]["ansible_ssh_private_key_file"],
                         os.path.expanduser("~/.ssh/mesh_ed25519"))
        for word in ("password", "passphrase", "token", "private_key\":", "begin "):
            self.assertNotIn(word, text)
        json.dumps(inv)  # сериализуется без потерь


class TopologyTests(unittest.TestCase):
    def test_amneziawg_has_overlay_and_underlay(self):
        topo = build_topology(net())
        self.assertEqual([n["id"] for n in topo["nodes"]], ["lh1", "node1", "node2"])
        self.assertEqual([lk["id"] for lk in topo["links"]], ["overlay", "underlay"])
        self.assertEqual(topo["links"][1]["endpoints"][1], {"node": "node1", "interface": "awg0", "ip": "10.67.0.11"})
        self.assertEqual(topo["nodes"][0]["roles"], ["lighthouse", "relay"])

    def test_direct_has_only_overlay(self):
        data = {**BASE, "transport": "direct", "hosts": [{k: v for k, v in h.items() if k != "awg_ip"} for h in BASE["hosts"]]}
        topo = build_topology(parse_network(data))
        self.assertEqual([lk["id"] for lk in topo["links"]], ["overlay"])
        self.assertNotIn("underlay_ip", topo["nodes"][0])
        json.dumps(topo)


if __name__ == "__main__":
    unittest.main()
