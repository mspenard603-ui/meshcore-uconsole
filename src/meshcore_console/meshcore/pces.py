"""PCES client: ask a Commsol room server for a best route, then test it. [pces patch]

PCES (Path Computation Element Service) is Commsol's: a hosted room server answers a MeshCore
binary request of type 0xC5 with the best path between two nodes by its link metric. The wire
format is docs/pces.md (copied from Commsol); this module encodes and decodes it and runs the
four-step test the PCES page shows:

  1. First hop R: repeaters this radio hears directly, best SNR first (the target's current first
     hop too). PCES must know R, so several are kept to try.
  2. PCES server: a room whose advert carries the Commsol marker with the PCES bit; guest login
     (requests are answered for logged-in clients only); INFO (is it there, how old is its data).
  3. Route: PATH from R to the target (a repeater / room server: itself; a companion, which never
     relays: its last relay). The reply is the relays in order; for a repeater / room target its
     own hash is the end, not a hop.
  4. Test: (a) a TRACE out along the route and back: changes nothing, proves every hop relays and
     measures each leg both ways; (b) the route installed as the target's out path and one real
     request sent over it (a guest login to a repeater / room, a DM with its ACK to a companion).
     A failed real test puts the previous route back; a good one keeps it (restorable).

Every step that sends something says so; nothing transmits before Start.
"""

from __future__ import annotations

import asyncio
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

REQ_TYPE = 0xC5
VERSION = 1
OP_INFO, OP_PATH, OP_LINK = 0x00, 0x01, 0x02

MARK, MARK_MASK = 0xC500, 0xFF00
CAP_SLASH, CAP_PCES = 0x01, 0x02

OK, NO_PATH, UNKNOWN_A, UNKNOWN_B, AMBIGUOUS_A, AMBIGUOUS_B, BAD_REQUEST, RATE_LIMITED, NO_DATA, UNSUPPORTED = range(10)
STATUS = {OK: "ok", NO_PATH: "no path", UNKNOWN_A: "A unknown to PCES", UNKNOWN_B: "B unknown to PCES",
          AMBIGUOUS_A: "A ambiguous", AMBIGUOUS_B: "B ambiguous", BAD_REQUEST: "bad request",
          RATE_LIMITED: "rate limited", NO_DATA: "no link data yet", UNSUPPORTED: "unsupported version or op"}
SNR_NONE = -128

MAX_FIRST_HOPS = 3   # R candidates tried in step 3


# ---- the wire format (docs/pces.md) -------------------------------------------------------

def is_pces_server(feature1: int | None) -> bool:
    """An advert's feature 1 field: the Commsol marker with the PCES bit."""
    return feature1 is not None and (int(feature1) & MARK_MASK) == MARK and bool(int(feature1) & CAP_PCES)


def info_request() -> bytes:
    return bytes([VERSION, OP_INFO])


def path_request(a: bytes, b: bytes, width: int) -> bytes:
    """PATH from A to B (key prefixes, 0..8 bytes; empty = the answering station), hops *width* bytes."""
    if not 1 <= width <= 4 or len(a) > 8 or len(b) > 8:
        raise ValueError("width 1..4, prefixes up to 8 bytes")
    return bytes([VERSION, OP_PATH, width, len(a)]) + a + bytes([len(b)]) + b


def decode_response(data: bytes, width: int = 2) -> dict:
    """A PCES reply as delivered (the 4-byte tag first). -> {op, status, status_name, ...}"""
    body = bytes(data[4:])
    if len(body) < 3:
        return {"status": BAD_REQUEST, "status_name": "reply too short"}
    ver, op, st = body[0], body[1], body[2]
    out: dict[str, Any] = {"version": ver, "op": op, "status": st, "status_name": STATUS.get(st, f"status {st}")}
    if st != OK:
        return out
    if op == OP_INFO and len(body) >= 3 + 8:
        hours, links, age, lim4, sf = struct.unpack_from("<HHHbB", body, 3)
        out.update(window_h=hours, links=links, age_min=None if age == 0xFFFF else age, limit_db=lim4 / 4, sf=sf)
    elif op == OP_PATH and len(body) >= 3 + 4:
        metric, snr4, flags, n = struct.unpack_from("<BbBB", body, 3)
        hops = [body[7 + i * width: 7 + (i + 1) * width].hex().upper() for i in range(n)]
        out.update(metric=metric, weakest_snr=None if snr4 == SNR_NONE else snr4 / 4, flags=flags,
                   starts_at_server=bool(flags & 1), ends_at_server=bool(flags & 2), hops=hops)
    return out


