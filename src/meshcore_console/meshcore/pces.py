"""PCES client: ask a Commsol room server for a best route, then test it. [pces patch]

PCES (Path Computation Element Service) is Commsol's: a hosted room server answers a MeshCore
binary request of type 0xC5 with the best path between two nodes by its link metric. The wire
format is docs/pces.md (copied from Commsol); this module encodes and decodes it and runs the
four-step test the PCES page shows:

  1. First hop R: repeaters this radio hears directly, best SNR first (the target's current first
     hop too). PCES must know R, so several are kept to try.
  2. PCES server: a station (room server or repeater) whose advert carries the Commsol marker with the PCES bit; guest login
     (requests are answered for logged-in clients only); INFO (is it there, how old is its data).
  3. Route: PATH BOTH WAYS from R to the target (a repeater / room server: itself; a companion,
     which never relays: its last relay): a path measured in both directions, each leg scored by
     its weaker one, so its reverse is safe as the target's way back. The reply is the relays in
     order; for a repeater / room target its own hash is the end, not a hop. With no such path (or
     a server from before that op), one plain PATH request: a route scored in our direction only.
  4. Accept: (a) PCES's own data has to back the route: its weakest leg MARGIN_DB above the
     decode limit INFO reported, and INFO's newest measurement at most MAX_DATA_AGE_MIN old;
     (b) the route is installed as the target's out path (restorable); for a both-ways route the
     target is taught the way back (one PATH packet along the route carrying its reverse; a
     repeater / room after a guest login, as it only takes one from a logged-in client), for a
     one-way route it isn't (it learns its own way back); then the route is tested only when a
     test is free: a login with a saved password or to a repeater that took a guest login
     before, a guest login to a room, a DM with its ACK to a companion. These go out along the
     route and come back along the way back just taught. With no free test
     the route is kept "unverified" until normal use confirms it; a bad one repairs itself (two
     unanswered requests make the next one flood and learn a route again). Only a companion's
     unanswered DM puts the previous route back.
  A TRACE (out and back on the exact path, with no flood to fall back on) is far stricter than
     the route needs, so it no longer decides: "Trace route" and "Find break" run it by hand.

Every step that sends something says so; nothing transmits before Start.
"""

from __future__ import annotations

import asyncio
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

REQ_TYPE = 0xC5
VERSION = 1
OP_INFO, OP_PATH, OP_LINK = 0x00, 0x01, 0x02
OP_PATH_BOTH = 0x03   # PATH BOTH WAYS: a path whose reverse holds too (docs/pces.md, Commsol 2026-11-27)
PATH_OPS = (OP_PATH, OP_PATH_BOTH)

MARK, MARK_MASK = 0xC500, 0xFF00
CAP_SLASH, CAP_PCES = 0x01, 0x02

OK, NO_PATH, UNKNOWN_A, UNKNOWN_B, AMBIGUOUS_A, AMBIGUOUS_B, BAD_REQUEST, RATE_LIMITED, NO_DATA, UNSUPPORTED = range(10)
STATUS = {OK: "ok", NO_PATH: "no path", UNKNOWN_A: "A unknown to PCES", UNKNOWN_B: "B unknown to PCES",
          AMBIGUOUS_A: "A ambiguous", AMBIGUOUS_B: "B ambiguous", BAD_REQUEST: "bad request",
          RATE_LIMITED: "rate limited", NO_DATA: "no link data yet", UNSUPPORTED: "unsupported version or op"}
SNR_NONE = -128

MAX_FIRST_HOPS = 3   # R candidates tried in step 3

# One PCES run on the air at a time, by hand or automatic (meshcore.pces_auto).
RUN_LOCK = threading.Lock()


# ---- the wire format (docs/pces.md) -------------------------------------------------------

def is_pces_server(feature1: int | None) -> bool:
    """An advert's feature 1 field: the Commsol marker with the PCES bit."""
    return feature1 is not None and (int(feature1) & MARK_MASK) == MARK and bool(int(feature1) & CAP_PCES)


