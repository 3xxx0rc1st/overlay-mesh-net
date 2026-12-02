"""Примеры в core/docs/agent-contract.md должны быть валидным JSON и содержать обязательные поля контракта."""
import json
import re
import unittest
from pathlib import Path

import _bootstrap  # noqa: F401

DOC = Path(__file__).resolve().parents[1] / "docs" / "agent-contract.md"
SNAPSHOT_KEYS = {"agent_contract_version", "network", "host", "agent", "seq", "observed_at", "state", "services", "peers", "details"}
EVENT_KEYS = {"event_id", "seq", "type", "severity", "occurred_at", "data"}
HOST_STATUS_KEYS = {"state", "services", "peers", "details", "diagnostic"}  # поля HostStatus, которые снимок повторяет


class AgentContractDocTests(unittest.TestCase):
    def examples(self):
        return [json.loads(b) for b in re.findall(r"```json\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)]

    def test_examples_are_valid_json_and_match_the_contract(self):
        examples = self.examples()
        self.assertEqual(len(examples), 2)
        snapshot, batch = examples
        self.assertLessEqual(SNAPSHOT_KEYS, set(snapshot))
        self.assertEqual(snapshot["agent_contract_version"], "1.0")
        self.assertIn(snapshot["state"], {"running", "degraded", "stopped", "unknown"})
        self.assertEqual(batch["agent_contract_version"], "1.0")
        for event in batch["events"]:
            self.assertLessEqual(EVENT_KEYS, set(event))
            self.assertIn(event["severity"], {"info", "warning", "error"})

    def test_snapshot_reuses_host_status_fields(self):
        from dataclasses import fields
        from meshcore.backends.base import HostStatus
        names = {f.name for f in fields(HostStatus)}
        self.assertLessEqual(HOST_STATUS_KEYS, names)
        self.assertLessEqual(HOST_STATUS_KEYS, set(self.examples()[0]))

    def test_event_types_in_examples_are_documented(self):
        text = DOC.read_text(encoding="utf-8")
        for event in self.examples()[1]["events"]:
            self.assertIn(f"`{event['type']}`", text)


if __name__ == "__main__":
    unittest.main()
