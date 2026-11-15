"""PCES client: wire format (docs/pces.md) and the four-step run (meshcore/pces.py). [pces patch]"""

from __future__ import annotations

import struct

import pytest

from meshcore_console.meshcore import pces
from meshcore_console.meshcore.pces import PcesRun

TAG = b"\x11\x22\x33\x44"
R1, R2 = "AA11" + "0" * 60, "BB22" + "0" * 60
TARGET_KEY = "CC33" + "0" * 60


def _path_reply(hops: list[str], metric=80, snr4=29, flags=0, status=0) -> bytes:
    body = bytes([1, pces.OP_PATH, status])
    if status == 0:
        body += struct.pack("<BbBB", metric, snr4, flags, len(hops)) + b"".join(bytes.fromhex(h) for h in hops)
    return TAG + body + bytes(5)   # AES padding after it, as delivered


def _info_reply() -> bytes:
    return TAG + bytes([1, pces.OP_INFO, 0]) + struct.pack("<HHHbB", 168, 197, 12, -30, 7)


# ---- wire format -------------------------------------------------------------------------------

def test_spec_example_round_trip() -> None:
    req = pces.path_request(bytes.fromhex("9e02"), b"", 2)
    assert bytes([pces.REQ_TYPE]) + req == bytes.fromhex("C501010202 9E02 00".replace(" ", ""))
    out = pces.decode_response(TAG + bytes.fromhex("01010050 1D020 29E02F7C3".replace(" ", "")), 2)
    assert out["status"] == pces.OK and out["metric"] == 80 and out["weakest_snr"] == 7.25
    assert out["hops"] == ["9E02", "F7C3"] and out["ends_at_server"] and not out["starts_at_server"]


def test_info_and_errors() -> None:
    info = pces.decode_response(_info_reply())
    assert (info["window_h"], info["links"], info["age_min"], info["limit_db"], info["sf"]) == (168, 197, 12, -7.5, 7)
    assert pces.decode_response(_path_reply([], status=pces.UNKNOWN_A))["status_name"] == "A unknown to PCES"
    assert pces.decode_response(TAG + b"\x01")["status"] == pces.BAD_REQUEST
    with pytest.raises(ValueError):
        pces.path_request(b"", b"", 5)


def test_marker() -> None:
    assert pces.is_pces_server(0xC502) and pces.is_pces_server(0xC503)
    assert not pces.is_pces_server(0xC501) and not pces.is_pces_server(0x1234) and not pces.is_pces_server(None)


def test_advert_feature1_is_decoded() -> None:
    from meshcore_console.meshcore.packet_codec import _parse_advert_payload

    app = bytes([0x83 | 0x20]) + struct.pack("<H", 0xC503) + b"Granite"
    payload = bytes.fromhex(TARGET_KEY) + struct.pack("<I", 1) + bytes(64) + app
    out = _parse_advert_payload(payload)
    assert out["advert_feature1"] == 0xC503 and out["advert_name"] == "Granite"


# ---- the run, against a fake radio --------------------------------------------------------------

class Fake:
    def __init__(self, *, node_type=2, path=None, first_hops=None, servers=None, replies=None,
                 trace_ok=True, real_ok=True):
        self.node_type, self.path = node_type, path if path is not None else ["AA11", "DD44"]
        self.first = first_hops if first_hops is not None else [{"name": "R1", "key": R1, "snr": 9.0},
                                                                {"name": "R2", "key": R2, "snr": 4.5}]
        self.servers = servers if servers is not None else [{"name": "Granite", "key": "EE" * 32}]
        self.replies = replies or {}
        self.trace_ok, self.real_ok = trace_ok, real_ok
        self.calls: list[tuple] = []
        self.route = ("old", 3)

    def pces_width(self): return 2
    def pces_target(self, name): return {"name": name, "key": TARGET_KEY, "node_type": self.node_type, "path": self.path}
    def pces_first_hops(self): return self.first
    def pces_servers(self): return self.servers
    def pces_login(self, room): self.calls.append(("login", room)); return {"success": True}

    def pces_request(self, room, data):
        self.calls.append(("request", data))
        if data[1] == pces.OP_INFO:
            return {"success": True, "reply": _info_reply(), "rtt_ms": 900}
        a = data[4:4 + data[3]].hex().upper()
        return {"success": True, "reply": self.replies.get(a, _path_reply([], status=pces.UNKNOWN_A)), "rtt_ms": 1100}

    def pces_trace(self, hops):
        self.calls.append(("trace", hops))
        return {"success": self.trace_ok, "rtt_ms": 2400, "links": [{"snr": 5.0}, {"snr": 3.5}]} if self.trace_ok \
            else {"success": False, "reason": "lost after BB22"}

    def pces_install_route(self, name, hops):
        prev, self.route = self.route, (hops, len(hops))
        self.calls.append(("install", hops))
        return prev

    def pces_restore_route(self, name, previous):
        self.route = previous
        self.calls.append(("restore",))

    def pces_real_test(self, name, node_type):
        self.calls.append(("real", node_type))
        return {"success": True, "rtt_ms": 1500} if self.real_ok else {"success": False, "reason": "no reply"}


