"""Проверки содержимого automation/ansible/: синтаксис плейбуков и рендер шаблонов ролей.

Запускаются только если в PATH есть ansible-playbook (pip install ansible-core), иначе пропускаются.
Хосты и сеть не нужны: плейбук рендера работает с connection=local и пишет файлы во временный каталог.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
import yaml

from meshcore.config import parse_network
from meshcore.inventory import build_inventory
from meshcore.keys import ensure_awg_params

ANSIBLE = shutil.which("ansible-playbook")
ANSIBLE_DIR = Path(__file__).resolve().parents[2] / "automation" / "ansible"
BASE = yaml.safe_load(_bootstrap.EXAMPLE.read_text(encoding="utf-8"))

RENDER_PLAYBOOK = """---
- name: render
  hosts: mesh
  connection: local
  gather_facts: false
  vars_files: ["{ad}/group_vars/all.yml", "{ad}/roles/nebula/defaults/main.yml"]
  tasks:
    - ansible.builtin.set_fact:
        awg_public_key: "PUB-{{{{ inventory_hostname }}}}"
        meshcore_awg_params: "{{{{ lookup('ansible.builtin.file', meshcore_awg_params_file) | from_json }}}}"
      no_log: true
    - ansible.builtin.file: {{path: "{out}/{{{{ inventory_hostname }}}}", state: directory}}
    - ansible.builtin.template: {{src: "{ad}/roles/nebula/templates/config.yml.j2", dest: "{out}/{{{{ inventory_hostname }}}}/nebula.yml"}}
    - ansible.builtin.template: {{src: "{ad}/roles/nebula/templates/meshcore-nebula.service.j2", dest: "{out}/{{{{ inventory_hostname }}}}/nebula.service"}}
    - ansible.builtin.template: {{src: "{ad}/roles/amneziawg/templates/awg.conf.j2", dest: "{out}/{{{{ inventory_hostname }}}}/awg0.conf"}}
      when: meshcore_transport == 'amneziawg'
    - ansible.builtin.template: {{src: "{ad}/roles/amneziawg/templates/meshcore-awg.service.j2", dest: "{out}/{{{{ inventory_hostname }}}}/awg.service"}}
      when: meshcore_transport == 'amneziawg'
    - ansible.builtin.template: {{src: "{ad}/roles/firewall/templates/meshcore.nft.j2", dest: "{out}/{{{{ inventory_hostname }}}}/firewall.nft"}}
      when: meshcore_transport == 'amneziawg'