def info_request() -> bytes:
    return bytes([VERSION, OP_INFO])


def path_request(a: bytes, b: bytes, width: int, both_ways: bool = False) -> bytes:
    """PATH from A to B (key prefixes, 0..8 bytes; empty = the answering station), hops *width* bytes.
    *both_ways*: PATH BOTH WAYS, only links measured in both directions, each leg scored by its
    weaker one (for a route whose reverse is also taught as the way back)."""
    if not 1 <= width <= 4 or len(a) > 8 or len(b) > 8:
        raise ValueError("width 1..4, prefixes up to 8 bytes")
    op = OP_PATH
    if both_ways:
        op = OP_PATH_BOTH
    return bytes([VERSION, op, width, len(a)]) + a + bytes([len(b)]) + b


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
    elif op in PATH_OPS and len(body) >= 3 + 4:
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

    contact = _resolve_contact(node, contact_name)
    pkt, tag = PacketBuilder.create_protocol_request(contact, node.identity, REQ_TYPE, data)
    return await _send_and_wait(node, contact, pkt, tag, timeout)


async def discovery_request(*, node: Any, contact_name: str, timeout: float = 30.0) -> dict:
    """A flooded telemetry request, as MeshCore's path discovery (CMD_SEND_PATH_DISCOVERY_REQ):
    the reply comes back as a PATH packet, which teaches the contact's route. Transmits."""
    import os

    from openhop_core.protocol.constants import REQ_TYPE_GET_TELEMETRY_DATA, TELEM_PERM_BASE
    from openhop_core.protocol.packet_builder import PacketBuilder

    from meshcore_console.meshcore.operations import _resolve_contact

    contact = _resolve_contact(node, contact_name)
    data = bytes([0xFF & ~TELEM_PERM_BASE, 0, 0, 0]) + os.urandom(4)
    pkt, tag = PacketBuilder.create_protocol_request(contact, node.identity, REQ_TYPE_GET_TELEMETRY_DATA,
                                                     data, route_type="flood")
    return await _send_and_wait(node, contact, pkt, tag, timeout)


def return_path_packet(*, local_identity: Any, contact_pubkey: bytes, route: list[str]) -> Any:
    """One PATH packet that teaches a contact its way back to us: encrypted to it, sent DIRECT
    along *route* (our side first), carrying the reverse of *route* ("to reach me, use
    C > B > A"). MeshCore stores it as the contact's route to us (onPeerPathRecv) when we are a
    known client or contact. The packet the way firmware's handleReturnPathRetry builds it."""
    from openhop_core.protocol import Identity
    from openhop_core.protocol.constants import PH_ROUTE_MASK, ROUTE_TYPE_DIRECT
    from openhop_core.protocol.packet_builder import PacketBuilder

    hops = [h.upper() for h in route]
    width = len(hops[0]) // 2 if hops else 1
    if any(len(h) != width * 2 for h in hops) or not 1 <= width <= 3:
        raise ValueError(f"route hops must share one width of 1..3 bytes: {hops}")
    len_byte = ((width - 1) << 6) | len(hops)
    out_path = bytes.fromhex("".join(hops))
    back = bytes.fromhex("".join(reversed(hops)))
    secret = Identity(bytes(contact_pubkey)).calc_shared_secret(local_identity.get_private_key())
    pkt = PacketBuilder.create_path_return(dest_hash=contact_pubkey[0], src_hash=local_identity.get_public_key()[0],
                                           secret=secret, path=back, path_len_encoded=len_byte)
    pkt.header = (pkt.header & ~PH_ROUTE_MASK) | ROUTE_TYPE_DIRECT
    pkt.set_path(out_path, len_byte)
    return pkt


