from types import SimpleNamespace

from meshcore_console.meshcore import activity_log, airtime_policy, pces
from meshcore_console.meshcore.pces_auto import COOLDOWN_S, HOURLY_CAP, PcesAuto


class FakeClient:
    def __init__(self, auto=True, routes=None, recent_ok=False):
        self.settings = SimpleNamespace(pces_auto=auto)
        self.routes = routes or {}
        self.recent_ok = recent_ok
        self._peers = {}

    def get_settings(self): return self.settings
    def get_status(self): return SimpleNamespace(connected=True)
    def pces_servers(self): return [{"name": "Granite", "key": "EE" * 32}]
    def _contact_route(self, name): return self.routes.get(name)
    def pces_recent_ok(self, name, within): return self.recent_ok


def _auto(client, now):
    return PcesAuto(client, clock=lambda: now[0], start_thread=False)


def test_guard_rails(monkeypatch) -> None:
    monkeypatch.setattr(activity_log, "ACTIVITY", activity_log.ActivityLog())
    now = [1000.0]
    off = _auto(FakeClient(auto=False), now)
    assert not off.request("A", "favourite")
    a = _auto(FakeClient(), now)
    assert a.request("A", "favourite") and not a.request("A", "favourite")   # already queued
    a._queue.clear()
    a._last["A"] = now[0]
    assert not a.request("A", "route failed")                               # cooldown
    now[0] += COOLDOWN_S + 1
    assert a.request("A", "route failed")


def test_favourite_heard_directly_is_not_queried() -> None:
    a = _auto(FakeClient(routes={"Near": []}), [0.0])
    a.favourite("Near")
    a.favourite("Far")
    assert [q[0] for q in a._queue] == ["Far"]


def test_never_replace_a_working_route() -> None:
    c = FakeClient(routes={"Learned": ["F7C3"], "Flooding": None, "Fav": ["F7C3"]})
    a = _auto(c, [0.0])
    assert a._veto("Learned", "route failed") == "a route was learned meanwhile"
    assert a._veto("Flooding", "route failed") is None
    assert a._veto("Fav", "favourite") is None          # nothing answered over it lately
    c.recent_ok = True
    assert "answered" in a._veto("Fav", "favourite")


def test_hourly_cap(monkeypatch) -> None:
    monkeypatch.setattr(activity_log, "ACTIVITY", activity_log.ActivityLog())
    now = [5000.0]
    a = _auto(FakeClient(), now)
    a._recent.extend([now[0] - 10] * HOURLY_CAP)
    assert a.run_one("A", "favourite", None) is None
    assert "automatic queries in the last hour" in activity_log.ACTIVITY.entries("A")[-1].text


def test_forgotten_route_is_reported_to_listeners() -> None:
    heard = []
    airtime_policy.ROUTE_FORGOTTEN_LISTENERS.append(lambda n, r: heard.append((n, r)))
    try:
        contact = SimpleNamespace(out_path=[0xF7, 0xC3, 0x60, 0x79], out_path_len=0x42)
        for _ in range(airtime_policy.ROUTE_MISSES_FORGET):
            airtime_policy.forget_route_after_misses(contact, "Parmesan")
        assert heard == [("Parmesan", ["F7C3", "6079"])] and contact.out_path_len == -1
    finally:
        airtime_policy.ROUTE_FORGOTTEN_LISTENERS.pop()
        airtime_policy.ROUTE_MISSES.ok("Parmesan")


def test_server_advert_asks_unless_heard_directly() -> None:
    a = _auto(FakeClient(routes={"Near": []}), [0.0])
    a.server_advert("Near")
    a.server_advert("Far")
    a.server_advert("Far")                    # the next advert: already queued
    assert [(q[0], q[1]) for q in a._queue] == [("Far", "server advert")]
