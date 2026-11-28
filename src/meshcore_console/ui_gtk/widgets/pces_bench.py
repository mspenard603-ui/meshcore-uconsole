"""Compare routes: the PCES route against MeshCore's own fixed route, by traces. [pces patch]

A window over the PCES page (meshcore.pces_bench does the work). It stays open on its own and
the run goes on when it is closed; reopening it shows the run.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk, Pango

from meshcore_console.meshcore.pces_bench import (
    DEFAULT_GAP_S, DEFAULT_SAMPLES, MAX_SAMPLES, MIN_GAP_S, RouteBench, report, route_from_previous,
)

logger = logging.getLogger(__name__)

ABOUT = ("Compares the PCES route with MeshCore's own fixed route (never a flood), apples to apples: "
         "traces out along each route and back, alternating. With no fixed default route known, Run "
         "first finds the one MeshCore would learn with one flooded request (not retried) and puts the "
         "contact's route back. Statistics: delivery with a 95% interval, RTT and the weakest hop's SNR, "
         "p-values for the differences. Every sample goes to a CSV. Nothing is installed or changed. "
         "Every trace transmits, once per hop each way.")


def _wrapped(text: str = "", *, dim: bool = False, mono: bool = False) -> Gtk.Label:
    lab = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)
    lab.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    lab.set_size_request(600, -1)   # fixed width: a wrapped label must not size the window
    if dim:
        lab.add_css_class("dim-label")
    if mono:
        lab.add_css_class("monospace")
    return lab


class PcesBenchWindow(Gtk.Window):
    def __init__(self, service: Any, *, on_running: Callable[[bool], None] = lambda _r: None) -> None:
        super().__init__(title="Compare routes")
        self._service = service
        self._on_running = on_running
        self._bench: RouteBench | None = None
        self._target: str | None = None
        self._pces_route: list[str] | None = None
        self._previous: Any = None
        self.set_hide_on_close(True)
        self.set_default_size(660, 560)

        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{side}")(14)
        self._title = Gtk.Label(label="Compare routes", xalign=0)
        self._title.add_css_class("section-title")
        body.append(self._title)
        body.append(_wrapped(ABOUT, dim=True))

        self._routes = _wrapped(mono=True)
        body.append(self._routes)

        grid = Gtk.Grid(column_spacing=10, row_spacing=6)
        self._samples = Gtk.SpinButton.new_with_range(1, MAX_SAMPLES, 1)
        self._samples.set_value(DEFAULT_SAMPLES)
        self._gap = Gtk.SpinButton.new_with_range(MIN_GAP_S, 600, 5)
        self._gap.set_value(DEFAULT_GAP_S)
        for row, (text, spin, tip) in enumerate((
                ("Samples per route", self._samples, "Traces along each route"),
                ("Gap between traces (s)", self._gap, f"At least {MIN_GAP_S} s: every hop answers a trace"))):
            lab = Gtk.Label(label=text, xalign=0)
            spin.set_tooltip_text(tip)
            spin.connect("value-changed", lambda *_: self._update_buttons())
            grid.attach(lab, 0, row, 1, 1)
            grid.attach(spin, 1, row, 1, 1)
        body.append(grid)

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._run_btn = Gtk.Button.new_with_label("Run")
        self._run_btn.add_css_class("suggested-action")
        self._run_btn.connect("clicked", self._on_run)
        buttons.append(self._run_btn)
        self._stop_btn = Gtk.Button.new_with_label("Stop")
        self._stop_btn.set_sensitive(False)
        self._stop_btn.connect("clicked", self._on_stop)
        buttons.append(self._stop_btn)
        self._spinner = Gtk.Spinner()
        buttons.append(self._spinner)
        body.append(buttons)

        self._status = _wrapped(dim=True)
        body.append(self._status)
        self._stats = _wrapped(mono=True)
        body.append(self._stats)
        self._csv = _wrapped(dim=True)
        body.append(self._csv)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_child(body)
        self.set_child(scroll)

    # ---- set up for a target (from the PCES page) ---------------------------------------------
    def running(self) -> bool:
        return self._bench is not None

    def show_for(self, target: str, pces_route: list[str] | None, previous: Any, why_none: str = "") -> None:
        """Open for *target*; a running comparison keeps its own target."""
        if self._bench is None:
            self._target, self._pces_route, self._previous = target, pces_route, previous
            self._title.set_label(f"Compare routes: {target}")
            self._stats.set_label("")
            self._csv.set_label("")
            self._status.set_label(why_none if pces_route is None else "")
            self._show_routes()
        self._update_buttons()
        self.present()

    def _show_routes(self) -> None:
        if self._pces_route is None:
            self._routes.set_label("")
            return
        pces = " > ".join(self._pces_route) or "direct"
        try:
            cur = self._service.pces_route_now(self._target)
            badge = self._service.pces_badge(self._target)
        except Exception:  # noqa: BLE001
            cur, badge = None, None
        if cur is not None and badge is None and [h.upper() for h in cur] != [h.upper() for h in self._pces_route]:
            default = f"{' > '.join(cur) or 'direct'} (its current route)"
        elif route_from_previous(self._previous) is not None:
            default = f"{' > '.join(route_from_previous(self._previous)) or 'direct'} (the route before PCES)"
        else:
            default = "none fixed: found on Run (one flooded request)"
        self._routes.set_label(f"PCES     {pces}\nDefault  {default}")

    def _update_buttons(self) -> None:
        idle = self._bench is None
        self._run_btn.set_sensitive(idle and self._pces_route is not None)
        self._stop_btn.set_sensitive(not idle)
        self._samples.set_sensitive(idle)
        self._gap.set_sensitive(idle)
        n, gap = int(self._samples.get_value()), float(self._gap.get_value())
        mins = RouteBench(backend=self._service, target="", pces_route=[], samples=n, gap_s=gap).minutes()
        self._run_btn.set_label(f"Run (about {max(1, round(mins))} min)" if idle else "Running…")

    # ---- the run -------------------------------------------------------------------------------
    def _on_run(self, *_a) -> None:
        if self._bench is not None or self._target is None or self._pces_route is None:
            return
        if not getattr(self._service.get_status(), "connected", False):
            self._status.set_label("Connect the radio first.")
            return
        from meshcore_console.meshcore.paths import state_dir

        def on_update(status: str, stats: dict | None) -> None:
            GLib.idle_add(self._show_update, status, stats)

        bench = RouteBench(backend=self._service, target=self._target, pces_route=list(self._pces_route),
                           samples=int(self._samples.get_value()), gap_s=float(self._gap.get_value()),
                           previous=self._previous, csv_dir=state_dir() / "pces-bench", on_update=on_update)
        self._bench = bench
        self._stats.set_label("")
        self._csv.set_label("")
        self._spinner.start()
        self._update_buttons()
        self._on_running(True)

        def work() -> None:
            from meshcore_console.meshcore.pces import RUN_LOCK

            try:
                if RUN_LOCK.locked():
                    GLib.idle_add(self._status.set_label, "Waiting for another PCES run to finish…")
                with RUN_LOCK:   # one PCES run on the air at a time
                    result = bench.run()
            except Exception as exc:  # noqa: BLE001
                logger.exception("route comparison failed")
                result = {"error": str(exc) or type(exc).__name__}
            GLib.idle_add(self._finished, result)

        threading.Thread(target=work, daemon=True, name="pces-bench").start()

    def _on_stop(self, *_a) -> None:
        if self._bench is not None:
            self._bench.stop()
            self._stop_btn.set_sensitive(False)
            self._status.set_label("Stopping…")

    def _show_update(self, status: str, stats: dict | None) -> bool:
        self._status.set_label(status)
        if stats is not None:
            self._stats.set_label(report(stats))
        b = self._bench
        if b is not None and b.default_route is not None:
            self._routes.set_label(f"PCES     {' > '.join(b.pces_route) or 'direct'}\n"
                                   f"Default  {' > '.join(b.default_route) or 'direct'} ({b.default_how})")
        if b is not None and b.csv_path is not None:
            self._csv.set_label(f"CSV: {b.csv_path}")
        return False

    def _finished(self, result: dict) -> bool:
        self._bench = None
        self._spinner.stop()
        if result.get("error"):
            self._status.set_label(result["error"])
        self._update_buttons()
        self._on_running(False)
        return False
