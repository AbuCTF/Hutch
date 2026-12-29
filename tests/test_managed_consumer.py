"""Contract examples for a host that owns installation. No installer or browser starts here."""

import json
import sys

import pytest

from hutch import __version__, doctor


class FakeHost:
    def __init__(self, record):
        self.record = record

    def status(self):
        if not self.record.get("version"):
            return {"state": "missing", "code": "MISSING"}
        return doctor.embedded_status(browser=sys.executable, required_version=self.record["version"])

    def begin(self, operation, action, digest, consent):
        key = [action, digest]
        previous = self.record.get(operation)
        if previous:
            return previous["state"] if previous["key"] == key else "ID_CONFLICT"
        if consent != digest:
            return "DECLINED"
        self.record[operation] = {"key": key, "state": "pending", "seq": 0}
        return "pending"

    def receive(self, operation, seq, phase):
        op = self.record[operation]
        if seq <= op["seq"] or op["state"] != "pending":
            return
        if seq != op["seq"] + 1:
            raise ValueError("replay required")
        op["seq"] = seq
        if phase in ("canceled", "failed"):
            op["state"] = phase
        elif phase == "ready":
            op["state"] = phase
            if op["key"][0] == "remove":
                self.record["version"] = None
            else:
                self.record["version"] = __version__
                self.record["opens"] = self.record.get("opens", 0) + 1


def test_scheduler_restarts_after_verification_and_resumes_once():
    host = FakeHost({})
    assert host.status()["code"] == "MISSING"
    assert host.begin("one", "install", "A", None) == "DECLINED"
    assert not host.record
    assert host.begin("one", "install", "A", "A") == "pending"
    host.receive("one", 1, "download")
    host.receive("one", 2, "verify")
    host = FakeHost(json.loads(json.dumps(host.record)))
    assert host.begin("one", "install", "A", "A") == "pending"
    assert host.begin("one", "install", "B", "B") == "ID_CONFLICT"
    with pytest.raises(ValueError, match="replay"):
        host.receive("one", 5, "ready")
    for seq, phase in enumerate(["verify", "install", "browser_check", "activate", "ready"], 2):
        host.receive("one", seq, phase)
    host.receive("one", 6, "ready")
    assert host.status()["state"] == "unprobed"
    assert host.record["opens"] == 1


@pytest.mark.parametrize("phase", ["canceled", "failed"])
def test_maintenance_preserves_active_slot_and_profile(phase):
    host = FakeHost({"version": __version__, "profile": "owned"})
    assert host.begin("first", "repair", "A", "A") == "pending"
    host.receive("first", 1, phase)
    host.receive("first", 2, "ready")
    assert host.status()["state"] == "unprobed" and "opens" not in host.record
    assert host.begin("second", "remove", "A", "A") == "pending"
    host.receive("second", 1, "ready")
    assert host.status()["state"] == "missing" and host.record["profile"] == "owned"