def _run(fake, target="X"):
    steps: dict[str, tuple[str, str]] = {}
    run = PcesRun(backend=fake, target=target, on_step=lambda s, st, d: steps.__setitem__(s, (st, d)))
    return run, run.run(), steps


def test_repeater_target_happy_path() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"], metric=61, snr4=10)})
    _, result, steps = _run(fake)
    assert [steps[s][0] for s, _ in pces.STEPS] == ["done"] * 5
    # A = R1 (best SNR), B = the target itself; the target is the end, not a hop of its route
    path_req = next(c[1] for c in fake.calls if c[0] == "request" and c[1][1] == pces.OP_PATH)
    assert path_req[4:8] == bytes.fromhex("AA110000") and path_req[9:13] == bytes.fromhex("CC330000")
    assert ("trace", ["AA11", "BB22", "CC33"]) in fake.calls          # traced to the target and back
    assert ("install", ["AA11", "BB22"]) in fake.calls and fake.route == (["AA11", "BB22"], 2)
    assert result["installed"] and result["previous"] == ("old", 3)
    assert "metric 61" in steps["route"][1] and "+2.5 dB" in steps["route"][1]


def test_companion_target_routes_to_its_last_relay() -> None:
    fake = Fake(node_type=1, path=["AA11", "DD44"], replies={"AA110000": _path_reply(["AA11", "BB22", "DD44"])})
    _, result, steps = _run(fake)
    path_req = next(c[1] for c in fake.calls if c[0] == "request" and c[1][1] == pces.OP_PATH)
    assert path_req[8] == 2 and path_req[9:11] == bytes.fromhex("DD44")   # B = the last relay
    assert ("trace", ["AA11", "BB22", "DD44"]) in fake.calls and ("install", ["AA11", "BB22", "DD44"]) in fake.calls
    assert "DM" in steps["real"][1]


def test_next_first_hop_when_pces_doesnt_know_r() -> None:
    fake = Fake(replies={"BB220000": _path_reply(["BB22", "CC33"])})   # R1 unknown, R2 works
    _, result, steps = _run(fake)
    assert steps["route"][0] == "done" and ("install", ["BB22"]) in fake.calls


def test_no_server_skips_the_rest() -> None:
    _, _, steps = _run(Fake(servers=[]))
    assert steps["server"][0] == "failed" and all(steps[s][0] == "skipped" for s in ("route", "trace", "real"))


def test_trace_failure_installs_nothing() -> None:
    fake = Fake(trace_ok=False, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _, result, steps = _run(fake)
    assert steps["trace"][0] == "failed" and steps["real"][0] == "skipped"
    assert not any(c[0] == "install" for c in fake.calls) and fake.route == ("old", 3)


def test_real_test_failure_restores_the_previous_route() -> None:
    fake = Fake(real_ok=False, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _, result, steps = _run(fake)
    assert steps["real"][0] == "failed" and ("restore",) in fake.calls and fake.route == ("old", 3)
    assert not result.get("installed")


def test_stop_between_steps() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "CC33"])})
    run = PcesRun(backend=fake, target="X")
    run.stop()
    run.run()
    assert not any(c[0] in ("login", "request", "trace", "install") for c in fake.calls)   # nothing sent


def test_target_heard_directly_needs_no_route() -> None:
    fake = Fake(node_type=1, path=[])
    _, _, steps = _run(fake)
    assert steps["route"][0] == "done" and "heard directly" in steps["route"][1]
    assert not any(c[0] == "trace" for c in fake.calls)
