"""Формирование Ansible Inventory из модели сети.

Inventory содержит только адреса, имена, роли и пути к файлам (никаких секретов) и создаётся
на время запуска в каталоге 0700. Значения, попадающие в инвентарь, уже проверены схемой
(имена, IP, DNS-имена, порты, пути без шаблонных конструкций).
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Any, Sequence

from meshcore.models import Host, Network, Role, Transport


def _endpoint(address: str, port: int) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def is_hub(host: Host) -> bool:
    """Хаб: публично достижимый узел (lighthouse или relay). Клиенты (node) могут быть за NAT."""
    return host.has_role(Role.LIGHTHOUSE) or host.has_role(Role.RELAY)


def build_inventory(
    network: Network, *, secrets_dir: Path, controller_cache_dir: Path, result_dir: Path, awg_params_file: Path,
    nebula_blocklist: Sequence[str] = (),
) -> dict[str, Any]:
    awg = network.transport is Transport.AMNEZIAWG
    prefix = ipaddress.ip_network(network.overlay_cidr).prefixlen

    hosts: dict[str, Any] = {}
    for h in network.hosts:
        hv: dict[str, Any] = {
            "ansible_host": h.address,
            "ansible_port": h.ssh.port,
            "ansible_user": h.ssh.user,
            "mesh_become": h.ssh.become,
            "mesh_address": h.address,
            "mesh_overlay_ip": h.overlay_ip,
            "mesh_roles": [r.value for r in h.roles],
            "mesh_is_lighthouse": h.has_role(Role.LIGHTHOUSE),
            "mesh_is_relay": h.has_role(Role.RELAY),
            "mesh_is_hub": is_hub(h),
        }
        if h.ssh.key_file:
            hv["ansible_ssh_private_key_file"] = os.path.expanduser(h.ssh.key_file)
        if awg:
            hv["mesh_awg_ip"] = h.awg_ip
            hv["mesh_awg_endpoint"] = _endpoint(h.address, network.awg_port)
        hosts[h.name] = hv

    lighthouses = [
        {"name": h.name, "overlay_ip": h.overlay_ip,
         "nebula_endpoint": _endpoint(h.awg_ip if awg else h.address, network.nebula_port)}
        for h in network.with_role(Role.LIGHTHOUSE)
    ]
    relays = [{"name": h.name, "overlay_ip": h.overlay_ip} for h in network.with_role(Role.RELAY)]

    variables: dict[str, Any] = {
        "meshcore_network": network.name,
        "meshcore_overlay_cidr": network.overlay_cidr,
        "meshcore_overlay_prefix": prefix,
        "meshcore_transport": network.transport.value,
        "meshcore_nebula_port": network.nebula_port,
        "meshcore_nebula_mtu": network.nebula_mtu,
        "meshcore_awg_port": network.awg_port,
        "meshcore_awg_mtu": network.awg_mtu,
        "meshcore_awg_subnet": network.awg_subnet,
        "meshcore_lighthouses": lighthouses,
        "meshcore_relays": relays,
        "meshcore_hub_awg_ips": [h.awg_ip for h in network.hosts if awg and is_hub(h)],
        "meshcore_secrets_dir": str(secrets_dir),
        "meshcore_controller_cache_dir": str(controller_cache_dir),
        "meshcore_result_dir": str(result_dir),
        "meshcore_awg_params_file": str(awg_params_file),
        "meshcore_nebula_blocklist": list(nebula_blocklist),
    }
    return {
        "all": {
            "vars": variables,
            "children": {
                "mesh": {"hosts": hosts},
                # Контроллер: локальные шаги (PKI, запись результатов). Интерпретатор — тот, что запустил ansible-playbook.
                "controller": {"hosts": {"ctl": {
                    "ansible_connection": "local",
                    "ansible_python_interpreter": "{{ ansible_playbook_python }}",
                }}},
            },
        }
    }
