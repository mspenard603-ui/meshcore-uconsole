"""Hybrid routes: a PCES route to a relay X, then the learned rest of a contact's path. [pces patch]

MeshCore routes are source routes (each relay just forwards to the next hash), so a learned route
to Y that passes through X can be cut at X and given the PCES route to X in front:

    learned  F7 > 60 > 76 > B5        (Y's route, 1-byte hashes)
    PCES to 76: F7C3 > 6079           (2-byte)
    hybrid   F7C3 > 6079 > 7623 > B57A   (the part beyond X widened to 2 bytes)

A packet carries one hash width, so the learned part is widened to the PCES width, each short
hash only when exactly one known relay has it (otherwise no hybrid: a 1-byte hash can be another
node). X itself must be named unambiguously too. The furthest X on the route wins (the most of it
measured). Nothing longer than a packet can carry, and never a relay twice.
"""

from __future__ import annotations

from typing import Callable

MAX_PATH_BYTES = 64

Resolve = Callable[[str], list[dict]]   # hash prefix -> known relays [{name, key}] whose key starts with it


def widen(hops: list[str], width: int, resolve: Resolve) -> list[str] | None:
    """*hops* as *width*-byte hashes; None when a short one doesn't name exactly one known relay."""
    out = []
    for h in hops:
        h = h.upper()
        if len(h) >= width * 2:
            out.append(h[: width * 2])
            continue
        known = resolve(h)
        if len(known) != 1:
            return None
        out.append(known[0]["key"][: width * 2].upper())
    return out


def hybrid_route(route: list[str], bases: dict[str, tuple[str, list[str]]], width: int,
                 resolve: Resolve) -> tuple[str, list[str]] | None:
    """For a learned *route* (our side first): (base name, hybrid route), or None.

    *bases*: relays with a PCES route in use, name -> (public key, PCES route to it)."""
    for k in range(len(route) - 1, -1, -1):      # the furthest base on the route first
        hop = route[k].upper()
        named = resolve(hop)
        if len(named) != 1 or named[0]["name"] not in bases:
            continue
        base = named[0]["name"]
        key, head = bases[base]
        if head and len(head[0]) != width * 2:
            continue
        tail = widen(route[k + 1:], width, resolve)
        if tail is None:
            continue
        new = [h.upper() for h in head] + [key[: width * 2].upper()] + tail
        if len(new) * width > MAX_PATH_BYTES or len(set(new)) != len(new):
            continue           # too long, or a loop (a relay twice: the PCES head already passes it)
        if new == [h.upper() for h in route]:
            return None            # already this route
        return base, new
    return None
