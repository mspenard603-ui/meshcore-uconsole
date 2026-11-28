"""PCES client: wire format (docs/pces.md) and the four-step run (meshcore/pces.py). [pces patch]"""

from __future__ import annotations

import struct

import pytest

from meshcore_console.meshcore import pces
from meshcore_console.meshcore.pces import PcesRun

TAG = b"\x11\x22\x33\x44"
R1, R2 = "AA11" + "0" * 60, "BB22" + "0" * 60
TARGET_KEY = "CC33" + "0" * 60


def _path_reply(hops: list[str], metric=80, snr4=29, flags=0, status=0, op=pces.OP_PATH_BOTH) -> bytes:
    body = bytes([1, op, status])
    if status == 0:
        body += struct.pack("<BbBB", metric, snr4, flags, len(hops)) + b"".join(bytes.fromhex(h) for h in hops)
    return TAG + body + bytes(5)   # AES padding after it, as delivered


def _info_reply(age=12, lim4=-30) -> bytes:
    return TAG + bytes([1, pces.OP_INFO, 0]) + struct.pack("<HHHbB", 168, 197, age, lim4, 7)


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
                 trace_ok=True, free="ok", info_age=12, one_way=None, old_server=False):
        self.node_type, self.path = node_type, path if path is not None else ["AA11", "DD44"]
        self.first = first_hops if first_hops is not None else [{"name": "R1", "key": R1, "snr": 9.0},
                                                                {"name": "R2", "key": R2, "snr": 4.5}]
        self.servers = servers if servers is not None else [{"name": "Granite", "key": "EE" * 32}]
        self.replies = replies or {}             # PATH BOTH WAYS answers, by first hop
        self.one_way = one_way or {}              # plain PATH answers, by first hop (default: as both ways)
        self.old_server = old_server              # a server from before PATH BOTH WAYS
        self.trace_ok, self.free, self.info_age = trace_ok, free, info_age
        self.calls: list[tuple] = []
        self.route = ("old", 3)

    def pces_width(self): return 2
    def pces_target(self, name): return {"name": name, "key": TARGET_KEY, "node_type": self.node_type, "path": self.path}
    def pces_first_hops(self): return self.first
    def pces_servers(self): return self.servers
    def pces_repeaters_matching(self, prefix):
        return [r for r in getattr(self, "known", []) if r["key"].upper().startswith(prefix.upper())]
    def pces_login(self, room): self.calls.append(("login", room)); return {"success": True}

    def pces_request(self, room, data):
        self.calls.append(("request", data))
        if data[1] == pces.OP_INFO:
            return {"success": True, "reply": _info_reply(age=self.info_age), "rtt_ms": 900}
        a = data[4:4 + data[3]].hex().upper()
        unknown = _path_reply([], status=pces.UNKNOWN_A, op=data[1])
        if data[1] == pces.OP_PATH_BOTH:
            if self.old_server:
                return {"success": True, "reply": _path_reply([], status=pces.UNSUPPORTED, op=data[1]), "rtt_ms": 900}
            return {"success": True, "reply": self.replies.get(a, unknown), "rtt_ms": 1100}
        return {"success": True, "reply": self.one_way.get(a, self.replies.get(a, unknown)), "rtt_ms": 1100}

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

    def pces_seed_return(self, name, route):
        self.calls.append(("seed", name, list(route)))
        return {"success": True}
    def pces_record_accepted(self, entry): self.calls.append(("accepted", entry))
    def pces_confirm(self, name, route, proof): self.calls.append(("confirm", route, proof))

    def pces_free_test(self, name, node_type):
        self.calls.append(("free", node_type))
        if self.free is None:
            return {"kind": None, "why": "no saved password"}
        kind = "DM, waiting for its ACK" if node_type == 1 else "login with the saved password"
        return {"kind": kind, "success": True, "rtt_ms": 1500} if self.free == "ok" \
            else {"kind": kind, "success": False, "reason": "no reply"}


def _run(fake, target="X"):
    steps: dict[str, tuple[str, str]] = {}
    run = PcesRun(backend=fake, target=target, on_step=lambda s, st, d: steps.__setitem__(s, (st, d)))
    return run, run.run(), steps