async def request(*, node: Any, contact_name: str, data: bytes, timeout: float = 15.0) -> dict:
    """Send one PCES request (binary request 0xC5) to a logged-in room and wait for its reply.
    -> {success, reply (bytes, tag first), rtt_ms} or {success: False, reason}."""
    from openhop_core.protocol.packet_builder import PacketBuilder

    from meshcore_console.meshcore.operations import _resolve_contact
    from meshcore_console.meshcore.repeater_stats import _response_key

    contact = _resolve_contact(node, contact_name)
    pkt, tag = PacketBuilder.create_protocol_request(contact, node.identity, REQ_TYPE, data)
    handler = node.dispatcher.protocol_response_handler
    event = asyncio.Event()
    result: dict = {}

    def _on_response(success: bool, text: str, parsed: dict) -> None:
        result.update(success=success, text=text, parsed=parsed)
        event.set()

    key = _response_key(handler, contact, tag)
    handler.set_response_callback(*key, _on_response)
    t0 = time.monotonic()
    try:
        await node.dispatcher.send_packet(pkt, wait_for_ack=False)
        await asyncio.wait_for(event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        return {"success": False, "reason": f"no reply after {timeout:.0f} s"}
    finally:
        handler.clear_response_callback(*key)
    parsed = result.get("parsed") or {}
    raw = parsed.get("hex")
    if not result.get("success") or not raw:
        return {"success": False, "reason": f"unexpected reply: {str(result.get('text', ''))[:60]}"}
    return {"success": True, "reply": bytes.fromhex(raw), "rtt_ms": round((time.monotonic() - t0) * 1000)}


# ---- the four-step run ------------------------------------------------------------------------

class PcesBackend(Protocol):
    """What the run needs from the radio side (MeshcoreClient implements it; tests fake it)."""

    def pces_width(self) -> int: ...
    def pces_target(self, name: str) -> dict | None: ...           # {name, key, node_type, path}
    def pces_first_hops(self) -> list[dict]: ...                    # [{name, key, snr}] heard directly
    def pces_servers(self) -> list[dict]: ...                       # [{name, key}] rooms with the PCES bit
    def pces_login(self, room: str) -> dict: ...                    # transmits
    def pces_request(self, room: str, data: bytes) -> dict: ...     # transmits
    def pces_trace(self, hops: list[str]) -> dict: ...              # transmits
    def pces_install_route(self, name: str, hops: list[str]) -> Any: ...   # -> previous route
    def pces_restore_route(self, name: str, previous: Any) -> None: ...
    def pces_real_test(self, name: str, node_type: int | None) -> dict: ...   # transmits


STEPS = [("hop", "1. First hop R"), ("server", "2. PCES server"), ("route", "3. Route from PCES"),
         ("trace", "4a. Trace test"), ("real", "4b. Real test")]


@dataclass
class PcesRun:
    """One run for one target. on_step(step_id, state, detail): state is waiting | running | done |
    failed | skipped; called from the run's thread (the UI hops to its own)."""

    backend: PcesBackend
    target: str
    on_step: Callable[[str, str, str], None] = lambda *_: None
    stopped: bool = False
    result: dict = field(default_factory=dict)   # what the page shows at the end

    def stop(self) -> None:
        self.stopped = True

    def _say(self, step: str, state: str, detail: str = "") -> None:
        self.on_step(step, state, detail)

    def _skip_rest(self, after: str, why: str) -> None:
        ids = [s for s, _ in STEPS]
        for s in ids[ids.index(after) + 1:]:
            self._say(s, "skipped", why)

    def run(self) -> dict:
        b = self.backend
        for s, _ in STEPS:
            self._say(s, "waiting")
        t = b.pces_target(self.target)
        if not t or not t.get("key"):
            self._say("hop", "failed", f"{self.target}: no public key known (no advert heard)")
            self._skip_rest("hop", "no target")
            return self.result
        width = b.pces_width()
        relay_target = t.get("node_type") in (2, 3)    # repeaters and room servers can be on a path
        path = [h.upper() for h in t.get("path") or []]  # the stored route, our side first

        # 1. first hop R
        self._say("hop", "running", "repeaters heard directly, best SNR first")
        cands = [h for h in b.pces_first_hops() if h.get("key")]
        if path and not any(h["key"].upper().startswith(path[0]) for h in cands):
            cands.append({"name": f"current first hop {path[0]}", "key": path[0], "snr": None})
        if not cands:
            self._say("hop", "failed", "no repeater heard directly yet")
            self._skip_rest("hop", "no first hop")
            return self.result
        cands = cands[:MAX_FIRST_HOPS]
        self._say("hop", "done", " · ".join(
            f"{c['name']} ({c['key'][:4].upper()}{'' if c.get('snr') is None else f', {c['snr']:+.1f} dB'})" for c in cands))
        if self.stopped:
            self._skip_rest("hop", "stopped")
            return self.result

        # 2. PCES server: marker, guest login, INFO
        servers = b.pces_servers()
        if not servers:
            self._say("server", "failed", "no room heard advertising PCES (Commsol marker, bit 1)")
            self._skip_rest("server", "no PCES server")
            return self.result
        server = None
        for sv in servers:
            if self.stopped:
                break
            self._say("server", "running", f"{sv['name']}: guest login (transmits)")
            lg = b.pces_login(sv["name"])
            if not lg.get("success"):
                self._say("server", "running", f"{sv['name']}: login failed ({lg.get('reason') or 'no reply'})")
                continue
            self._say("server", "running", f"{sv['name']}: INFO (transmits)")
            r = b.pces_request(sv["name"], info_request())
            info = decode_response(r["reply"], width) if r.get("success") else None
            if not info or info["status"] != OK:
                self._say("server", "running", f"{sv['name']}: {r.get('reason') or (info or {}).get('status_name')}")
                continue
            server = sv
            age = "?" if info.get("age_min") is None else f"{info['age_min']} min"
            self._say("server", "done", f"{sv['name']}: {info.get('links')} links over {info.get('window_h')} h, "
                      f"newest {age} old, {r.get('rtt_ms')} ms")
            break
        if server is None:
            self._say("server", "failed" if not self.stopped else "skipped", "no PCES server answered")
            self._skip_rest("server", "no PCES server")
            return self.result

        # 3. the route: R -> target (or its last relay)
        if relay_target:
            b_key = t["key"][:8]
        elif path:
            b_key = path[-1]
        else:
            self._say("route", "done", f"{self.target} is heard directly: no relays, nothing to route")
            self._skip_rest("route", "no route needed")
            return self.result
        route = None
        for c in cands:
            if self.stopped:
                break
            a_key = c["key"][:8]
            self._say("route", "running", f"PATH {a_key[:4].upper()} -> {b_key[:4].upper()} (transmits)")
            r = b.pces_request(server["name"], path_request(bytes.fromhex(a_key), bytes.fromhex(b_key), width))
            ans = decode_response(r["reply"], width) if r.get("success") else None
            if ans and ans["status"] == OK and ans.get("hops"):
                route = ans
                break
            self._say("route", "running", f"via {a_key[:4].upper()}: {r.get('reason') or (ans or {}).get('status_name')}")
        if route is None:
            self._say("route", "failed" if not self.stopped else "skipped", "PCES has no measured route from these first hops")
            self._skip_rest("route", "no route")
            return self.result
        hops = route["hops"]
        out_path = hops[:-1] if relay_target and hops and t["key"].upper().startswith(hops[-1]) else hops
        snr = "?" if route.get("weakest_snr") is None else f"{route['weakest_snr']:+.1f} dB"
        self._say("route", "done", f"{' > '.join(hops)} · metric {route['metric']} · weakest leg {snr}")
        self.result.update(route=route, out_path=out_path, server=server["name"])
        if self.stopped:
            self._skip_rest("route", "stopped")
            return self.result

        # 4a. trace along it, out and back (to the target itself when it relays)
        trace_hops = hops if relay_target or not out_path else out_path
        self._say("trace", "running", f"TRACE {' '.join(trace_hops)} and back (transmits)")
        tr = b.pces_trace(trace_hops)
        if tr.get("success"):
            legs = " · ".join(f"{lk.get('snr', 0):+.1f}" for lk in tr.get("links") or [])
            self._say("trace", "done", f"came back in {tr.get('rtt_ms', '?')} ms; legs {legs} dB")
        else:
            self._say("trace", "failed", tr.get("reason") or "no reply: some hop on the route didn't relay it")
            self._skip_rest("trace", "the trace didn't come back: route not installed")
            return self.result
        if self.stopped:
            self._skip_rest("trace", "stopped")
            return self.result

        # 4b. install it and send one real request over it
        previous = b.pces_install_route(self.target, out_path)
        what = "guest login" if relay_target else "DM, waiting for its ACK"
        self._say("real", "running", f"route {' > '.join(out_path) or 'direct'} installed; {what} (transmits)")
        rt = b.pces_real_test(self.target, t.get("node_type"))
        if rt.get("success"):
            self.result.update(installed=True, previous=previous)
            took = "" if rt.get("rtt_ms") is None else f" in {rt['rtt_ms']} ms"
            self._say("real", "done", f"{what}: answered{took}; route kept")
        else:
            b.pces_restore_route(self.target, previous)
            self._say("real", "failed", f"{what}: {rt.get('reason') or 'no answer'}; previous route put back")
        return self.result
