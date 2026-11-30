"""Топология сети из конфигурации. Не зависит от backend'а и от доступности хостов."""

from __future__ import annotations

from typing import Any

from meshcore.models import Network, Transport

TOPOLOGY_VERSION = "1.0"


def build_topology(network: Network) -> dict[str, Any]:
    awg = network.transport is Transport.AMNEZIAWG
    nodes = []
    for h in network.hosts:
        node: dict[str, Any] = {"id": h.name, "roles": [r.value for r in h.roles], "address": h.address, "overlay_ip": h.overlay_ip}
        if awg:
            node["underlay_ip"] = h.awg_ip
        nodes.append(node)

    links: list[dict[str, Any]] = [{
        "id": "overlay", "kind": "overlay", "technology": "nebula", "subnet": network.overlay_cidr,
        "endpoints": [{"node": h.name, "interface": "nebula1", "ip": h.overlay_ip} for h in network.hosts],
    }]
    if awg:
        links.append({
            "id": "underlay", "kind": "underlay", "technology": "amneziawg", "subnet": network.awg_subnet,
            "endpoints": [{"node": h.name, "interface": "awg0", "ip": h.awg_ip} for h in network.hosts],
        })
    return {
        "topology_version": TOPOLOGY_VERSION,
        "network": network.name,
        "transport": network.transport.value,
        "nodes": nodes,
        "links": links,
    }
