import asyncio

from meshcore_console.meshcore.relay_guard import MAX_HOLD, RELAY_WINDOW, RelayGuard, guard_dispatcher, will_be_relayed


def test_what_gets_relayed() -> None:
    assert will_be_relayed(bytes.fromhex("054057c7c994"))          # flood RESPONSE (the login reply)
    assert will_be_relayed(bytes.fromhex("1e41f7c3c757"))          # direct, one hop to go
    assert not will_be_relayed(bytes.fromhex("1e40c757ecd4"))      # direct, delivered
    assert will_be_relayed(bytes.fromhex("0000000000" + "41f7c3"))  # transport flood
    assert not will_be_relayed(bytes.fromhex("03aabbccdd40"))      # transport direct, delivered
    assert not will_be_relayed(b"\x05")


def test_hold_after_a_relayable_packet() -> None:
    now = [100.0]
    g = RelayGuard(clock=lambda: now[0])
    assert g.hold_for() == 0
    g.note_rx(bytes.fromhex("1e40c757"))       # delivered direct: nothing to wait for
    assert g.hold_for() == 0
    g.note_rx(bytes.fromhex("054057c7"))
    assert g.hold_for() == RELAY_WINDOW
    now[0] += 1.0
    assert abs(g.hold_for() - (RELAY_WINDOW - 1.0)) < 1e-9
    now[0] += 5
    assert g.hold_for() == 0


def test_guarded_send_waits_then_sends() -> None:
    sent = []

    class D:
        async def send_packet(self, pkt, wait_for_ack=False):
            sent.append(pkt)
            return True

    d, g = D(), RelayGuard()
    logs: list[str] = []
    guard_dispatcher(d, g, logs.append)

    async def go():
        g._quiet_at = g._clock() + 0.2
        t0 = g._clock()
        assert await d.send_packet("p", wait_for_ack=False)
        return g._clock() - t0

    took = asyncio.run(go())
    assert sent == ["p"] and 0.15 < took < MAX_HOLD and logs
