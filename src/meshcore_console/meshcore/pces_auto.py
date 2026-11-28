"""Automatic PCES queries: ask for a route on its own when it is worth the airtime. [pces patch]

Triggers (see MeshcoreClient for the hooks):
  * route failed: two unanswered requests cleared a contact's route (airtime_policy). A measured
    route is worth most exactly then. PCES offering the same route again is not installed.
  * favourite: a node was made a favourite (it has no route, or only a relayed one).
  * server advert: a PCES server's advert was heard; it is asked for the Best Path to itself
    (unless heard directly). Adverts repeat, so the per-node cooldown bounds it.

Not on new contacts, other adverts or route changes: adverts add contacts all the time, and a
query per node would be a storm for nodes never talked to.

Guard rails: one query at a time (pces.RUN_LOCK, shared with the PCES page), a per-node cooldown,
an hourly cap, only with the radio connected and a PCES server known. A route is only installed
where none works: the run's may_install veto skips it when a route was learned meanwhile (route
failed) or the current one has been answered recently (favourite). The same 4a data check as a run
by hand applies; no trace is ever sent. Every query is logged in the repeater activity log.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Callable

logger = logging.getLogger(__name__)

COOLDOWN_S = 6 * 3600     # per node
HOURLY_CAP = 6            # queries per rolling hour, all nodes together
RECENT_OK_S = 24 * 3600   # a favourite whose route answered this recently keeps it


class PcesAuto:
    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time,
                 start_thread: bool = True) -> None:
        self._client = client
        self._clock = clock
        self._queue: deque[tuple[str, str, list[str] | None]] = deque()
        self._last: dict[str, float] = {}
        self._recent: deque[float] = deque()
        self._cv = threading.Condition()
        self._start_thread = start_thread
        self._thread: threading.Thread | None = None

    # ---- triggers -----------------------------------------------------------
    def route_failed(self, name: str, dropped: list[str]) -> None:
        self.request(name, "route failed", avoid=dropped)

    def favourite(self, name: str) -> None:
        route = self._client._contact_route(name)
        if route == []:
            return   # heard directly: nothing to route
        self.request(name, "favourite")

    def server_advert(self, name: str) -> None:
        """A PCES server's advert: ask it for the Best Path to itself (B = the answering station).
        Every advert repeats this, so the per-node cooldown keeps it to one query per 6 h."""
        if self._client._contact_route(name) == []:
            return   # heard directly: nothing to route
        self.request(name, "server advert")

    def request(self, name: str, trigger: str, avoid: list[str] | None = None) -> bool:
        """Queue a query for *name*; False (and why, in the log) when a guard rail says no."""
        if not self._client.get_settings().pces_auto:
            return False
        now = self._clock()
        with self._cv:
            if any(q[0] == name for q in self._queue):
                return False
            if now - self._last.get(name, -1e12) < COOLDOWN_S:
                logger.info("PCES auto: %s (%s) skipped, asked within %d h", name, trigger, COOLDOWN_S // 3600)
                return False
            self._queue.append((name, trigger, avoid))
            self._cv.notify()
        if self._start_thread and self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="pces-auto")
            self._thread.start()
        return True

    # ---- the worker -----------------------------------------------------------
    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._queue:
                    self._cv.wait()
                job = self._queue.popleft()
            try:
                self.run_one(*job)
            except Exception:  # noqa: BLE001 - one bad query must not stop the worker
                logger.exception("PCES auto query for %s failed", job[0])

    def run_one(self, name: str, trigger: str, avoid: list[str] | None) -> dict | None:
        from meshcore_console.meshcore.pces import RUN_LOCK, PcesRun

        c = self._client
        now = self._clock()
        while self._recent and now - self._recent[0] > 3600:
            self._recent.popleft()
        if len(self._recent) >= HOURLY_CAP:
            self._log(name, f"{trigger}: skipped, {HOURLY_CAP} automatic queries in the last hour", None)
            return None
        if not getattr(c.get_status(), "connected", False) or not c.pces_servers():
            self._log(name, f"{trigger}: skipped, no radio or no PCES server known", None)
            return None
        self._recent.append(now)
        self._last[name] = now
        steps: dict[str, tuple[str, str]] = {}
        run = PcesRun(backend=c, target=name, trigger=f"auto: {trigger}", avoid_route=avoid,
                      on_step=lambda s, st, d: steps.__setitem__(s, (st, d)),
                      may_install=lambda: self._veto(name, trigger))
        with RUN_LOCK:
            result = run.run()
        failed = next((f"{s}: {d}" for s, (st, d) in steps.items() if st == "failed"), None)
        if result.get("installed"):
            self._log(name, f"{trigger}: route {' > '.join(result.get('out_path') or []) or 'direct'} "
                      f"installed ({steps.get('real', ('', ''))[1]})", True)
        elif failed:
            self._log(name, f"{trigger}: no route installed ({failed})", False)
        else:
            why = steps.get("real", ("", ""))[1] or "no route installed"
            self._log(name, f"{trigger}: {why}", None)
        return result

    def _veto(self, name: str, trigger: str) -> str | None:
        """Never replace a route that works."""
        c = self._client
        route = c._contact_route(name)
        if trigger == "route failed":
            return "a route was learned meanwhile" if route is not None else None
        if route is None:
            return None
        if c.pces_recent_ok(name, RECENT_OK_S):
            return "its current route has been answered in the last day"
        return None

    def _log(self, name: str, text: str, ok: bool | None) -> None:
        from meshcore_console.meshcore.activity_log import ACTIVITY

        peer = self._client._peers.get(name)
        key = (peer.public_key or peer.peer_id) if peer is not None else name
        logger.info("PCES auto %s: %s", name, text)
        try:
            ACTIVITY.add(key, name, "PCES (auto)", text, ok)
        except Exception:  # noqa: BLE001
            logger.exception("could not log the PCES auto query")