"""


def parse_ini(text):
    """awg0.conf -> (interface: dict, peers: list[dict])."""
    interface, peers, cur = {}, [], None
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if line == "[Interface]":
            cur = interface
        elif line == "[Peer]":
            cur = {}
            peers.append(cur)
        else:
            key, _, value = line.partition("=")
            cur[key.strip()] = value.strip()
    return interface, peers


def ansible_env(tmp):
    return {**os.environ, "ANSIBLE_CONFIG": str(ANSIBLE_DIR / "ansible.cfg"), "ANSIBLE_ROLES_PATH": str(ANSIBLE_DIR / "roles"),
            "ANSIBLE_NOCOLOR": "1", "ANSIBLE_LOCAL_TEMP": str(tmp / "lt"), "ANSIBLE_HOME": str(tmp / "home")}


def run_ansible(tmp, *args):
    return subprocess.run([ANSIBLE, *args], env=ansible_env(tmp), cwd=ANSIBLE_DIR, capture_output=True, text=True, timeout=120)


def write_inventory(tmp, data):
    network = parse_network(data)
    keys = tmp / "keys"
    inv = build_inventory(network, secrets_dir=keys, controller_cache_dir=tmp / "cache",
                          result_dir=tmp / "results", awg_params_file=ensure_awg_params(keys))
    path = tmp / "inventory.json"
    path.write_text(json.dumps(inv))
    return path


def direct_variant():
    return {**BASE, "transport": "direct", "hosts": [{k: v for k, v in h.items() if k != "awg_ip"} for h in BASE["hosts"]]}


def render(tmp, data, case):
    """Рендерит шаблоны настоящих ролей для каждого хоста; возвращает каталог с результатами."""
    out = tmp / f"out-{case}"
    play = tmp / f"render-{case}.yml"
    play.write_text(RENDER_PLAYBOOK.format(ad=ANSIBLE_DIR, out=out))
    proc = run_ansible(tmp, "-i", str(write_inventory(tmp, data)), str(play))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return out


@unittest.skipUnless(ANSIBLE, "ansible-playbook не найден (pip install ansible-core)")
class SyntaxTests(unittest.TestCase):
    def test_playbooks_pass_syntax_check_for_both_transports(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            for data in (BASE, direct_variant()):
                inv = write_inventory(tmp, data)
                for playbook in ("check.yml", "deploy.yml", "status.yml"):
                    proc = run_ansible(tmp, "-i", str(inv), playbook, "--syntax-check")
                    self.assertEqual(proc.returncode, 0, f"{playbook}: {proc.stdout}{proc.stderr}")


@unittest.skipUnless(ANSIBLE, "ansible-playbook не найден (pip install ansible-core)")
class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name)
        cls.base_out = render(cls.tmp, BASE, "base")
        cls.direct_out = render(cls.tmp, direct_variant(), "direct")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_amneziawg_underlay_is_hub_and_spoke(self):
        out = self.base_out
        iface, peers = parse_ini((out / "lh1" / "awg0.conf").read_text())
        self.assertEqual((iface["Address"], iface["ListenPort"], iface["MTU"]), ("10.67.0.1/32", "443", "1420"))
        self.assertEqual(sorted(p["AllowedIPs"] for p in peers), ["10.67.0.11/32", "10.67.0.12/32"])
        self.assertTrue(all("Endpoint" not in p for p in peers))  # хаб не знает адресов клиентов

        iface, peers = parse_ini((out / "node1" / "awg0.conf").read_text())
        self.assertNotIn("ListenPort", iface)
        self.assertEqual(len(peers), 1)  # клиент <-> клиент пиров нет
        self.assertEqual((peers[0]["AllowedIPs"], peers[0]["Endpoint"], peers[0]["PersistentKeepalive"]),
                         ("10.67.0.1/32", "203.0.113.10:443", "25"))
        self.assertEqual(peers[0]["PublicKey"], "PUB-lh1")

    def test_awg_config_never_contains_private_key(self):
        out = self.base_out
        text = (out / "node1" / "awg0.conf").read_text()
        self.assertNotRegex(text, r"(?im)^\s*PrivateKey\s*=")
        self.assertIn("awg set %i private-key /etc/amneziawg/private.key", text)
        params = json.loads((self.tmp / "keys" / "awg-params.json").read_text())
        for key, value in params.items():
            self.assertRegex(text, rf"(?m)^{key} = {value}$")

    def test_nebula_client_config(self):
        out = self.base_out
        cfg = yaml.safe_load((out / "node1" / "nebula.yml").read_text())
        self.assertFalse(cfg["lighthouse"]["am_lighthouse"])
        self.assertEqual(cfg["lighthouse"]["hosts"], ["100.64.0.1"])
        self.assertEqual(cfg["static_host_map"], {"100.64.0.1": ["10.67.0.1:4242"]})
        self.assertEqual(cfg["listen"], {"host": "10.67.0.11", "port": 4242})
        self.assertEqual(cfg["lighthouse"]["remote_allow_list"], {"10.67.0.1/32": True, "0.0.0.0/0": False, "::/0": False})
        self.assertEqual(cfg["lighthouse"]["local_allow_list"]["10.67.0.0/24"], True)
        self.assertEqual((cfg["relay"]["use_relays"], cfg["relay"]["relays"], cfg["relay"]["am_relay"]), (True, ["100.64.0.1"], False))
        self.assertEqual((cfg["tun"]["dev"], cfg["tun"]["mtu"]), ("nebula1", 1300))
        self.assertFalse(cfg["punchy"]["punch"])
        self.assertEqual(cfg["firewall"]["inbound"], [{"port": "any", "proto": "any", "group": "mesh"}])

    def test_nebula_lighthouse_config(self):
        cfg = yaml.safe_load((self.base_out / "lh1" / "nebula.yml").read_text())
        self.assertTrue(cfg["lighthouse"]["am_lighthouse"])
        self.assertNotIn("hosts", cfg["lighthouse"])
        self.assertNotIn("static_host_map", cfg)
        self.assertTrue(cfg["relay"]["am_relay"])
        self.assertFalse(cfg["relay"]["use_relays"])  # единственный relay — он сам
        self.assertEqual(cfg["lighthouse"]["remote_allow_list"]["10.67.0.0/24"], True)

    def test_nebula_direct_transport(self):
        out = self.direct_out
        cfg = yaml.safe_load((out / "node1" / "nebula.yml").read_text())
        self.assertEqual(cfg["static_host_map"], {"100.64.0.1": ["203.0.113.10:4242"]})
        self.assertEqual(cfg["listen"], {"host": "0.0.0.0", "port": 4242})
        self.assertTrue(cfg["punchy"]["punch"])
        self.assertNotIn("local_allow_list", cfg["lighthouse"])
        self.assertFalse((out / "node1" / "awg0.conf").exists())
        self.assertNotIn("meshcore-awg", (out / "node1" / "nebula.service").read_text())

    def test_units_and_firewall(self):
        out = self.base_out
        self.assertIn("Requires=meshcore-awg.service", (out / "node1" / "nebula.service").read_text())
        awg_unit = (out / "node1" / "awg.service").read_text()
        self.assertIn("WG_QUICK_USERSPACE_IMPLEMENTATION=amneziawg-go", awg_unit)
        self.assertIn("awg-quick up awg0", awg_unit)
        nft = (out / "node1" / "firewall.nft").read_text()
        self.assertIn('iifname "awg0" udp dport 4242 accept', nft)
        self.assertIn('iifname "awg0" drop', nft)
        self.assertNotIn("flush ruleset", nft)  # чужие правила не трогаем

    def test_ipv6_public_address_endpoint(self):
        data = {**BASE, "hosts": [dict(h) for h in BASE["hosts"]]}
        data["hosts"][0]["address"] = "2001:db8::10"
        _, peers = parse_ini((render(self.tmp, data, "ipv6") / "node1" / "awg0.conf").read_text())
        self.assertEqual(peers[0]["Endpoint"], "[2001:db8::10]:443")

    def test_multiple_lighthouses_and_relays(self):
        data = {**BASE, "hosts": [dict(h) for h in BASE["hosts"]]}
        data["hosts"][1].update(roles=["lighthouse", "relay"])
        out = render(self.tmp, data, "multi")
        cfg = yaml.safe_load((out / "node2" / "nebula.yml").read_text())
        self.assertEqual(sorted(cfg["lighthouse"]["hosts"]), ["100.64.0.1", "100.64.0.11"])
        self.assertEqual(sorted(cfg["relay"]["relays"]), ["100.64.0.1", "100.64.0.11"])
        _, peers = parse_ini((out / "node2" / "awg0.conf").read_text())
        self.assertEqual(sorted(p["AllowedIPs"] for p in peers), ["10.67.0.1/32", "10.67.0.11/32"])
        cfg = yaml.safe_load((out / "node1" / "nebula.yml").read_text())  # relay не использует сам себя
        self.assertEqual(cfg["relay"]["relays"], ["100.64.0.1"])

    def test_no_diff_and_secret_free_defaults_in_ansible_cfg(self):
        cfg = (ANSIBLE_DIR / "ansible.cfg").read_text()
        self.assertRegex(cfg, r"(?ms)\[diff\]\s+always = False")
        self.assertNotIn("StrictHostKeyChecking=no", cfg)
        self.assertEqual(re.findall(r"(?m)^\s*(?:password|become_pass)", cfg), [])


class AutomationFilesTests(unittest.TestCase):
    """Не требует ansible: проверки, которые защищают инварианты безопасности."""

    @unittest.skipUnless(shutil.which("git"), "git не найден")
    def test_automation_files_are_not_swallowed_by_gitignore(self):
        # Регрессия: каталог automation/build/ попадал под правило `build/` в .gitignore и молча выпадал из патча.
        repo = Path(__file__).resolve().parents[2]
        if not (repo / ".git").exists():
            self.skipTest("не git-репозиторий")
        files = [str(p.relative_to(repo)) for p in (repo / "automation").rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        self.assertTrue(files)
        proc = subprocess.run(["git", "check-ignore", "--no-index", *files], cwd=repo, capture_output=True, text=True)
        self.assertEqual(proc.stdout.split(), [], "эти файлы игнорируются .gitignore и не попадут в патч")

    def test_amneziawg_go_is_pinned_by_commit_and_built_for_host_arch(self):
        defaults = yaml.safe_load((ANSIBLE_DIR / "roles/amneziawg/defaults/main.yml").read_text())
        self.assertRegex(defaults["amneziawg_go_commit"], r"^[0-9a-f]{40}$")
        self.assertRegex(defaults["amneziawg_go_tag"], r"^v\d+\.\d+\.\d+$")
        self.assertNotIn("master", json.dumps(defaults))
        self.assertNotIn("amneziawg_go_artifacts", json.dumps(defaults))  # хостинг артефактов не нужен
        build = (ANSIBLE_DIR / "roles/amneziawg/tasks/build.yml").read_text()
        for needle in ("-trimpath", 'CGO_ENABLED: "0"', "GOARCH:", "meshcore_arch", "git rev-parse HEAD", "creates:"):
            self.assertIn(needle, build)
        self.assertIn("update: false", build)
        deploy = (ANSIBLE_DIR / "deploy.yml").read_text()
        self.assertLess(deploy.index("tasks_from: build"), deploy.index("tasks_from: prepare"))  # сборка раньше раздачи

    def test_pinned_artifacts_have_real_looking_checksums(self):
        nebula = yaml.safe_load((ANSIBLE_DIR / "roles/nebula/defaults/main.yml").read_text())
        for arch in ("amd64", "arm64"):
            self.assertRegex(nebula["nebula_artifacts"][arch]["sha256"], r"^[0-9a-f]{64}$")
        awg = yaml.safe_load((ANSIBLE_DIR / "roles/amneziawg/defaults/main.yml").read_text())
        self.assertRegex(awg["amneziawg_tools_artifacts"]["amd64"]["sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("latest", json.dumps(awg) + json.dumps(nebula))

    def test_tasks_handling_secrets_use_no_log(self):
        text = (ANSIBLE_DIR / "roles/amneziawg/tasks/configure.yml").read_text()
        self.assertGreaterEqual(text.count("no_log:"), 2)

    def test_nebula_pinned_versions_match_lab_dockerfile(self):
        lab = (Path(__file__).resolve().parents[2] / "lab" / "Dockerfile").read_text()
        nebula = yaml.safe_load((ANSIBLE_DIR / "roles/nebula/defaults/main.yml").read_text())
        self.assertIn(f"NEBULA_VERSION={nebula['nebula_version']}", lab)
        for arch in ("amd64", "arm64"):
            self.assertIn(nebula["nebula_artifacts"][arch]["sha256"], lab)


if __name__ == "__main__":
    unittest.main()
