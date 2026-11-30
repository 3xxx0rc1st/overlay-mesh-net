import copy
import unittest

import _bootstrap  # noqa: F401
import yaml

from meshcore.config import dump_network, load_network, load_yaml, parse_network
from meshcore.errors import MeshError
from meshcore.models import Role, Transport

BASE = yaml.safe_load(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))


def cfg(**changes):
    data = copy.deepcopy(BASE)
    data.update(changes)
    return data


def errors_of(data):
    with unittest.TestCase().assertRaises(MeshError) as cm:
        parse_network(data)
    return cm.exception


def paths(exc):
    return {d["path"] for d in exc.details}


class ValidConfigTests(unittest.TestCase):
    def test_example_is_valid(self):
        net = parse_network(BASE)
        self.assertEqual(net.name, "demo-mesh")
        self.assertEqual(net.transport, Transport.AMNEZIAWG)
        self.assertEqual([h.name for h in net.with_role(Role.LIGHTHOUSE)], ["lh1"])
        self.assertEqual(net.host("node1").roles, (Role.NODE,))

    def test_become_defaults_from_user(self):
        net = parse_network(BASE)
        self.assertFalse(net.host("lh1").ssh.become)
        self.assertTrue(net.host("node1").ssh.become)

    def test_roundtrip_through_yaml(self):
        net = parse_network(BASE)
        self.assertEqual(load_network(dump_network(net)), net)

    def test_json_is_accepted(self):
        import json
        self.assertEqual(load_network(json.dumps(BASE)).name, "demo-mesh")

    def test_direct_transport_without_awg_ip(self):
        data = cfg(transport="direct")
        for h in data["hosts"]:
            h.pop("awg_ip")
        self.assertEqual(parse_network(data).transport, Transport.DIRECT)

    def test_dns_name_is_lowercased(self):
        data = cfg()
        data["hosts"][2]["address"] = "Node2.Example.ORG"
        self.assertEqual(parse_network(data).host("node2").address, "node2.example.org")


class InvalidConfigTests(unittest.TestCase):
    def test_not_a_mapping(self):
        self.assertEqual(errors_of(["a"]).code, "invalid_config")
        self.assertEqual(errors_of(None).code, "invalid_config")

    def test_unknown_fields_are_rejected(self):
        data = cfg(colour="red")
        data["hosts"][0]["adress"] = "1.2.3.4"
        self.assertTrue({"colour", "hosts[0].adress"} <= paths(errors_of(data)))

    def test_version(self):
        for bad in (2, "1", True, None):
            self.assertIn("version", paths(errors_of(cfg(version=bad))), bad)

    def test_needs_lighthouse(self):
        data = cfg()
        data["hosts"][0]["roles"] = ["relay"]
        self.assertIn("hosts", paths(errors_of(data)))

    def test_needs_two_hosts(self):
        data = cfg(hosts=cfg()["hosts"][:1])
        self.assertIn("hosts", paths(errors_of(data)))

    def test_duplicates(self):
        data = cfg()
        data["hosts"][1]["overlay_ip"] = data["hosts"][2]["overlay_ip"]
        data["hosts"][1]["name"] = "lh1"
        data["hosts"][2]["address"] = data["hosts"][1]["address"]
        self.assertTrue({"hosts[2].overlay_ip", "hosts[1].name", "hosts[2].address"} <= paths(errors_of(data)))

    def test_overlay_ip_must_be_inside_subnet(self):
        for ip in ("10.0.0.5", "100.64.0.0", "100.64.255.255", "not-an-ip", "fd00::1"):
            data = cfg()
            data["hosts"][1]["overlay_ip"] = ip
            self.assertIn("hosts[1].overlay_ip", paths(errors_of(data)), ip)

    def test_awg_ip_rules(self):
        data = cfg()
        del data["hosts"][1]["awg_ip"]
        self.assertIn("hosts[1].awg_ip", paths(errors_of(data)))
        data = cfg(transport="direct")
        self.assertIn("hosts[1].awg_ip", paths(errors_of(data)))

    def test_awg_subnet_must_not_overlap_overlay(self):
        data = cfg(amneziawg={"port": 443, "subnet": "100.64.1.0/24"})
        self.assertIn("amneziawg.subnet", paths(errors_of(data)))

    def test_bad_subnets(self):
        for bad in ("100.64.0.1/16", "100.64.0.0/31", "fd00::/64", "nope", 5):
            self.assertIn("overlay_cidr", paths(errors_of(cfg(overlay_cidr=bad))), bad)

    def test_ports(self):
        for bad in (0, 65536, "4242", True, 1.5):
            self.assertIn("nebula.port", paths(errors_of(cfg(nebula={"port": bad}))), bad)

    def test_addresses(self):
        for bad in ("300.1.1.1", "0.0.0.0", "224.0.0.1", "bad_host!", "", 5, "a..b"):
            data = cfg()
            data["hosts"][1]["address"] = bad
            self.assertIn("hosts[1].address", paths(errors_of(data)), bad)

    def test_roles(self):
        data = cfg()
        data["hosts"][1]["roles"] = ["node", "node", "boss"]
        self.assertTrue({"hosts[1].roles[1]", "hosts[1].roles[2]"} <= paths(errors_of(data)))

    def test_ssh_section(self):
        data = cfg()
        data["hosts"][1]["ssh"] = {"user": "Bad User", "port": 70000, "become": "yes", "extra": 1}
        self.assertTrue(
            {"hosts[1].ssh.user", "hosts[1].ssh.port", "hosts[1].ssh.become", "hosts[1].ssh.extra"} <= paths(errors_of(data))
        )

    def test_all_errors_are_collected_at_once(self):
        data = cfg(name="BAD", transport="x")
        data["hosts"][1]["overlay_ip"] = "1.1.1.1"
        self.assertGreaterEqual(len(errors_of(data).details), 3)


