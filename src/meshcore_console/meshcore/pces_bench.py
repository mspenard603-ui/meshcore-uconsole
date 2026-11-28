"""Route benchmark: the PCES route against MeshCore's own fixed route, by traces. [pces patch]

Apples to apples: both are fixed (direct) routes, traced the same way, out along the route and
back, alternating (default first in even rounds, PCES first in odd ones, so a slow drift in the
mesh hits both alike). Never a flood: with no fixed default route known, Run first finds the one
MeshCore would learn with one flooded request (a login to a repeater / room, a telemetry request
to a companion; not retried), and the contact's route is put back afterwards. Nothing is
installed or changed.

A companion doesn't relay a trace, so for one the trace covers the relays of each route; for a
repeater or room the target's own hash ends it.

Per route: delivery with a 95% Wilson interval, RTT (mean, sd, median, p90) and the weakest hop's
SNR (mean, sd, worst). PCES minus default, with p-values: Fisher's exact test for delivery,
Welch's t-test for RTT and weakest hop. Every sample goes to a CSV as it comes, so a stopped run
keeps what it has.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, TextIO

DEFAULT, PCES = "default", "pces"
MIN_GAP_S = 10
DEFAULT_GAP_S = 30
DEFAULT_SAMPLES = 20
MAX_SAMPLES = 500
TRACE_S = 20             # a trace's timeout: the longest a sample takes
MIN_TO_TELL = 5          # samples per route before differences are judged
ALPHA = 0.05
BUSY_RETRIES = 3         # a trace slot taken by another trace is tried again, then skipped


class BenchBackend(Protocol):
    def pces_width(self) -> int: ...
    def pces_target(self, name: str) -> dict | None: ...      # {name, key, node_type, path}
    def pces_route_now(self, name: str) -> list[str] | None: ...   # the contact's route (None: floods)
    def pces_badge(self, name: str) -> str | None: ...        # not None: the current route came from PCES
    def pces_discover_route(self, name: str) -> dict: ...     # {success, route | reason}; transmits (flood)
    def pces_trace(self, hops: list[str]) -> dict: ...        # transmits


# ---- statistics --------------------------------------------------------------------------------

def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """95% Wilson score interval for k successes in n, as fractions."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, mid - half), min(1.0, mid + half)