def test_repeater_target_happy_path() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"], metric=61, snr4=10)})
    _, result, steps = _run(fake)
    assert [steps[s][0] for s, _ in pces.STEPS] == ["done"] * 5 + ["waiting"]   # the trace is by hand
    # A = R1 (best SNR), B = the target itself; the target is the end, not a hop of its route
    path_req = next(c[1] for c in fake.calls if c[0] == "request" and c[1][1] == pces.OP_PATH_BOTH)
    assert path_req[4:8] == bytes.fromhex("AA110000") and path_req[9:13] == bytes.fromhex("CC330000")
    assert not any(c[0] == "trace" for c in fake.calls)              # no trace decides acceptance
    assert ("install", ["AA11", "BB22"]) in fake.calls and fake.route == (["AA11", "BB22"], 2)
    assert result["installed"] and result["previous"] == ("old", 3)
    assert "metric 61" in steps["route"][1] and "+2.5 dB" in steps["route"][1]


def test_companion_target_routes_to_its_last_relay() -> None:
    fake = Fake(node_type=1, path=["AA11", "DD44"], replies={"AA110000": _path_reply(["AA11", "BB22", "DD44"])})
    _, result, steps = _run(fake)
    path_req = next(c[1] for c in fake.calls if c[0] == "request" and c[1][1] == pces.OP_PATH_BOTH)
    assert path_req[8] == 2 and path_req[9:11] == bytes.fromhex("DD44")   # B = the last relay
    assert ("install", ["AA11", "BB22", "DD44"]) in fake.calls
    assert "DM" in steps["real"][1]


def test_next_first_hop_when_pces_doesnt_know_r() -> None:
    fake = Fake(replies={"BB220000": _path_reply(["BB22", "CC33"])})   # R1 unknown, R2 works
    _, result, steps = _run(fake)
    assert steps["route"][0] == "done" and ("install", ["BB22"]) in fake.calls


def test_no_server_skips_the_rest() -> None:
    _, _, steps = _run(Fake(servers=[]))
    assert steps["server"][0] == "failed" and all(steps[s][0] == "skipped" for s in ("route", "check", "real"))


def test_failed_servers_keep_their_reasons() -> None:
    class NoLogin(Fake):
        def pces_login(self, room):
            return {"success": False, "reason": "no reply after 15 s"} if room == "Granite" else {"success": True}

        def pces_request(self, room, data):
            if room == "Basalt":
                return {"success": False, "reason": "no reply after 15 s"}
            return super().pces_request(room, data)

    _, _, steps = _run(NoLogin(servers=[{"name": "Granite", "key": "EE" * 32}, {"name": "Basalt", "key": "FF" * 32}]))
    state, detail = steps["server"]
    assert state == "failed" and "no PCES server answered" in detail
    assert "Granite: login failed (no reply after 15 s)" in detail and "Basalt: INFO no reply after 15 s" in detail


def test_no_route_keeps_each_first_hops_reason() -> None:
    _, _, steps = _run(Fake())   # PCES knows neither R
    state, detail = steps["route"]
    assert state == "failed" and detail.count("A unknown to PCES") == 2


