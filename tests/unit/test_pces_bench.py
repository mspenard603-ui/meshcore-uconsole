"""Route benchmark: PCES route vs MeshCore's own route, by traces (meshcore/pces_bench.py). [pces patch]"""

from __future__ import annotations

import pytest

from meshcore_console.meshcore import pces_bench as pb
from meshcore_console.meshcore.pces_bench import DEFAULT, PCES, RouteBench, Sample

KEY = "CC33" + "0" * 60


# ---- statistics --------------------------------------------------------------------------------

def test_wilson_interval() -> None:
    lo, hi = pb.wilson(8, 10)
    assert lo == pytest.approx(0.4902, abs=1e-4) and hi == pytest.approx(0.9433, abs=1e-4)
    assert pb.wilson(0, 0) == (0.0, 1.0)


def test_fisher_exact_tea_tasting() -> None:
    assert pb.fisher_exact(3, 1, 1, 3) == pytest.approx(0.485714, abs=1e-5)
    assert pb.fisher_exact(10, 0, 0, 10) == pytest.approx(1.0825e-5, rel=1e-3)


def test_t_distribution_tail() -> None:
    # two-sided p of t = 2 with 10 degrees of freedom
    assert pb.betainc(5, 0.5, 10 / (10 + 4)) == pytest.approx(0.07339, abs=1e-4)


def test_welch() -> None:
    assert pb.welch([1, 2, 3, 4, 5], [2, 4, 6, 8, 10]) == pytest.approx(0.1075, abs=1e-3)   # t = -1.90, df = 5.88
    assert pb.welch([1.0], [2.0, 3.0]) is None
    assert pb.welch([3, 3, 3], [3, 3, 3]) == 1.0


def test_compare_needs_samples_then_judges() -> None:
    few = [Sample(1, 0, DEFAULT, True, 900, 2.0), Sample(2, 0, PCES, True, 800, 6.0)]
    assert pb.compare(few)["verdict"] == "Too few samples to tell yet."
    s = [Sample(i, 0, DEFAULT, i % 2 == 0, 1500 + i, -3.0 + 0.1 * i) for i in range(20)]
    s += [Sample(100 + i, 0, PCES, True, 1000 + i, 6.0 + 0.1 * i) for i in range(20)]
    st = pb.compare(s)
    assert st["delivery_pts"] == pytest.approx(50) and st["delivery_p"] < 0.05
    assert "PCES delivers more." in st["verdict"] and "PCES has the stronger weakest hop." in st["verdict"]
    assert "PCES is faster." in st["verdict"]
    text = pb.report(st)
    assert "Default: delivered 10/20 = 50%" in text and "PCES - default: delivery +50 pts" in text


def test_route_from_previous() -> None:
    assert pb.route_from_previous(([0xF7, 0xC3, 0x60, 0x79], 0x42, None)) == ["F7C3", "6079"]
    assert pb.route_from_previous(([], -1, None)) is None
    assert pb.route_from_previous(None) is None


# ---- the run, against a fake radio --------------------------------------------------------------

class Fake:
    def __init__(self, *, node_type=2, now=None, badge=None, discover=None, fail=(), busy=0):
        self.node_type, self.now, self.badge = node_type, now, badge
        self.discover = discover or {"success": False, "reason": "no reply in 30 s"}
        self.fail, self.busy = set(fail), busy
        self.traces: list[list[str]] = []
        self.discovered = 0

    def pces_width(self): return 2
    def pces_target(self, name): return {"name": name, "key": KEY, "node_type": self.node_type, "path": self.now}
    def pces_route_now(self, name): return self.now
    def pces_badge(self, name): return self.badge
    def pces_discover_route(self, name):
        self.discovered += 1
        return self.discover

    def pces_trace(self, hops):
        if self.busy:
            self.busy -= 1
            return {"success": False, "busy": True}
        self.traces.append(list(hops))
        if hops[0] in self.fail:
            return {"success": False, "reason": "lost"}
        return {"success": True, "rtt_ms": 1200 if hops[0] == "AA11" else 2000,
                "links": [{"snr": 5.0}, {"snr": 2.5}, {"snr": None}]}