async def _send_and_wait(node: Any, contact: Any, pkt: Any, tag: int, timeout: float) -> dict:
    from meshcore_console.meshcore.repeater_stats import _response_key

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
    def pces_repeaters_matching(self, prefix: str) -> list[dict]: ...   # [{name, key}] known relays, key starts with prefix
    def pces_servers(self) -> list[dict]: ...                       # [{name, key, node_type?, snr?, hops?, last_heard?}]
    def pces_login(self, room: str, force: bool = False) -> dict: ...   # transmits unless a recent login holds
    def pces_request(self, room: str, data: bytes) -> dict: ...     # transmits
    def pces_trace(self, hops: list[str]) -> dict: ...              # transmits
    def pces_install_route(self, name: str, hops: list[str]) -> Any: ...   # -> previous route
    def pces_restore_route(self, name: str, previous: Any) -> None: ...
    def pces_free_test(self, name: str, node_type: int | None) -> dict: ...
    # -> {kind: None, why} when no test is free; else {kind, success, reason?, rtt_ms?} (transmits)
    def pces_seed_return(self, name: str, route: list[str]) -> dict: ...   # -> {success, reason?} (transmits)
    def pces_record_accepted(self, entry: dict) -> None: ...
    def pces_confirm(self, name: str, route: list[str], proof: str) -> None: ...


STEPS = [("hop", "1. First hop R"), ("server", "2. PCES server"), ("route", "3. Route from PCES"),
         ("check", "4a. PCES data check"), ("real", "4b. Install + test"), ("trace", "Trace (by hand)")]

MARGIN_DB = 3.0            # the weakest leg must be this far above the decode limit
MAX_DATA_AGE_MIN = 60      # and PCES's newest measurement at most this old