def test_weak_or_stale_pces_data_installs_nothing() -> None:
    weak = Fake(replies={"AA110000": _path_reply(["AA11", "CC33"], snr4=-24)})   # -6.0 dB, limit -7.5
    _, result, steps = _run(weak)
    assert steps["check"][0] == "failed" and "needs 3 dB" in steps["check"][1] and steps["real"][0] == "skipped"
    assert not any(c[0] in ("install", "free") for c in weak.calls) and not result.get("installed")
    stale = Fake(info_age=240, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _, _, steps = _run(stale)
    assert steps["check"][0] == "failed" and "240 min old" in steps["check"][1]


def test_no_free_test_installs_it_unverified() -> None:
    fake = Fake(free=None, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _, result, steps = _run(fake)
    assert result["installed"] and steps["real"][0] == "done" and "unverified" in steps["real"][1]
    rec = [c[1] for c in fake.calls if c[0] == "accepted"]
    assert rec and rec[0]["status"] == "unverified"


def test_refused_login_keeps_a_repeater_route_unverified() -> None:
    fake = Fake(free="fail", replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _, result, steps = _run(fake)
    assert result["installed"] and ("restore",) not in fake.calls and "unverified" in steps["real"][1]


def test_unanswered_dm_puts_a_companions_route_back() -> None:
    fake = Fake(node_type=1, free="fail", replies={"AA110000": _path_reply(["AA11", "BB22", "DD44"])})
    _, result, steps = _run(fake)
    assert steps["real"][0] == "failed" and ("restore",) in fake.calls and fake.route == ("old", 3)
    assert not result.get("installed") and not any(c[0] == "accepted" for c in fake.calls)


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
    assert not any(c[0] in ("trace", "install") for c in fake.calls)


def test_short_current_first_hop_resolves_to_the_full_key() -> None:
    fake = Fake(first_hops=[], path=["F7"])
    fake.known = [{"name": "Manch", "key": "F7A2" + "00" * 30}]
    _, _, steps = _run(fake)
    path_req = next(d for op, d in (c for c in fake.calls if c[0] == "request") if d[1] == pces.OP_PATH_BOTH)
    assert path_req[3] == 4 and path_req[4:8] == bytes.fromhex("F7A20000")   # A = 4 bytes of the full key
    assert "Manch" in steps["hop"][1]


def test_ambiguous_short_first_hop_says_so() -> None:
    fake = Fake(first_hops=[], path=["F7"])
    fake.known = [{"name": "X", "key": "F7A2" + "00" * 30}, {"name": "Y", "key": "F7B3" + "00" * 30}]
    _, _, steps = _run(fake)
    assert "2 known repeaters match" in steps["hop"][1]


def test_pces_servers_survive_a_restart(tmp_path) -> None:
    import sqlite3

    from meshcore_console.meshcore.repeater_stats import RepeaterSampleStore

    db = tmp_path / "m.db"
    store = RepeaterSampleStore(sqlite3.connect(str(db)))
    store.set_pces_feature("ABCD", 0xC502)
    store.set_pces_feature("EF01", 0xC502)
    store.set_pces_feature("EF01", None)          # stopped advertising PCES
    again = RepeaterSampleStore(sqlite3.connect(str(db)))
    assert again.pces_features() == {"abcd": 0xC502}
    again.clear_pces_servers()
    assert RepeaterSampleStore(sqlite3.connect(str(db))).pces_features() == {}


def test_trace_by_hand_changes_nothing() -> None:
    fake = Fake(trace_ok=False, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    steps: dict = {}
    run = pces.PcesRun(backend=fake, target="T", on_step=lambda s, st, d: steps.__setitem__(s, (st, d)))
    run.run()
    assert run.can_trace()
    asked, installs = sum(c[0] == "request" for c in fake.calls), sum(c[0] == "install" for c in fake.calls)
    result = run.trace_test()
    assert steps["trace"][0] == "failed" and result["trace_ok"] is False and "Find break" in steps["trace"][1]
    assert sum(c[0] == "request" for c in fake.calls) == asked and sum(c[0] == "install" for c in fake.calls) == installs
    assert ("trace", ["AA11", "CC33"]) in fake.calls      # to the repeater itself and back


def test_accepted_route_is_recorded() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "CC33"])})
    _run(fake)
    rec = [c[1] for c in fake.calls if c[0] == "accepted"]
    assert len(rec) == 1 and rec[0]["target"] and rec[0]["server"] == "Granite" and "answered" in rec[0]["proof"]
    assert rec[0]["status"] == "confirmed"


def test_accepted_store_round_trip(tmp_path) -> None:
    import sqlite3

    from meshcore_console.meshcore.repeater_stats import RepeaterSampleStore

    store = RepeaterSampleStore(sqlite3.connect(str(tmp_path / "m.db")))
    store.add_pces_accepted({"target": "A", "key": "AB", "route": ["F7C3"], "metric": 9})
    store.add_pces_accepted({"target": "B", "key": "CD", "route": [], "metric": 3})
    got = store.pces_accepted()
    assert [e["target"] for e in got] == ["B", "A"] and got[1]["route"] == ["F7C3"] and got[0]["t"] > 0
    store.clear_pces_accepted()
    assert store.pces_accepted() == []


