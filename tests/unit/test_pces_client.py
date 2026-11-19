from types import SimpleNamespace

from meshcore_console.core.models import Peer
from meshcore_console.meshcore import activity_log
from meshcore_console.meshcore.client import MeshcoreClient


def _client(password="", sessions=None):
    peer = Peer(peer_id="7623", display_name="Parmesan", public_key="7623" + "00" * 30)
    logins = []
    c = SimpleNamespace(
        _peers={"Parmesan": peer},
        _repeater_sessions=sessions or {},
        get_saved_repeater_password=lambda n: password,
        login_to_repeater=lambda n, pw: logins.append(pw) or {"success": True},
        login_to_room=lambda n, pw: {"success": True},
        logins=logins,
    )
    c._guest_ok = lambda n: MeshcoreClient._guest_ok(c, n)
    return c


def test_repeater_without_password_or_guest_history_has_no_free_test(monkeypatch) -> None:
    monkeypatch.setattr(activity_log, "ACTIVITY", activity_log.ActivityLog())
    c = _client()
    r = MeshcoreClient.pces_free_test(c, "Parmesan", 2)
    assert r["kind"] is None and not c.logins


def test_repeater_that_took_a_guest_login_gets_one(monkeypatch) -> None:
    log = activity_log.ActivityLog()
    log.add("7623" + "00" * 30, "Parmesan", "Auto-login", "OK (guest)", ok=True)
    monkeypatch.setattr(activity_log, "ACTIVITY", log)
    c = _client()
    r = MeshcoreClient.pces_free_test(c, "Parmesan", 2)
    assert r["kind"].startswith("guest login") and r["success"] and c.logins == [""]


def test_saved_password_is_used(monkeypatch) -> None:
    monkeypatch.setattr(activity_log, "ACTIVITY", activity_log.ActivityLog())
    c = _client(password="pw")
    r = MeshcoreClient.pces_free_test(c, "Parmesan", 2)
    assert r["kind"] == "login with the saved password" and c.logins == ["pw"]


def test_accepted_states(monkeypatch) -> None:
    log = activity_log.ActivityLog()
    monkeypatch.setattr(activity_log, "ACTIVITY", log)
    routes = {"Parmesan": ["F7C3", "6079"], "Gone": None, "Moved": ["AA11"]}
    entries = [
        {"target": "Parmesan", "route": ["F7C3", "6079"], "status": "unverified", "t": 100.0},
        {"target": "Gone", "route": ["F7C3"], "status": "confirmed", "t": 100.0},
        {"target": "Moved", "route": ["F7C3"], "status": "confirmed", "t": 100.0},
    ]
    c = SimpleNamespace(
        _peers={"Parmesan": Peer(peer_id="7623", display_name="Parmesan", public_key="7623" + "00" * 30)},
        _repeater_samples=SimpleNamespace(pces_accepted=lambda: [dict(e) for e in entries]),
        _contact_route=lambda n: routes.get(n),
    )
    got = {e["target"]: e["state"] for e in MeshcoreClient.pces_accepted(c)}
    assert got == {"Parmesan": "unverified", "Gone": "failed", "Moved": "replaced"}
    log.add("7623" + "00" * 30, "Parmesan", "Poll", "OK", ok=True)   # a later exchange worked
    assert MeshcoreClient.pces_accepted(c)[0]["state"] == "confirmed"


def test_badge_metric_only_for_a_plain_pces_route() -> None:
    routes = {"Parmesan": ["F7C3", "6079"], "Hawks": ["F7C3", "6079", "7623"]}
    c = SimpleNamespace(
        _contact_route=lambda n: routes.get(n),
        pces_accepted=lambda: [{"target": "Parmesan", "in_use": True, "state": "confirmed", "metric": 61}],
    )
    c._hybrids = lambda: {"Hawks": {"base": "Parmesan", "path": ["F7C3", "6079", "7623"]}}
    c.pces_badge = MeshcoreClient.pces_badge.__get__(c)
    assert MeshcoreClient.pces_badge_metric(c, "Parmesan") == 61
    assert c.pces_badge("Hawks") == "hybrid" and MeshcoreClient.pces_badge_metric(c, "Hawks") is None


def test_login_confirms_the_pces_route() -> None:
    confirmed = []
    c = SimpleNamespace(
        _contact_route=lambda n: ["F7C3", "6079"],
        _peers={"Parmesan": Peer(peer_id="p", display_name="Parmesan", public_key="7623" + "00" * 30)},
        _repeater_samples=SimpleNamespace(confirm_pces_accepted=lambda *a: confirmed.append(a) or True),
        _event_notify=lambda: confirmed.append("notify"),
        __dict__={},
    )
    c._pces_badge_cache = (0, {"Parmesan": "unverified"}, {})
    MeshcoreClient._pces_login_ok(c, "Parmesan", {"success": False})
    assert not confirmed
    MeshcoreClient._pces_login_ok(c, "Parmesan", {"success": True})
    assert confirmed[0][2] == ["F7C3", "6079"] and confirmed[-1] == "notify"
    assert not hasattr(c, "_pces_badge_cache")
