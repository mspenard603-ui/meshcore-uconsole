"""Hold a transmission until the neighbours have relayed the packet just heard.

A packet that will be relayed (any flood, or a direct packet with hops still to go) is
retransmitted by the repeaters around us after a short random delay. Answering it at once
puts our packet on the air at the same moment as those relays: listen-before-talk sees a
clear channel (the relay has not started yet), and the station we answer, which hears both,
loses ours. On the uConsole this lost every other PCES INFO request: sent ~0.2 s after the
room's flood login reply, while NH-MANCH next to it was relaying that reply.

Relayed copies were seen ending up to ~1.2 s after the original, so a send waits until
RELAY_WINDOW after the last relayable packet heard (at most MAX_HOLD, on a busy channel).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

logger = logging.getLogger(__name__)

RELAY_WINDOW = 1.5   # seconds after a relayable packet ends during which relays are expected
MAX_HOLD = 4.0       # never hold one send longer than this


def will_be_relayed(raw: bytes) -> bool:
    """Flood packets are relayed by every repeater around; direct ones while hops remain."""
    if len(raw) < 2:
        return False
    route = raw[0] & 0x03            # 0 transport flood, 1 flood, 2 direct, 3 transport direct
    if route in (0, 1):
        return True
    i = 5 if route == 3 else 1       # transport codes (4 bytes) come before path_len
    return len(raw) > i and (raw[i] & 0x3F) > 0


class RelayGuard:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._quiet_at = 0.0

    def note_rx(self, raw: bytes) -> None:
        if will_be_relayed(bytes(raw)):
            self._quiet_at = max(self._quiet_at, self._clock() + RELAY_WINDOW)

    def hold_for(self) -> float:
        return max(0.0, min(self._quiet_at - self._clock(), MAX_HOLD))

    async def wait(self) -> float:
        """Sleep until the relays should be over; returns how long it held."""
        start = self._clock()
        deadline = start + MAX_HOLD
        while True:
            hold = min(self._quiet_at, deadline) - self._clock()
            if hold <= 0:
                return self._clock() - start
            await asyncio.sleep(hold)   # more may be heard meanwhile: check again


def guard_dispatcher(dispatcher: Any, guard: RelayGuard, log: Callable[[str], None]) -> None:
    """Make every send through *dispatcher* wait for *guard* first."""
    send = dispatcher.send_packet

    async def guarded_send(*args: Any, **kwargs: Any) -> Any:
        held = await guard.wait()
        if held >= 0.05:
            log(f"TX held {held:.2f} s for the relays of a packet just heard")
        return await send(*args, **kwargs)

    dispatcher.send_packet = guarded_send