def _broken_after(good_prefix: int):
    """A fake whose traces come back only up to the first *good_prefix* hops."""
    route = ["AA11", "BB22", "CC33", "DD44", "EE55"]
    fake = Fake(trace_ok=False, replies={"AA110000": _path_reply(route + ["FF66"])})
    fake.known = [{"name": "Bravo", "key": "BB22" + "00" * 30}, {"name": "Charlie", "key": "CC33" + "00" * 30}]
    traces = []

    def trace(hops):
        traces.append(list(hops))
        return {"success": len(hops) <= good_prefix} if good_prefix else {"success": False}

    fake.pces_trace = trace
    return fake, traces


def test_find_break_bisects_to_the_failing_leg() -> None:
    fake, traces = _broken_after(2)   # AA11 > BB22 answer, CC33 doesn't
    steps: dict = {}
    run = pces.PcesRun(backend=fake, target="T", on_step=lambda s, st, d: steps.__setitem__(s, (st, d)))
    run.run()
    traces.clear()
    result = run.find_break()
    assert result["break_leg"] == ("BB22", "CC33") and result["break_after"] == 1
    assert len(traces) <= 3 and all(t == run.trace_route()[:len(t)] for t in traces)
    assert "BB22 (Bravo)" in steps["trace"][1] and "CC33 (Charlie)" in steps["trace"][1]


def test_find_break_first_hop() -> None:
    fake, _ = _broken_after(0)
    run = pces.PcesRun(backend=fake, target="T")
    run.run()
    result = run.find_break()
    assert result["break_leg"] == (None, "AA11") and result["break_after"] == -1


def test_accepted_route_replaces_the_same_destination(tmp_path) -> None:
    import sqlite3

    from meshcore_console.meshcore.repeater_stats import RepeaterSampleStore

    store = RepeaterSampleStore(sqlite3.connect(str(tmp_path / "m.db")))
    store.add_pces_accepted({"target": "Hawks Nest", "key": "B57A", "route": ["F7C3"]})
    store.add_pces_accepted({"target": "Other", "key": "AA00", "route": []})
    store.add_pces_accepted({"target": "Hawks Nest", "key": "b57a", "route": ["F7C3", "6079"]})
    got = store.pces_accepted()
    assert [e["target"] for e in got] == ["Hawks Nest", "Other"] and got[0]["route"] == ["F7C3", "6079"]
    # duplicates written before this change are shown once, newest first
    store._conn.execute("INSERT INTO pces_accepted (ts, target, pubkey, data) VALUES (1, 'Other', 'aa00', '{\"target\": \"Other\", \"route\": [\"X\"]}')")
    assert [e["target"] for e in store.pces_accepted()] == ["Hawks Nest", "Other"]


def test_run_skips_the_route_that_just_failed() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "CC33"])})
    steps: dict = {}
    run = pces.PcesRun(backend=fake, target="T", avoid_route=["AA11"],
                       on_step=lambda s, st, d: steps.__setitem__(s, (st, d)))
    run.run()
    assert steps["real"][0] == "skipped" and not any(c[0] == "install" for c in fake.calls)
    vetoed = pces.PcesRun(backend=Fake(replies={"AA110000": _path_reply(["AA11", "CC33"])}), target="T",
                          may_install=lambda: "a route was learned meanwhile")
    vetoed.run()
    assert not vetoed.result.get("installed")


def test_companion_with_no_known_route_sends_nothing() -> None:
    fake = Fake(node_type=1)
    fake.path = None
    fake.pces_target = lambda name: {"name": name, "key": TARGET_KEY, "node_type": 1, "path": None}
    _, _, steps = _run(fake)
    assert steps["hop"][0] == "failed" and "no route known" in steps["hop"][1]
    assert not any(c[0] in ("login", "request") for c in fake.calls)


