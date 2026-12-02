"""down.yml, decommission.yml и blocklist в конфигурации Nebula.

Запускаются, если в PATH есть ansible-playbook. «Хост» — локальное подключение с каталогами во временной папке;
systemctl, ip, nft, ufw подменены скриптами, а nebula-cert на контроллере — скриптом, печатающим JSON с отпечатком.
Это проверяет логику плейбуков и идемпотентность, но не настоящий systemd (на живых хостах не прогонялось).
"""
import json
import os
import platform
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401
import yaml

from meshcore.config import parse_network
from meshcore.inventory import build_inventory
from meshcore.keys import ensure_awg_params

from test_ansible_content import ANSIBLE, ANSIBLE_DIR, BASE, direct_variant, render, run_ansible, write_inventory

SYSTEMCTL = """#!/bin/bash
f() { [ -f "$STUB_UNITS/$1" ]; }
case "$1" in
  --version) echo "systemd 252 (252.22)";;
  show) u="${2//\\'/}"; if f "$u"; then printf 'Id=%s\\nLoadState=loaded\\nActiveState=active\\nSubState=running\\nUnitFileState=enabled\\n' "$u";
        else printf 'Id=%s\\nLoadState=not-found\\nActiveState=inactive\\nSubState=dead\\n' "$u"; fi;;
  is-enabled) f "${2//\\'/}" && echo enabled || { echo not-found; exit 1; };;
  list-unit-files) for x in "$STUB_UNITS"/*; do [ -e "$x" ] && echo "$(basename "$x") enabled"; done;;
  *) echo "systemctl $*" >> "$STUB_LOG";;
esac
exit 0
"""
IP = """#!/bin/bash
echo "ip $*" >> "$STUB_LOG"
if [ "$1" = "-o" ] && [ "$2" = link ]; then [ -f "$STUB_STATE/$4" ] && exit 0 || exit 1; fi
if [ "$1" = link ] && [ "$2" = delete ]; then rm -f "$STUB_STATE/$3"; fi
exit 0
"""
NFT = """#!/bin/bash
echo "nft $*" >> "$STUB_LOG"
[ "$1" = list ] && { [ -f "$STUB_STATE/nft-meshcore" ] && exit 0 || exit 1; }
[ "$1" = delete ] && rm -f "$STUB_STATE/nft-meshcore"
exit 0
"""
UFW = """#!/bin/bash
echo "ufw $*" >> "$STUB_LOG"
if [ "$1" = status ]; then echo "Status: active"; [ -f "$STUB_STATE/ufw-rule" ] && echo "443/udp                    ALLOW       Anywhere                   # meshcore"; fi
[ "$1" = delete ] && rm -f "$STUB_STATE/ufw-rule"
exit 0
"""
NEBULA_CERT = """#!/bin/bash
# nebula-cert print -json -path FILE: отпечаток берётся из содержимого файла сертификата
echo "{\\"details\\":{},\\"fingerprint\\":\\"$(cat "$4")\\",\\"signature\\":\\"x\\"}"
"""
FP1, FP2 = "1" * 64, "2" * 64


