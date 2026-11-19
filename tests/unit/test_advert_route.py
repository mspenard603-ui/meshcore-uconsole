"""A direct advert must replace a relayed route learned earlier."""

from __future__ import annotations

from types import SimpleNamespace

from meshcore_console.core.models import Peer
from meshcore_console.meshcore.client import MeshcoreClient


def _client(last_path: list[str]) -> SimpleNamespace:
    peer = Peer(peer_id="f7c3", display_name="NH-MANCH", public_key="f7c3" * 16, last_path=last_path)
    synced: list = []
    return SimpleNamespace(
        _peers={"NH-MANCH": peer},
        _sync_contact_to_book=lambda *a, **k: synced.append(k),
        _peer_store=SimpleNamespace(add_or_update=lambda p: None),
        synced=synced,
    )


def _advert(c, *, path_hops, inbound_path=None, path_len_encoded=None) -> list[str]:
    MeshcoreClient._update_existing_peer(
        c, "NH-MANCH", 80, path_hops, -50, 12.0, "f7c3" * 16, False, None, None, True,
        inbound_path=inbound_path, path_len_encoded=path_len_encoded,
    )
    return c._peers["NH-MANCH"].last_path


def test_direct_advert_clears_a_relayed_route() -> None:
    assert _advert(_client(["6079"]), path_hops=[], inbound_path=b"", path_len_encoded=0) == []


def test_relayed_advert_sets_the_route() -> None:
    assert _advert(_client([]), path_hops=["6079"], inbound_path=b"\x60\x79", path_len_encoded=0x41) == ["6079"]


def test_node_discovered_route_from_bytes() -> None:
    assert _advert(_client([]), path_hops=[], inbound_path=b"\x60\x79\xf7\xc3", path_len_encoded=0x42) == ["6079", "F7C3"]


def test_event_without_route_keeps_the_old_one() -> None:
    assert _advert(_client(["6079"]), path_hops=[]) == ["6079"]


def test_stored_path_follows_the_route_the_contact_book_kept() -> None:
    # The contact book keeps the direct route (route-pref) when a relayed copy arrives; the
    # stored path must too, or the next start rebuilds the route from the relayed copy.
    c = _client([])
    contact = SimpleNamespace(out_path=[], out_path_len=0)
    c._session = SimpleNamespace(contact_book=SimpleNamespace(get_by_name=lambda n: contact))
    assert _advert(c, path_hops=["6079"], inbound_path=b"\x60\x79", path_len_encoded=0x41) == []


def _advert_sig(c, *, path_hops, snr, path_len_encoded):
    MeshcoreClient._update_existing_peer(
        c, "NH-MANCH", 80, path_hops, -60 if snr > 0 else -106, snr, "f7c3" * 16, False, None, None, True,
        inbound_path=bytes.fromhex("".join(path_hops)), path_len_encoded=path_len_encoded,
    )
    return c._peers["NH-MANCH"]


def test_relayed_copy_keeps_the_direct_signal() -> None:
    c = _client([])
    contact = SimpleNamespace(out_path=[], out_path_len=0)
    c._session = SimpleNamespace(contact_book=SimpleNamespace(get_by_name=lambda n: contact))
    p = _advert_sig(c, path_hops=[], snr=12.25, path_len_encoded=0)
    assert p.snr == 12.25
    p = _advert_sig(c, path_hops=["6079"], snr=-5.75, path_len_encoded=0x41)   # same advert via NUNC
    assert p.snr == 12.25 and p.rssi == -60 and p.last_path == []


def test_relayed_signal_kept_for_a_station_not_heard_directly() -> None:
    p = _advert_sig(_client(["F7C3"]), path_hops=["F7C3"], snr=11.0, path_len_encoded=0x41)
    assert p.snr == 11.0


def test_pces_install_updates_the_stored_path_and_restore_puts_it_back() -> None:
    stored = []
    peer = Peer(peer_id="b57a", display_name="Hawks Nest", public_key="b57a" * 16, last_path=["F7", "60", "76"])
    contact = SimpleNamespace(out_path=[0xF7, 0x60, 0x76], out_path_len=3)
    c = SimpleNamespace(
        _peers={"Hawks Nest": peer},
        _session=SimpleNamespace(contact_book=SimpleNamespace(get_by_name=lambda n: contact)),
        _peer_store=SimpleNamespace(add_or_update=lambda p: stored.append(list(p.last_path))),
        _event_notify=None,
    )
    c._set_peer_path = lambda n, h: MeshcoreClient._set_peer_path(c, n, h)
    c._install_path = lambda n, h: MeshcoreClient._install_path(c, n, h)
    c.pces_apply_hybrids = lambda **k: []
    c.pces_revert_hybrids = lambda base: []
    prev = MeshcoreClient.pces_install_route(c, "Hawks Nest", ["F7C3", "6079"])
    assert peer.last_path == ["F7C3", "6079"] and contact.out_path_len == 0x42 and stored[-1] == ["F7C3", "6079"]
    MeshcoreClient.pces_restore_route(c, "Hawks Nest", prev)
    assert peer.last_path == ["F7", "60", "76"] and contact.out_path_len == 3