def test_trace_by_hand_confirms_an_installed_route(tmp_path) -> None:
    import sqlite3

    from meshcore_console.meshcore.repeater_stats import RepeaterSampleStore

    fake = Fake(free=None, replies={"AA110000": _path_reply(["AA11", "CC33"])})
    run = pces.PcesRun(backend=fake, target="T")
    run.run()
    run.trace_test()
    assert ("confirm", ["AA11"], next(c[2] for c in fake.calls if c[0] == "confirm")) in fake.calls
    store = RepeaterSampleStore(sqlite3.connect(str(tmp_path / "m.db")))
    store.add_pces_accepted({"target": "Cali", "key": "F54A", "route": ["F7C3", "8806"], "status": "unverified"})
    assert not store.confirm_pces_accepted("Cali", "f54a", ["F7C3"], "x")           # another route
    assert store.confirm_pces_accepted("Cali", "f54a", ["F7C3", "8806"], "trace by hand came back")
    assert store.pces_accepted()[0]["status"] == "confirmed"


def test_server_target_asks_for_the_way_to_itself() -> None:
    # The target answers PCES itself: it is asked first, with B = length 0 (the answering station).
    other = {"name": "Granite", "key": "EE" * 32}
    me = {"name": "X", "key": TARGET_KEY}
    fake = Fake(servers=[other, me], replies={"AA110000": _path_reply(["AA11", "BB22"], flags=2)})
    run, result, steps = _run(fake)
    assert ("login", "X") == next(c for c in fake.calls if c[0] == "login")
    path_req = next(c[1] for c in fake.calls if c[0] == "request" and c[1][1] == pces.OP_PATH_BOTH)
    assert path_req == bytes([1, pces.OP_PATH_BOTH, 2, 4]) + bytes.fromhex("AA110000") + bytes([0])
    assert ("install", ["AA11", "BB22"]) in fake.calls and result["installed"]
    assert run.trace_route() == ["AA11", "BB22", "CC33"]      # a trace ends at the server's own hash


# ---- teaching the way back -----------------------------------------------------------------------

def test_a_repeater_is_logged_in_then_taught_the_way_back_before_the_test() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"])})
    _, result, steps = _run(fake)
    order = [c[0] for c in fake.calls if c[0] in ("install", "seed", "free")]
    assert order == ["install", "seed", "free"]            # the test then covers both directions
    assert ("login", "X") in fake.calls[fake.calls.index(("install", ["AA11", "BB22"])):]
    assert ("seed", "X", ["AA11", "BB22"]) in fake.calls and result["seeded"]
    assert "way back BB22 > AA11 taught" in steps["real"][1]


def test_a_companion_is_taught_without_a_login() -> None:
    fake = Fake(node_type=1, path=["AA11", "DD44"], replies={"AA110000": _path_reply(["AA11", "BB22", "DD44"])})
    _, result, _ = _run(fake)
    after = fake.calls[fake.calls.index(("install", ["AA11", "BB22", "DD44"])):]
    assert not any(c[0] == "login" for c in after)
    assert ("seed", "X", ["AA11", "BB22", "DD44"]) in after and result["seeded"]