def _bench(fake, tmp_path=None, **kw):
    clock = [0.0]
    updates: list[str] = []
    b = RouteBench(backend=fake, target="X", pces_route=kw.pop("pces", ["AA11", "BB22"]),
                   samples=kw.pop("samples", 3), gap_s=10, csv_dir=tmp_path,
                   sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0],
                   wall=lambda: 1_700_000_000, on_update=lambda st, _s: updates.append(st), **kw)
    return b, updates, clock


def test_alternates_and_writes_csv(tmp_path) -> None:
    fake = Fake(now=["F7", "60"], fail={"F7"})
    b, updates, clock = _bench(fake, tmp_path)
    out = b.run()
    # a repeater target: its own hash ends each trace; default first, then PCES first, ...
    d, p = ["F7", "60", "CC"], ["AA11", "BB22", "CC33"]
    assert fake.traces == [d, p, p, d, d, p]
    assert b.default_how == "its current route" and fake.discovered == 0
    assert clock[0] >= 50                       # a 10 s gap between each of the 6 traces
    lines = (tmp_path / "bench-1700000000.csv").read_text().splitlines()
    assert lines[0].startswith("# PCES route benchmark: target=X, default=F7 > 60 (its current route), "
                               "pces=AA11 > BB22, rounds=3 per route, gap=10 s")
    assert lines[1] == "seq,ms,route,delivered,rtt_ms,weakest_snr_db,hop_snrs_db"
    assert lines[2].startswith("1,") and lines[2].endswith(",default,0,,,")
    assert lines[3].endswith(",pces,1,1200,2.50,5.00 2.50")
    assert len(lines) == 8 and out["csv"].endswith("bench-1700000000.csv")
    assert out["stats"][PCES]["k"] == 3 and out["stats"][DEFAULT]["k"] == 0


def test_a_pces_route_in_use_is_not_the_default() -> None:
    # The contact routes over the PCES route now: the route kept at install time is the default.
    fake = Fake(now=["AA11", "BB22"], badge="confirmed")
    b, _, _ = _bench(fake, previous=([0xF7, 0x60], 0x02, ["F7", "60"]), samples=1)
    b.run()
    assert b.default_route == ["F7", "60"] and b.default_how == "the route it had before PCES"


def test_no_fixed_route_is_discovered_once() -> None:
    fake = Fake(now=None, discover={"success": True, "route": ["E1", "D2"]})
    b, updates, _ = _bench(fake, samples=1)
    b.run()
    assert fake.discovered == 1 and b.default_route == ["E1", "D2"]
    assert b.default_how == "found by one flooded discovery"
    assert any("one flooded request" in u for u in updates)


def test_failed_discovery_samples_nothing() -> None:
    fake = Fake(now=None)
    b, _, _ = _bench(fake)
    out = b.run()
    assert fake.discovered == 1 and not fake.traces
    assert "No default route to compare with (discovery failed: no reply in 30 s)" in out["error"]


def test_same_route_or_a_direct_companion_route_is_refused() -> None:
    fake = Fake(now=["AA11", "BB22"], discover={"success": True, "route": ["AA11", "BB22"]})
    out = _bench(fake)[0].run()   # its route is the PCES one, so the default is discovered: the same
    assert "nothing to compare" in out["error"] and not fake.traces
    out = _bench(Fake(node_type=1, now=[]))[0].run()
    assert "companion doesn't relay a trace" in out["error"]


def test_companion_traces_only_the_relays() -> None:
    fake = Fake(node_type=1, now=["F7"])
    _bench(fake, samples=1)[0].run()
    assert fake.traces == [["F7"], ["AA11", "BB22"]]


def test_busy_trace_slot_is_tried_again_and_stop_ends_early() -> None:
    fake = Fake(now=["F7"], busy=2)
    b, _, _ = _bench(fake, samples=2)
    b.run()
    assert len(fake.traces) == 4 and len(b.results) == 4      # busy attempts aren't samples
    fake2 = Fake(now=["F7"])
    b2, _, _ = _bench(fake2, samples=5)
    b2.backend.pces_trace = lambda hops: (b2.stop(), {"success": True, "rtt_ms": 1, "links": []})[1]
    b2.run()
    assert len(b2.results) == 1