def fisher_exact(a: int, b: int, c: int, d: int) -> float:
    """Two-sided p of Fisher's exact test on [[a, b], [c, d]] (rows: routes; columns: delivered, lost)."""
    r1, r2, c1, n = a + b, c + d, a + c, a + b + c + d
    if n == 0:
        return 1.0

    def prob(x: int) -> float:
        return math.comb(r1, x) * math.comb(r2, c1 - x) / math.comb(n, c1)

    p0 = prob(a)
    lo, hi = max(0, c1 - r2), min(r1, c1)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= p0 * (1 + 1e-9)))


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction for the regularized incomplete beta (Lentz)."""
    tiny, qab, qap, qam = 1e-300, a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    d = 1 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 300):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c if abs(1 + aa / c) > tiny else tiny
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d
        d = 1 / (d if abs(d) > tiny else tiny)
        c = 1 + aa / c if abs(1 + aa / c) > tiny else tiny
        delta = d * c
        h *= delta
        if abs(delta - 1) < 1e-12:
            break
    return h


def betainc(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta I_x(a, b)."""
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    lbeta = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    front = math.exp(lbeta + a * math.log(x) + b * math.log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return front * _betacf(a, b, x) / a
    return 1 - front * _betacf(b, a, 1 - x) / b


def welch(x: list[float], y: list[float]) -> float | None:
    """Two-sided p of Welch's t-test for a difference in means; None with under 2 values a side."""
    if len(x) < 2 or len(y) < 2:
        return None
    mx, my = sum(x) / len(x), sum(y) / len(y)
    vx = sum((v - mx) ** 2 for v in x) / (len(x) - 1) / len(x)
    vy = sum((v - my) ** 2 for v in y) / (len(y) - 1) / len(y)
    if vx + vy == 0:
        return 1.0 if mx == my else 0.0
    t = (mx - my) / math.sqrt(vx + vy)
    df = (vx + vy) ** 2 / ((vx * vx / (len(x) - 1) if vx else 0) + (vy * vy / (len(y) - 1) if vy else 0))
    return betainc(df / 2, 0.5, df / (df + t * t))


def _mean_sd(v: list[float]) -> tuple[float, float]:
    m = sum(v) / len(v)
    return m, (math.sqrt(sum((a - m) ** 2 for a in v) / (len(v) - 1)) if len(v) > 1 else 0.0)


def _quantile(v: list[float], q: float) -> float:
    s = sorted(v)
    return s[min(len(s) - 1, max(0, math.ceil(q * len(s)) - 1))]


def _median(v: list[float]) -> float:
    s, n = sorted(v), len(v)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


@dataclass
class Sample:
    seq: int
    ms: int                  # since the benchmark started
    route: str               # DEFAULT | PCES
    delivered: bool
    rtt_ms: int | None = None
    weakest: float | None = None
    hop_snrs: list[float] = field(default_factory=list)


def describe(samples: list[Sample]) -> dict:
    """One route's figures."""
    n = len(samples)
    ok = [s for s in samples if s.delivered]
    lo, hi = wilson(len(ok), n)
    out: dict[str, Any] = {"n": n, "k": len(ok), "rate": len(ok) / n if n else None, "ci": (lo, hi)}
    rtt = [float(s.rtt_ms) for s in ok if s.rtt_ms is not None]
    if rtt:
        m, sd = _mean_sd(rtt)
        out["rtt"] = {"mean": m, "sd": sd, "median": _median(rtt), "p90": _quantile(rtt, 0.9)}
    snr = [s.weakest for s in ok if s.weakest is not None]
    if snr:
        m, sd = _mean_sd(snr)
        out["snr"] = {"mean": m, "sd": sd, "worst": min(snr)}
    return out


def compare(samples: list[Sample]) -> dict:
    """Both routes' figures, PCES minus default with p-values, and a verdict line."""
    d = [s for s in samples if s.route == DEFAULT]
    p = [s for s in samples if s.route == PCES]
    out: dict[str, Any] = {DEFAULT: describe(d), PCES: describe(p)}
    if len(d) < MIN_TO_TELL or len(p) < MIN_TO_TELL:
        out["verdict"] = "Too few samples to tell yet."
        return out
    dd, pp = out[DEFAULT], out[PCES]
    out["delivery_pts"] = 100 * (pp["rate"] - dd["rate"])
    out["delivery_p"] = fisher_exact(pp["k"], pp["n"] - pp["k"], dd["k"], dd["n"] - dd["k"])
    ds = [s.weakest for s in d if s.delivered and s.weakest is not None]
    ps = [s.weakest for s in p if s.delivered and s.weakest is not None]
    dr = [float(s.rtt_ms) for s in d if s.delivered and s.rtt_ms is not None]
    pr = [float(s.rtt_ms) for s in p if s.delivered and s.rtt_ms is not None]
    if ds and ps:
        out["snr_db"] = sum(ps) / len(ps) - sum(ds) / len(ds)
        out["snr_p"] = welch(ps, ds)
    if dr and pr:
        out["rtt_ms"] = sum(pr) / len(pr) - sum(dr) / len(dr)
        out["rtt_p"] = welch(pr, dr)
    said = []
    if out["delivery_p"] < ALPHA:
        said.append("PCES delivers more." if out["delivery_pts"] > 0 else "Default delivers more.")
    if out.get("snr_p") is not None and out["snr_p"] < ALPHA:
        said.append("PCES has the stronger weakest hop." if out["snr_db"] > 0 else "Default has the stronger weakest hop.")
    if out.get("rtt_p") is not None and out["rtt_p"] < ALPHA:
        said.append("PCES is faster." if out["rtt_ms"] < 0 else "Default is faster.")
    out["verdict"] = " ".join(said) or f"No significant difference (p < {ALPHA}) so far."
    return out


def _p(v: float | None) -> str:
    if v is None:
        return "n/a"
    return "< 0.001" if v < 0.001 else f"{v:.3f}"


def report(stats: dict) -> str:
    """The figures as text lines (monospace)."""
    lines = []
    for route, title in ((DEFAULT, "Default"), (PCES, "PCES")):
        s = stats[route]
        if not s["n"]:
            lines.append(f"{title}: no samples yet")
            continue
        lo, hi = s["ci"]
        lines.append(f"{title}: delivered {s['k']}/{s['n']} = {100 * s['rate']:.0f}% "
                     f"(95% CI {100 * lo:.0f}-{100 * hi:.0f}%)")
        if "rtt" in s:
            r = s["rtt"]
            lines.append(f"  RTT ms: mean {r['mean']:.0f}, sd {r['sd']:.0f}, median {r['median']:.0f}, p90 {r['p90']:.0f}")
        if "snr" in s:
            r = s["snr"]
            lines.append(f"  Weakest hop dB: mean {r['mean']:+.2f}, sd {r['sd']:.2f}, worst {r['worst']:+.2f}")
    if "delivery_pts" in stats:
        parts = [f"delivery {stats['delivery_pts']:+.0f} pts (p {_p(stats['delivery_p'])})"]
        if "snr_db" in stats:
            parts.append(f"weakest hop {stats['snr_db']:+.2f} dB (p {_p(stats.get('snr_p'))})")
        if "rtt_ms" in stats:
            parts.append(f"RTT {stats['rtt_ms']:+.0f} ms (p {_p(stats.get('rtt_p'))})")
        lines.append("PCES - default: " + ", ".join(parts))
    lines.append(stats["verdict"])
    return "\n".join(lines)


# ---- routes -------------------------------------------------------------------------------------

def route_from_previous(previous: Any) -> list[str] | None:
    """A route kept at install time, (out_path, out_path_len, last_path), as hop hashes; None: it flooded."""
    if not previous or previous[1] is None or int(previous[1]) < 0:
        return None
    plen = int(previous[1])
    n, size = plen & 0x3F, (plen >> 6) + 1
    raw = bytes(previous[0] or b"")[: n * size]
    return [raw[i * size:(i + 1) * size].hex().upper() for i in range(n)]


def trace_hops(route: list[str], target_key: str, relay_target: bool) -> list[str]:
    """What a trace along *route* covers: its relays, and a relaying target's own hash last."""
    hops = [h.upper() for h in route]
    if relay_target:
        width = len(hops[0]) // 2 if hops else 2
        hops.append(target_key[: width * 2].upper())
    return hops


def _shown(route: list[str] | None) -> str:
    return "flood" if route is None else (" > ".join(route) or "direct")


# ---- the run -----------------------------------------------------------------------------------

@dataclass
class RouteBench:
    """One comparison for one target. on_update(status, stats or None) comes from the run's thread."""

    backend: BenchBackend
    target: str
    pces_route: list[str]
    samples: int = DEFAULT_SAMPLES
    gap_s: float = DEFAULT_GAP_S
    previous: Any = None                 # the route kept when the PCES route was installed
    csv_dir: Path | None = None
    on_update: Callable[[str, dict | None], None] = lambda *_: None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time

    stopped: bool = False
    default_route: list[str] | None = None
    default_how: str = ""
    results: list[Sample] = field(default_factory=list)
    csv_path: Path | None = None
    error: str | None = None

    def stop(self) -> None:
        self.stopped = True

    def minutes(self) -> float:
        """About how long a run takes: two traces a round, each up to the gap plus a trace."""
        return self.samples * 2 * (self.gap_s + TRACE_S / 2) / 60

    def _fail(self, why: str) -> dict:
        self.error = why
        self.on_update(why, None)
        return {"error": why}

    def find_default(self) -> list[str] | None:
        """MeshCore's own fixed route to the target: its current route unless that came from PCES,
        else the one kept when the PCES route was installed, else one flooded discovery."""
        b = self.backend
        pces = [h.upper() for h in self.pces_route]
        cur = b.pces_route_now(self.target)
        from_pces = b.pces_badge(self.target) is not None or (cur is not None and [h.upper() for h in cur] == pces)
        if cur is not None and not from_pces:
            self.default_route, self.default_how = [h.upper() for h in cur], "its current route"
            return self.default_route
        prev = route_from_previous(self.previous)
        if prev is not None:
            self.default_route, self.default_how = prev, "the route it had before PCES"
            return prev
        self.on_update("No fixed default route: finding the one MeshCore would learn "
                       "(one flooded request, not retried; transmits)…", None)
        r = b.pces_discover_route(self.target)
        if not r.get("success") or r.get("route") is None:
            self.default_how = f"discovery failed: {r.get('reason') or 'no reply'}"
            return None
        self.default_route, self.default_how = [h.upper() for h in r["route"]], "found by one flooded discovery"
        return self.default_route

    def run(self) -> dict:
        b = self.backend
        t = b.pces_target(self.target)
        if not t or not t.get("key"):
            return self._fail(f"{self.target}: no public key known")
        relay = t.get("node_type") in (2, 3)
        if not self.pces_route and not relay:
            return self._fail("The PCES route is direct (no relays): a companion doesn't relay a trace, "
                              "so there is nothing to sample.")
        default = self.find_default()
        if default is None:
            return self._fail(f"No default route to compare with ({self.default_how}).")
        if [h.upper() for h in default] == [h.upper() for h in self.pces_route]:
            return self._fail(f"The default route is the PCES route ({_shown(default)}): nothing to compare.")
        if not default and not relay:
            return self._fail("The default route is direct (no relays): a companion doesn't relay a trace, "
                              "so there is nothing to sample.")
        hops = {DEFAULT: trace_hops(default, t["key"], relay), PCES: trace_hops(self.pces_route, t["key"], relay)}
        out = self._open_csv()
        t0 = self.clock()
        seq = 0
        last = t0 if self.default_how == "found by one flooded discovery" else None   # a gap after it too
        try:
            for i in range(self.samples):
                for route in ((DEFAULT, PCES) if i % 2 == 0 else (PCES, DEFAULT)):
                    for _attempt in range(BUSY_RETRIES + 1):
                        if self.stopped:
                            break
                        if last is not None:
                            self._wait(last + self.gap_s, f"Sample {i + 1} of {self.samples}, "
                                       f"one every {self.gap_s:.0f} s…")
                            if self.stopped:
                                break
                        self.on_update(f"Sample {i + 1} of {self.samples}: trace along the {route} route "
                                       f"{' > '.join(hops[route])} and back (transmits)…", None)
                        r = b.pces_trace(hops[route])
                        last = self.clock()
                        if r.get("busy"):
                            continue   # another trace was waiting: nothing sent, try this slot again
                        seq += 1
                        s = self._sample(seq, round((last - t0) * 1000), route, r)
                        self.results.append(s)
                        if out is not None:
                            self._row(out, s)
                        self.on_update(f"Sample {i + 1} of {self.samples} ({route}): "
                                       + (f"back in {s.rtt_ms} ms" if s.delivered else "no reply"),
                                       compare(self.results))
                        break
                    if self.stopped:
                        break
                if self.stopped:
                    break
        finally:
            if out is not None:
                out.close()
        stats = compare(self.results)
        done = "Stopped" if self.stopped else "Done"
        saved = f" Samples saved to {self.csv_path}." if self.csv_path else ""
        self.on_update(f"{done}: {len(self.results)} samples.{saved}", stats)
        return {"stats": stats, "csv": str(self.csv_path) if self.csv_path else None}

    def _wait(self, until: float, status: str) -> None:
        self.on_update(status, None)
        while not self.stopped:
            left = until - self.clock()
            if left <= 0:
                return
            self.sleep(min(left, 0.5))

    @staticmethod
    def _sample(seq: int, ms: int, route: str, r: dict) -> Sample:
        if not r.get("success"):
            return Sample(seq, ms, route, False)
        snrs = [float(lk["snr"]) for lk in r.get("links") or [] if lk.get("snr") is not None]
        return Sample(seq, ms, route, True, r.get("rtt_ms"), min(snrs) if snrs else None, snrs)

    def _open_csv(self) -> TextIO | None:
        if self.csv_dir is None:
            return None
        self.csv_dir.mkdir(parents=True, exist_ok=True)
        epoch = int(self.wall())
        self.csv_path = self.csv_dir / f"bench-{epoch}.csv"
        f = self.csv_path.open("w", encoding="utf-8", newline="")
        safe = self.target.replace(",", " ")
        f.write(f"# PCES route benchmark: target={safe}, default={_shown(self.default_route)} "
                f"({self.default_how}), pces={_shown(self.pces_route)}, rounds={self.samples} per route, "
                f"gap={self.gap_s:.0f} s, epoch={epoch}\n")
        f.write("seq,ms,route,delivered,rtt_ms,weakest_snr_db,hop_snrs_db\n")
        f.flush()
        return f

    @staticmethod
    def _row(f: TextIO, s: Sample) -> None:
        if s.delivered:
            hops = " ".join(f"{v:.2f}" for v in s.hop_snrs)
            weak = "" if s.weakest is None else f"{s.weakest:.2f}"
            f.write(f"{s.seq},{s.ms},{s.route},1,{s.rtt_ms if s.rtt_ms is not None else ''},{weak},{hops}\n")
        else:
            f.write(f"{s.seq},{s.ms},{s.route},0,,,\n")
        f.flush()
