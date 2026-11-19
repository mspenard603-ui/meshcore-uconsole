from meshcore_console.meshcore.pces_hybrid import hybrid_route, widen

KNOWN = [
    {"name": "NH-MANCH", "key": "F7C3" + "00" * 30},
    {"name": "NUNC", "key": "6079" + "00" * 30},
    {"name": "Parmesan", "key": "7623" + "00" * 30},
    {"name": "Hawks Nest", "key": "B57A" + "00" * 30},
    {"name": "Twin60", "key": "60AA" + "00" * 30},
]


def resolve(prefix):
    return [k for k in KNOWN if k["key"].upper().startswith(prefix.upper())]


def test_widen_needs_a_unique_relay_for_each_short_hash() -> None:
    assert widen(["F7", "76"], 2, resolve) == ["F7C3", "7623"]
    assert widen(["F7", "60"], 2, resolve) is None           # 60: NUNC or Twin60
    assert widen(["F7C3", "6079"], 2, resolve) == ["F7C3", "6079"]


def test_route_through_a_pces_relay_gets_its_pces_head() -> None:
    bases = {"Parmesan": ("7623" + "00" * 30, ["F7C3", "6079"])}
    route = ["F7C3", "8806", "7623", "B57A"]                   # learned, via 8806
    assert hybrid_route(route, bases, 2, resolve) == ("Parmesan", ["F7C3", "6079", "7623", "B57A"])


def test_one_byte_learned_route_is_widened() -> None:
    bases = {"Parmesan": ("7623" + "00" * 30, ["F7C3", "6079"])}
    # "76" names only Parmesan; "B5" only Hawks Nest; the ambiguous "60" is before the base and dropped
    assert hybrid_route(["F7", "60", "76", "B5"], bases, 2, resolve) == ("Parmesan", ["F7C3", "6079", "7623", "B57A"])


def test_no_hybrid_when_ambiguous_already_or_too_long() -> None:
    bases = {"NUNC": ("6079" + "00" * 30, ["F7C3"])}
    assert hybrid_route(["F7", "60", "B5"], bases, 2, resolve) is None              # "60" names two nodes
    assert hybrid_route(["F7C3", "6079", "B57A"], bases, 2, resolve) is None        # already the hybrid
    long_head = {"NUNC": ("6079" + "00" * 30, ["F7C3"] * 31)}
    assert hybrid_route(["F7C3", "6079", "B57A"], long_head, 2, resolve) is None    # over 64 bytes


def test_furthest_base_wins() -> None:
    bases = {"NH-MANCH": ("F7C3" + "00" * 30, []), "Parmesan": ("7623" + "00" * 30, ["F7C3", "6079"])}
    assert hybrid_route(["F7C3", "8806", "7623", "B57A"], bases, 2, resolve)[0] == "Parmesan"


def test_client_applies_and_reverts_hybrids() -> None:
    from types import SimpleNamespace

    from meshcore_console.core.models import Peer
    from meshcore_console.meshcore.client import MeshcoreClient

    routes = {"Parmesan": ["F7C3", "6079"], "Hawks Nest": ["F7", "60", "76"], "Direct": []}
    stored = {}
    peers = {
        "Parmesan": Peer(peer_id="p", display_name="Parmesan", public_key="7623" + "00" * 30, is_repeater=True),
        "Hawks Nest": Peer(peer_id="h", display_name="Hawks Nest", public_key="B57A" + "00" * 30, is_repeater=True),
        "Direct": Peer(peer_id="d", display_name="Direct", public_key="DD00" + "00" * 30),
    }
    samples = SimpleNamespace(
        pces_accepted=lambda: [{"target": "Parmesan", "route": ["F7C3", "6079"]}],
        pces_hybrids=lambda: {},
        set_pces_hybrid=lambda n, d: stored.__setitem__(n, d) if d else stored.pop(n, None),
    )
    c = SimpleNamespace(_peers=peers, _session=object(), _connected=True, _repeater_samples=samples,
                        _contact_route=lambda n: routes.get(n), pces_width=lambda: 2,
                        pces_repeaters_matching=resolve)
    c._install_path = lambda n, hops: routes.__setitem__(n, list(hops))
    for m in ("_hybrids", "_hybrid_bases", "pces_apply_hybrids", "pces_revert_hybrids", "pces_badge"):
        setattr(c, m, getattr(MeshcoreClient, m).__get__(c))
    assert c.pces_apply_hybrids() == ["Hawks Nest"]
    assert routes["Hawks Nest"] == ["F7C3", "6079", "7623"]
    assert stored["Hawks Nest"]["orig"] == ["F7", "60", "76"] and c.pces_badge("Hawks Nest") == "hybrid"
    assert routes["Direct"] == []                                     # heard directly: left alone
    assert c.pces_revert_hybrids("Parmesan") == ["Hawks Nest"]
    assert routes["Hawks Nest"] == ["F7", "60", "76"] and "Hawks Nest" not in stored


def test_no_loop_through_a_relay_twice() -> None:
    known = KNOWN + [{"name": "2F2B", "key": "2F2B" + "00" * 30}, {"name": "4BB0", "key": "4BB0" + "00" * 30}]

    def res(p):
        return [k for k in known if k["key"].upper().startswith(p.upper())]

    bases = {"Hawks Nest": ("B57A" + "00" * 30, ["F7C3", "6079", "7623", "2F2B"])}
    assert hybrid_route(["6079", "B57A", "2F2B", "4BB0"], bases, 2, res) is None