@dataclass
class PcesRun:
    """One run for one target. on_step(step_id, state, detail): state is waiting | running | done |
    failed | skipped; called from the run's thread (the UI hops to its own)."""

    backend: PcesBackend
    target: str
    on_step: Callable[[str, str, str], None] = lambda *_: None
    stopped: bool = False
    result: dict = field(default_factory=dict)   # what the page shows at the end
    trigger: str | None = None          # why an automatic run started (None: by hand)
    avoid_route: list[str] | None = None   # a route that just failed: don't install it again
    may_install: Callable[[], str | None] | None = None   # -> why not to install now, or None

    _ctx: dict | None = None   # the route PCES gave, kept for the by-hand trace

    def stop(self) -> None:
        self.stopped = True

    def _accepted(self, proof: str, status: str) -> None:
        c = self._ctx or {}
        r = c.get("route") or {}
        try:
            self.backend.pces_record_accepted({
                "target": self.target, "key": (c.get("t") or {}).get("key"), "server": c.get("server"),
                "route": list(c.get("out_path") or []), "metric": r.get("metric"),
                "weakest_snr": r.get("weakest_snr"), "both_ways": r.get("both_ways"), "proof": proof, "status": status,
                "trigger": self.trigger})
        except Exception:  # noqa: BLE001  (the record is a convenience; the route is installed)
            import logging
            logging.getLogger(__name__).exception("could not record the accepted PCES route")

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
        if t.get("path") is None and not relay_target:
            # A companion never relays, so PCES is asked for the way to its last relay: unknown
            # until it has been heard (an advert or a reply). Nothing is sent.
            self._say("hop", "failed", f"{self.target}: no route known yet; PCES needs its last relay, "
                      "known once it has been heard (an advert or a reply)")
            self._skip_rest("hop", "no route known")
            return self.result
        path = [h.upper() for h in t.get("path") or []]  # the stored route, our side first

        # 1. first hop R
        self._say("hop", "running", "repeaters heard directly, best SNR first")
        cands = [h for h in b.pces_first_hops() if h.get("key")]
        if path and not any(h["key"].upper().startswith(path[0]) for h in cands):
            # The stored route's hops are only as wide as the packet it was learned from (a 1-byte
            # route names a 2-byte repeater by 1 byte), which PCES may find ambiguous: use the
            # full key when exactly one known repeater has that prefix.
            known = b.pces_repeaters_matching(path[0])
            if len(known) == 1:
                cands.append({"name": f"current first hop {known[0]['name']}", "key": known[0]["key"], "snr": None})
            else:
                note = f", {len(known)} known repeaters match" if known else ", no known repeater matches"
                cands.append({"name": f"current first hop {path[0]}{note}", "key": path[0], "snr": None})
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
        # The target itself answers PCES: ask it first, for the way to itself (B = the station).
        own = [sv for sv in servers if str(sv.get("key") or "").upper() == t["key"].upper()]
        servers = own + [sv for sv in servers if sv not in own]
        if not servers:
            self._say("server", "failed", "no station heard advertising PCES (Commsol marker, bit 1)")
            self._skip_rest("server", "no PCES server")
            return self.result
        server = None
        info: dict = {}
        why: list[str] = []   # each server's failure, kept for the final line
        for sv in servers:
            if self.stopped:
                break
            self._say("server", "running", f"{sv['name']}: guest login (transmits)")
            lg = b.pces_login(sv["name"])
            if not lg.get("success"):
                why.append(f"{sv['name']}: login failed ({lg.get('reason') or 'no reply'})")
                self._say("server", "running", why[-1])
                continue
            self._say("server", "running", f"{sv['name']}: INFO (transmits)")
            r = b.pces_request(sv["name"], info_request())
            info = decode_response(r["reply"], width) if r.get("success") else None
            if (not info or info["status"] != OK) and lg.get("cached"):
                # The login we reused may have expired on the server: log in again, ask once more.
                self._say("server", "running", f"{sv['name']}: logging in again (transmits)")
                lg = b.pces_login(sv["name"], force=True)
                if lg.get("success"):
                    r = b.pces_request(sv["name"], info_request())
                    info = decode_response(r["reply"], width) if r.get("success") else None
            if not info or info["status"] != OK:
                why.append(f"{sv['name']}: INFO {r.get('reason') or (info or {}).get('status_name')}")
                self._say("server", "running", why[-1])
                continue
            server = sv
            self.result["server"] = sv["name"]
            age ="?" if info.get("age_min") is None else f"{info['age_min']} min"
            self._say("server", "done", f"{sv['name']}: {info.get('links')} links over {info.get('window_h')} h, "
                      f"newest {age} old, {r.get('rtt_ms')} ms")
            break
        if server is None:
            self._say("server", "failed" if not self.stopped else "skipped",
                      "no PCES server answered" + "".join(f"\n{w}" for w in why))
            self._skip_rest("server", "no PCES server")
            return self.result

        # 3. the route: R -> target (or its last relay)
        to_server = str(server.get("key") or "").upper() == t["key"].upper()
        if to_server:
            b_key = ""             # length 0: the answering station, never in the hop list
        elif relay_target:
            b_key = t["key"][:8]
        elif path:
            b_key = path[-1]
        else:
            self._say("route", "done", f"{self.target} is heard directly: no relays, nothing to route")
            self._skip_rest("route", "no route needed")
            return self.result
        route, why = self._ask_route(server["name"], cands, b_key, to_server, width)
        if route is None:
            self._say("route", "failed" if not self.stopped else "skipped", "PCES has no measured route from these first hops" + "".join(f"\n{w}" for w in why))
            self._skip_rest("route", "no route")
            return self.result
        hops = route["hops"]
        if to_server:
            out_path = list(hops)                            # the station is never a hop
            hops = hops + [t["key"][: width * 2].upper()]    # its own hash ends a trace
        else:
            out_path = hops[:-1] if relay_target and hops and t["key"].upper().startswith(hops[-1]) else hops
        snr = "?" if route.get("weakest_snr") is None else f"{route['weakest_snr']:+.1f} dB"
        ways = "good both ways" if route["both_ways"] else "scored this way only"
        self._say("route", "done", f"{' > '.join(hops)} · metric {route['metric']} · weakest leg {snr} · {ways}")
        self.result.update(route=route, out_path=out_path, server=server["name"])
        if self.stopped:
            self._skip_rest("route", "stopped")
            return self.result

        self._ctx = {"t": t, "hops": hops, "out_path": out_path, "relay_target": relay_target,
                     "route": route, "server": server["name"], "info": info}
        return self._accept_route()

    def _ask_route(self, server: str, cands: list[dict], b_key: str, to_server: bool,
                   width: int) -> tuple[dict | None, list[str]]:
        """Step 3's requests: PATH BOTH WAYS from each first hop; if none has one, one plain PATH from
        the best first hop that PCES knows. A server from before PATH BOTH WAYS gets plain PATH from
        each remaining first hop, as before it existed. At most len(cands) + 1 requests, so a run
        (with INFO) stays within the server's 5 a minute. -> (the answer with "both_ways" added, or
        None; each failure, for the final line)."""
        b = self.backend
        b_name = "the server" if to_server else b_key[:4].upper()
        why: list[str] = []
        one_way_from = None   # the first hop to ask a plain PATH from, if it comes to that
        for i, c in enumerate(cands):
            if self.stopped:
                return None, why
            a_key = c["key"][:8]
            self._say("route", "running", f"PATH BOTH WAYS {a_key[:4].upper()} -> {b_name} (transmits)")
            data = path_request(bytes.fromhex(a_key), bytes.fromhex(b_key), width, both_ways=True)
            r = b.pces_request(server, data)
            ans = decode_response(r["reply"], width) if r.get("success") else None
            status = (ans or {}).get("status")
            if status == OK and ans.get("hops"):
                ans["both_ways"] = True
                return ans, why
            if status == UNSUPPORTED:
                # A server from before PATH BOTH WAYS: it has only the plain PATH.
                why.append(f"{server} has no PATH BOTH WAYS (older Commsol)")
                self._say("route", "running", why[-1])
                return self._ask_one_way(server, cands[i:], b_key, b_name, width, why)
            why.append(f"both ways via {a_key[:4].upper()}: {r.get('reason') or (ans or {}).get('status_name')}")
            self._say("route", "running", why[-1])
            if status == NO_PATH and one_way_from is None:
                one_way_from = a_key   # PCES knows this first hop: a one-way path may exist
        if one_way_from is None:
            return None, why
        return self._ask_one_way(server, [{"key": one_way_from}], b_key, b_name, width, why)

    def _ask_one_way(self, server: str, cands: list[dict], b_key: str, b_name: str, width: int,
                     why: list[str]) -> tuple[dict | None, list[str]]:
        """Plain PATH from each of *cands* until one answers: a route scored in our direction only."""
        for c in cands:
            if self.stopped:
                return None, why
            a_key = c["key"][:8]
            self._say("route", "running", f"PATH {a_key[:4].upper()} -> {b_name}, this way only (transmits)")
            r = self.backend.pces_request(server, path_request(bytes.fromhex(a_key), bytes.fromhex(b_key), width))
            ans = decode_response(r["reply"], width) if r.get("success") else None
            if ans and ans["status"] == OK and ans.get("hops"):
                ans["both_ways"] = False
                return ans, why
            why.append(f"via {a_key[:4].upper()}: {r.get('reason') or (ans or {}).get('status_name')}")
            self._say("route", "running", why[-1])
        return None, why

    def trace_route(self) -> list[str]:
        """The hops 4a traces (the target's own hash last when it relays)."""
        c = self._ctx or {}
        return list(c.get("hops") if c.get("relay_target") or not c.get("out_path") else c.get("out_path") or [])

    def can_trace(self) -> bool:
        return self._ctx is not None

    def trace_test(self) -> dict:
        """By hand: a TRACE out along the route PCES gave and back. Changes nothing."""
        if self._ctx is None:
            raise RuntimeError("no route to trace")
        self.stopped = False
        hops = self.trace_route()
        self._say("trace", "running", f"TRACE {' '.join(hops)} and back (transmits)")
        tr = self.backend.pces_trace(hops)
        self.result["trace_ok"] = bool(tr.get("success"))
        if tr.get("success"):
            legs = " · ".join(f"{lk.get('snr', 0):+.1f}" for lk in tr.get("links") or [])
            self._say("trace", "done", f"came back in {tr.get('rtt_ms', '?')} ms; legs {legs} dB")
            if self.result.get("installed"):   # it went out and back over the installed route
                try:
                    self.backend.pces_confirm(self.target, list(self._ctx.get("out_path") or []),
                                              f"trace by hand came back in {tr.get('rtt_ms', '?')} ms")
                except Exception:  # noqa: BLE001
                    import logging
                    logging.getLogger(__name__).exception("could not confirm the PCES route")
        else:
            self._say("trace", "failed", (tr.get("reason") or "no reply: some hop on the route didn't relay it")
                      + ". A trace needs every hop both ways on this exact path; Find break narrows it down")
        return self.result

    def _name(self, h: str) -> str:
        """A hop hash with the station's name when exactly one known relay has it."""
        try:
            known = self.backend.pces_repeaters_matching(h)
        except Exception:  # noqa: BLE001
            known = []
        return f"{h} ({known[0]['name']})" if len(known) == 1 else h

    def find_break(self) -> dict:
        """After 4a failed: trace shorter starts of the route (our side first) to find the
        last relay that still answers. Binary search, each probe a TRACE out and back
        (transmits). -> result with break_after (index of the last good hop, -1: not even the
        first) and break_leg."""
        if self._ctx is None:
            raise RuntimeError("no route to probe")
        hops = self.trace_route()
        self.stopped = False
        good, bad = 0, len(hops)   # the first *good* hops answer (0: trivially); the first *bad* don't (4a)
        n = 0
        while bad - good > 1 and not self.stopped:
            mid = (good + bad) // 2
            n += 1
            self._say("trace", "running", f"find break, probe {n}: TRACE to {self._name(hops[mid - 1])} "
                      "and back (transmits)")
            if self.backend.pces_trace(hops[:mid]).get("success"):
                good = mid
            else:
                bad = mid
        if self.stopped:
            self._say("trace", "failed", "find break stopped")
            return self.result
        frm = "us" if good == 0 else self._name(hops[good - 1])
        to = self._name(hops[good])
        self._say("trace", "failed", f"breaks between {frm} and {to}: "
                  + ("the first hop doesn't answer" if good == 0
                     else f"a trace to {self._name(hops[good - 1])} came back, one to {to} didn't")
                  + f" ({n} probes)")
        self.result.update(break_after=good - 1, break_leg=(hops[good - 1] if good else None, hops[good]))
        return self.result

    def _seed(self, out_path: list[str], relay_target: bool, both_ways: bool) -> str:
        """Teach the target the way back: one PATH packet along the installed route, carrying its
        reverse, so its replies come back over the PCES route too. Only for a PATH BOTH WAYS route
        (each leg scored by its weaker direction): a one-way route's reverse was never checked.
        A repeater or room only takes it from a logged-in client, so a guest login (or the saved
        password) comes first, sent along the new route. -> a note for the step."""
        b = self.backend
        back = " > ".join(reversed(out_path)) or "direct"
        if not both_ways:
            self.result["seeded"] = False
            return "way back not taught: the route is scored this way only (it learns its own)"
        if relay_target:
            self._say("real", "running", f"logging in to {self.target}, so it takes the way back (transmits)")
            lg = b.pces_login(self.target)
            if not lg.get("success"):
                self.result["seeded"] = False
                return f"way back not taught: login {lg.get('reason') or 'no reply'}"
        self._say("real", "running", f"teaching {self.target} the way back {back}: one PATH packet along "
                  "the route (transmits)")
        r = b.pces_seed_return(self.target, out_path)
        self.result["seeded"] = bool(r.get("success"))
        return f"way back {back} taught" if r.get("success") else f"way back not taught: {r.get('reason') or 'not sent'}"

    def _accept_route(self) -> dict:
        b, c = self.backend, self._ctx
        t, out_path, relay_target = c["t"], c["out_path"], c["relay_target"]
        route, info = c["route"], c.get("info") or {}
        later = "optional: Trace route tests it both ways by hand"

        # 4a. PCES's own data has to back the route (nothing sent)
        weak, limit, age = route.get("weakest_snr"), info.get("limit_db"), info.get("age_min")
        problems = []
        if weak is None:
            problems.append("PCES gave no SNR for the weakest leg")
        elif limit is not None and weak < limit + MARGIN_DB:
            problems.append(f"weakest leg {weak:+.1f} dB is only {weak - limit:+.1f} dB above the decode limit "
                            f"({limit:+.1f} dB); needs {MARGIN_DB:.0f} dB")
        if age is None:
            problems.append("PCES has no measurement age")
        elif age > MAX_DATA_AGE_MIN:
            problems.append(f"PCES's newest measurement is {age} min old (over {MAX_DATA_AGE_MIN} min)")
        if problems:
            self._say("check", "failed", "; ".join(problems))
            self._say("real", "skipped", "route not installed")
            self._say("trace", "waiting", later)
            return self.result
        above = "" if limit is None else f", {weak - limit:+.1f} dB above the decode limit"
        self._say("check", "done", f"weakest leg {weak:+.1f} dB{above}; newest data {age} min old")
        if self.stopped:
            self._skip_rest("check", "stopped")
            return self.result

        # 4b. install it; test it only if a test is free
        if self.avoid_route is not None and [h.upper() for h in out_path] == [h.upper() for h in self.avoid_route]:
            self._say("real", "skipped", "PCES offers the route that just failed: not installed")
            self._say("trace", "waiting", later)
            return self.result
        veto = self.may_install() if self.may_install is not None else None
        if veto:
            self._say("real", "skipped", f"not installed: {veto}")
            self._say("trace", "waiting", later)
            return self.result
        previous = b.pces_install_route(self.target, out_path)
        shown = " > ".join(out_path) or "direct"
        self.result.update(installed=True, previous=previous)
        seeded = self._seed(out_path, relay_target, route["both_ways"])
        self._say("real", "running", f"route {shown} installed; {seeded}; looking for a free test")
        shown = f"{shown} ({seeded})"
        ft = b.pces_free_test(self.target, t.get("node_type"))
        kind = ft.get("kind")
        if not kind:
            self._say("real", "done", f"route {shown} installed, unverified: no free test "
                      f"({ft.get('why') or 'none'}); normal use will confirm it, and a bad route "
                      "repairs itself after two unanswered requests")
            self._accepted(f"unverified ({ft.get('why') or 'no free test'})", "unverified")
        elif ft.get("success"):
            took = "" if ft.get("rtt_ms") is None else f" in {ft['rtt_ms']} ms"
            self._say("real", "done", f"route {shown} installed; {kind}: answered{took}")
            self._accepted(f"{kind}: answered", "confirmed")
        elif relay_target:
            # A refused or lost login says little against the route; keep it, unverified.
            self._say("real", "done", f"route {shown} installed, unverified: {kind}: "
                      f"{ft.get('reason') or 'no answer'} (a refused login says little about the route; "
                      "a bad one repairs itself after two unanswered requests)")
            self._accepted(f"unverified ({kind}: {ft.get('reason') or 'no answer'})", "unverified")
        else:
            b.pces_restore_route(self.target, previous)
            self.result.update(installed=False)
            self._say("real", "failed", f"{kind}: {ft.get('reason') or 'no answer'}; previous route put back")
        self._say("trace", "waiting", later)
        return self.result