@unittest.skipUnless(ANSIBLE, "ansible-playbook не найден (pip install ansible-core)")
class SyntaxTests(unittest.TestCase):
    def test_lifecycle_playbooks_pass_syntax_check_for_both_transports(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            for data in (BASE, direct_variant()):
                inv = write_inventory(tmp, data)
                for playbook in ("down.yml", "decommission.yml", "revoke.yml"):
                    proc = run_ansible(tmp, "-i", str(inv), playbook, "--syntax-check", "-e", "meshcore_decommission_host=node1")
                    self.assertEqual(proc.returncode, 0, f"{playbook}: {proc.stdout}{proc.stderr}")


@unittest.skipUnless(ANSIBLE, "ansible-playbook не найден (pip install ansible-core)")
class BlocklistRenderTests(unittest.TestCase):
    def test_blocklist_is_rendered_on_every_host_and_config_is_unchanged_without_it(self):
        with tempfile.TemporaryDirectory() as t:
            tmp = Path(t)
            plain = render(tmp, BASE, "plain")
            for host in ("lh1", "node1", "node2"):
                self.assertNotIn("blocklist", (plain / host / "nebula.yml").read_text())
            network = parse_network(BASE)
            keys = tmp / "keys"
            inv = build_inventory(network, secrets_dir=keys, controller_cache_dir=tmp / "cache", result_dir=tmp / "results",
                                  awg_params_file=ensure_awg_params(keys), nebula_blocklist=[FP1, FP2])
            self.assertEqual(inv["all"]["vars"]["meshcore_nebula_blocklist"], [FP1, FP2])
            path = tmp / "inventory-bl.json"
            path.write_text(json.dumps(inv))
            from test_ansible_content import RENDER_PLAYBOOK
            out = tmp / "out-bl"
            play = tmp / "render-bl.yml"
            play.write_text(RENDER_PLAYBOOK.format(ad=ANSIBLE_DIR, out=out))
            proc = run_ansible(tmp, "-i", str(path), str(play))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            for host in ("lh1", "node1", "node2"):
                cfg = yaml.safe_load((out / host / "nebula.yml").read_text())
                self.assertEqual(cfg["pki"]["blocklist"], [FP1, FP2])
                self.assertEqual(cfg["pki"]["cert"], "/etc/nebula/host.crt")


@unittest.skipUnless(ANSIBLE and platform.machine() in ("x86_64", "aarch64"), "нужен ansible-playbook и x86_64/aarch64")
class PurgeOnStubHostTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        r = self.root = self.tmp / "root"
        for d in ("systemd", "nebula", "awg", "meshcore", "bin", "cache", "state", "sysctl", "modules", "stubs"):
            (r / d).mkdir(parents=True)
        for name, body in (("systemctl", SYSTEMCTL), ("ip", IP), ("nft", NFT), ("ufw", UFW)):
            script = r / "stubs" / name
            script.write_text(body)
            script.chmod(0o755)
        self.install_host()
        self.setup_controller()
        self.inventory = self.local_inventory()

    # ---- подготовка -------------------------------------------------------------------------
    def install_host(self):
        r = self.root
        for unit in ("meshcore-nebula.service", "meshcore-awg.service", "meshcore-firewall.service"):
            (r / "systemd" / unit).write_text("x")
        (r / "nebula" / "ca.crt").write_text("CA-OF-THIS-NETWORK\n")
        (r / "nebula" / "host.key").write_text("secret")
        (r / "awg" / "awg0.conf").write_text("secret")
        (r / "meshcore" / "firewall.nft").write_text("x")
        (r / "sysctl" / "90.conf").write_text("x")
        (r / "modules" / "m.conf").write_text("tun")
        (r / "cache" / "blob").write_text("x")
        for b in ("nebula", "nebula-cert", "amneziawg-go", "awg", "awg-quick"):
            (r / "bin" / b).write_text("x")
        for obj in ("awg0", "nebula1", "nft-meshcore", "ufw-rule"):
            (r / "state" / obj).write_text("x")

    def setup_controller(self):
        keys = self.tmp / "keys"
        (keys / "nebula" / "certs").mkdir(parents=True)
        (keys / "nebula" / "ca.crt").write_text("CA-OF-THIS-NETWORK\n")
        # два сертификата node1 (после смены IP остаётся старый файл) и сертификат чужого хоста
        (keys / "nebula" / "certs" / "node1_100.64.0.12_aaaaaaaaaa.crt").write_text(FP1)
        (keys / "nebula" / "certs" / "node1_100.64.0.12_bbbbbbbbbb.crt").write_text(FP2)
        (keys / "nebula" / "certs" / "node2_100.64.0.13_cccccccccc.crt").write_text("f" * 64)
        version = yaml.safe_load((ANSIBLE_DIR / "roles/nebula/defaults/main.yml").read_text())["nebula_version"]
        arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
        ctl = self.tmp / "cache" / f"nebula-{version}-{arch}"
        ctl.mkdir(parents=True)
        (ctl / "nebula-cert").write_text(NEBULA_CERT)
        (ctl / "nebula-cert").chmod(0o755)

    def local_inventory(self):
        network = parse_network(BASE)
        keys = self.tmp / "keys"
        results = self.tmp / "results"
        results.mkdir()
        inv = build_inventory(network, secrets_dir=keys, controller_cache_dir=self.tmp / "cache", result_dir=results,
                              awg_params_file=ensure_awg_params(keys))
        hosts = inv["all"]["children"]["mesh"]["hosts"]
        inv["all"]["children"]["mesh"]["hosts"] = {"node1": {**hosts["node1"], "ansible_connection": "local", "mesh_become": False}}
        path = self.tmp / "inv.json"
        path.write_text(json.dumps(inv))
        return path

    def play(self, playbook):
        r = self.root
        env = {**os.environ, "ANSIBLE_CONFIG": str(ANSIBLE_DIR / "ansible.cfg"), "ANSIBLE_ROLES_PATH": str(ANSIBLE_DIR / "roles"),
               "ANSIBLE_NOCOLOR": "1", "ANSIBLE_LOCAL_TEMP": str(self.tmp / "lt"), "ANSIBLE_HOME": str(self.tmp / "home"),
               "PATH": f"{r / 'stubs'}:{os.environ['PATH']}", "STUB_UNITS": str(r / "systemd"),
               "STUB_STATE": str(r / "state"), "STUB_LOG": str(self.tmp / "stub.log")}
        overrides = {"meshcore_nebula_dir": r / "nebula", "meshcore_awg_dir": r / "awg", "meshcore_firewall_dir": r / "meshcore",
                     "meshcore_systemd_dir": r / "systemd", "meshcore_sysctl_file": r / "sysctl" / "90.conf",
                     "meshcore_modules_file": r / "modules" / "m.conf", "meshcore_bin_dir": r / "bin", "meshcore_cache_dir": r / "cache",
                     "meshcore_decommission_host": "node1", "mesh_is_hub": "true"}
        cmd = [ANSIBLE, "-i", str(self.inventory), playbook] + [a for k, v in overrides.items() for a in ("-e", f"{k}={v}")]
        for old in (self.tmp / "results").glob("*.json"):
            old.unlink()
        return subprocess.run(cmd, env=env, cwd=ANSIBLE_DIR, capture_output=True, text=True, timeout=180)

    def result(self, name="node1"):
        return json.loads((self.tmp / "results" / f"{name}.json").read_text())

    def leftovers(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file() and "stubs" not in p.parts)

    # ---- проверки ---------------------------------------------------------------------------
    def test_decommission_removes_everything_reports_fingerprints_and_is_idempotent(self):
        proc = self.play("decommission.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(self.result(), {"host": "node1", "state": "purged", "changed": True})
        fp = self.result("fingerprints")
        self.assertEqual((fp["host"], fp["fingerprints"]), ("node1", [FP1, FP2]))  # только сертификаты node1
        log = (self.tmp / "stub.log").read_text()
        self.assertIn("ufw delete allow 443/udp", log)
        self.assertIn("nft delete table inet meshcore", log)
        # повторный запуск на чистом хосте: ничего не меняется, отпечатки те же
        proc = self.play("decommission.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse(self.result()["changed"])

    def test_foreign_network_is_not_touched(self):
        (self.root / "nebula" / "ca.crt").write_text("CA-OF-ANOTHER-NETWORK\n")
        before = self.leftovers()
        proc = self.play("decommission.yml")
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("на хосте другая сеть", proc.stdout + proc.stderr)
        self.assertEqual(self.leftovers(), before)
        self.assertFalse((self.tmp / "results" / "node1.json").exists())

    def test_foreign_ufw_rule_is_kept(self):
        (self.root / "stubs" / "ufw").write_text(UFW.replace("# meshcore", "# something-else"))
        proc = self.play("decommission.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn("ufw delete", (self.tmp / "stub.log").read_text())

    def test_revoke_reads_fingerprints_and_never_touches_the_host(self):
        before = self.leftovers()
        proc = self.play("revoke.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        fp = self.result("fingerprints")
        self.assertEqual((fp["host"], fp["fingerprints"]), ("node1", [FP1, FP2]))
        self.assertEqual(self.leftovers(), before)
        log = (self.tmp / "stub.log").read_text() if (self.tmp / "stub.log").exists() else ""
        # сбор фактов о контроллере (в тесте это та же машина) вызывает `ip`, но не службы, nftables, ufw и не удаляет интерфейсы
        self.assertEqual([ln for ln in log.splitlines() if not ln.startswith("ip ")], [])
        self.assertNotIn("link delete", log)
        self.assertFalse((self.tmp / "results" / "node1.json").exists())

    def test_revoke_for_host_without_certificates_gives_empty_list(self):
        for cert in (self.tmp / "keys" / "nebula" / "certs").glob("node1_*"):
            cert.unlink()
        proc = self.play("revoke.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.result("fingerprints")["fingerprints"], [])

    def test_down_keeps_configuration(self):
        before = [p for p in self.leftovers()]
        proc = self.play("down.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        res = self.result()
        self.assertEqual(res["services"], {"nebula": "stopped", "amneziawg": "stopped", "firewall": "stopped"})
        self.assertEqual(self.leftovers(), before)  # ничего не удалено
        log = (self.tmp / "stub.log").read_text()
        for unit in ("meshcore-nebula.service", "meshcore-awg.service", "meshcore-firewall.service"):
            self.assertIn(f"systemctl stop {unit}", log)
            self.assertIn(f"systemctl disable {unit}", log)
        self.assertLess(log.index("stop meshcore-nebula"), log.index("stop meshcore-awg"))  # сначала Nebula

    def test_down_on_host_without_units_is_not_an_error(self):
        for unit in (self.root / "systemd").iterdir():
            unit.unlink()
        proc = self.play("down.yml")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        res = self.result()
        self.assertFalse(res["changed"])
        self.assertEqual(set(res["services"].values()), {"not_installed"})


if __name__ == "__main__":
    unittest.main()