def test_no_way_back_without_a_login() -> None:
    class Refused(Fake):
        def pces_login(self, room):
            self.calls.append(("login", room))
            return {"success": room != "X", "reason": "refused"}

    fake = Refused(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"])})
    _, result, steps = _run(fake)
    assert not any(c[0] == "seed" for c in fake.calls) and result["seeded"] is False
    assert "way back not taught: login refused" in steps["real"][1] and result["installed"]


def test_return_path_packet_carries_the_reverse_route() -> None:
    from openhop_core.protocol import LocalIdentity
    from openhop_core.protocol.constants import PAYLOAD_TYPE_PATH, ROUTE_TYPE_DIRECT
    from openhop_core.protocol.crypto import CryptoUtils

    me, them = LocalIdentity(), LocalIdentity()
    pkt = pces.return_path_packet(local_identity=me, contact_pubkey=them.get_public_key(), route=["AA11", "BB22"])
    assert pkt.header & 0x03 == ROUTE_TYPE_DIRECT and pkt.get_payload_type() == PAYLOAD_TYPE_PATH
    assert bytes(pkt.path) == bytes.fromhex("AA11BB22") and pkt.path_len == 0x42   # out along the route
    payload = bytes(pkt.payload)
    assert payload[0] == them.get_public_key()[0] and payload[1] == me.get_public_key()[0]
    from openhop_core.protocol import Identity
    secret = Identity(me.get_public_key()).calc_shared_secret(them.get_private_key())
    inner = CryptoUtils.mac_then_decrypt(secret[:16], secret, payload[2:])
    assert inner[0] == 0x42 and inner[1:5] == bytes.fromhex("BB22AA11")   # "to reach me: BB22 > AA11"
    with pytest.raises(ValueError):
        pces.return_path_packet(local_identity=me, contact_pubkey=them.get_public_key(), route=["AA11", "BB"])


# ---- PATH BOTH WAYS (op 3) -----------------------------------------------------------------------

def test_path_both_ways_request_and_reply() -> None:
    req = pces.path_request(bytes.fromhex("9e02"), b"", 2, both_ways=True)
    assert req == bytes([1, pces.OP_PATH_BOTH, 2, 2]) + bytes.fromhex("9e02") + bytes([0])
    out = pces.decode_response(_path_reply(["9E02", "F7C3"], metric=50), 2)
    assert out["op"] == pces.OP_PATH_BOTH
    assert out["hops"] == ["9E02", "F7C3"]
    assert out["metric"] == 50


def test_a_both_ways_route_is_asked_once_and_taught_back() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"])})
    _, result, steps = _run(fake)
    ops = [c[1][1] for c in fake.calls if c[0] == "request" and c[1][1] != pces.OP_INFO]
    assert ops == [pces.OP_PATH_BOTH]
    assert result["route"]["both_ways"] is True
    assert "good both ways" in steps["route"][1]
    assert result["seeded"]


def test_no_path_both_ways_installs_a_one_way_route_without_teaching_it_back() -> None:
    # PCES knows R1 but has no path measured both ways from it; the plain PATH has one.
    fake = Fake(replies={"AA110000": _path_reply([], status=pces.NO_PATH)},
                one_way={"AA110000": _path_reply(["AA11", "BB22", "CC33"], op=pces.OP_PATH)})
    _, result, steps = _run(fake)
    ops = [c[1][1] for c in fake.calls if c[0] == "request" and c[1][1] != pces.OP_INFO]
    assert ops == [pces.OP_PATH_BOTH, pces.OP_PATH_BOTH, pces.OP_PATH]   # R1, R2 both ways; R1 one way
    assert ("install", ["AA11", "BB22"]) in fake.calls
    assert result["route"]["both_ways"] is False
    assert not any(c[0] == "seed" for c in fake.calls)
    assert result["seeded"] is False
    assert "scored this way only" in steps["route"][1]
    assert "way back not taught" in steps["real"][1]


def test_an_older_server_gets_plain_path_requests() -> None:
    fake = Fake(replies={"AA110000": _path_reply(["AA11", "BB22", "CC33"], op=pces.OP_PATH)}, old_server=True)
    _, result, steps = _run(fake)
    ops = [c[1][1] for c in fake.calls if c[0] == "request" and c[1][1] != pces.OP_INFO]
    assert ops == [pces.OP_PATH_BOTH, pces.OP_PATH]       # no second first hop asked both ways
    assert result["installed"]
    assert not any(c[0] == "seed" for c in fake.calls)
    assert result["route"]["both_ways"] is False


def test_no_plain_path_when_pces_knows_no_first_hop() -> None:
    fake = Fake(replies={})          # every first hop unknown to PCES
    _, result, steps = _run(fake)
    ops = [c[1][1] for c in fake.calls if c[0] == "request" and c[1][1] != pces.OP_INFO]
    assert ops == [pces.OP_PATH_BOTH, pces.OP_PATH_BOTH]
    assert steps["route"][0] == "failed"
    assert "installed" not in result


def test_an_older_server_is_asked_plain_path_from_each_first_hop() -> None:
    # R1 unknown to the server, R2 known: as before PATH BOTH WAYS existed.
    fake = Fake(replies={"BB220000": _path_reply(["BB22", "CC33"], op=pces.OP_PATH)}, old_server=True)
    _, result, _ = _run(fake)
    asked = [(c[1][1], c[1][4:8].hex().upper()) for c in fake.calls if c[0] == "request" and c[1][1] != pces.OP_INFO]
    assert asked == [(pces.OP_PATH_BOTH, "AA110000"), (pces.OP_PATH, "AA110000"), (pces.OP_PATH, "BB220000")]
    assert result["installed"]
    assert result["route"]["both_ways"] is False