class MtuAndPathTests(unittest.TestCase):
    def test_defaults_and_roundtrip(self):
        net = parse_network(BASE)
        self.assertEqual((net.nebula_mtu, net.awg_mtu), (1300, 1420))
        self.assertEqual(net.to_dict()["nebula"], {"port": 4242, "mtu": 1300})
        self.assertEqual(load_network(dump_network(net)), net)

    def test_mtu_range_and_consistency(self):
        for bad in (100, 9001, "1300", True):
            self.assertIn("nebula.mtu", paths(errors_of(cfg(nebula={"mtu": bad}))), bad)
        self.assertIn("amneziawg.mtu", paths(errors_of(cfg(amneziawg={"mtu": 100}))))
        # Nebula внутри AmneziaWG должен помещаться с запасом 60 байт
        self.assertIn("nebula.mtu", paths(errors_of(cfg(nebula={"mtu": 1400}))))
        self.assertEqual(parse_network(cfg(nebula={"mtu": 1360})).nebula_mtu, 1360)

    def test_mtu_relation_is_not_checked_without_underlay(self):
        data = cfg(transport="direct", nebula={"mtu": 1400})
        for h in data["hosts"]:
            h.pop("awg_ip")
        self.assertEqual(parse_network(data).nebula_mtu, 1400)

    def test_key_file_rejects_template_constructs(self):
        for bad in ("{{ lookup('pipe','id') }}", "~/.ssh/{% if x %}k{% endif %}", "a{#c#}b", "a\nb"):
            data = cfg()
            data["hosts"][1]["ssh"]["key_file"] = bad
            self.assertIn("hosts[1].ssh.key_file", paths(errors_of(data)), bad)


class SecretTests(unittest.TestCase):
    def test_secret_like_keys_are_rejected_and_values_not_echoed(self):
        samples = [
            ("password", "hunter2-SECRET"),
            ("ssh_password", "hunter2-SECRET"),
            ("private_key", "-----BEGIN OPENSSH PRIVATE KEY-----"),
            ("PrivateKey", "AAAA"),
            ("api-token", "t0ken"),
            ("psk", "abc"),
            ("become_pass", "abc"),
        ]
        for key, value in samples:
            data = cfg()
            data["hosts"][1]["ssh"][key] = value
            exc = errors_of(data)
            self.assertEqual(exc.code, "secret_in_config", key)
            self.assertEqual(paths(exc), {f"hosts[1].ssh.{key}"})
            self.assertNotIn(value, str(exc.to_dict()))

    def test_key_file_is_allowed(self):
        parse_network(BASE)  # в примере есть ssh.key_file

    def test_yaml_error_does_not_leak_document_content(self):
        with self.assertRaises(MeshError) as cm:
            load_yaml("name: demo\nfoo: [unclosed, SUPERSECRET\n")
        self.assertEqual(cm.exception.code, "invalid_config")
        self.assertNotIn("SUPERSECRET", cm.exception.message)


if __name__ == "__main__":
    unittest.main()
