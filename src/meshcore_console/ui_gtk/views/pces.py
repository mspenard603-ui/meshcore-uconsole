"""PCES page: get a best route for a contact from a Commsol PCES server and test it. [pces patch]

The four steps (meshcore.pces.PcesRun) run in a worker thread; each step's state and detail are
shown as they come. Nothing transmits before Start; a route is only installed after its TRACE
came back, and a failed real test puts the previous route back.
"""

from __future__ import annotations

import logging
import threading

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import GLib, Gtk, Pango

from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.pces import STEPS, PcesRun

logger = logging.getLogger(__name__)

STATE_MARK = {"waiting": "·", "running": "…", "done": "✓", "failed": "✗", "skipped": "–"}
KIND = {2: "repeater", 3: "room", 1: "companion", 4: "sensor"}


class PcesView(Gtk.Box):
    def __init__(self, service: MeshcoreService) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self._service = service
        self._run: PcesRun | None = None
        self._targets: list[str] = []
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(12)

        banner = Gtk.Label(label="Path Computation Element Service", xalign=0)
        banner.add_css_class("section-title")
        self.append(banner)
        intro = Gtk.Label(
            label="Asks a Commsol room server advertising PCES for the best route to a contact, "
            "by its measured link metric, then tests it: a TRACE along the route and back, and one "
            "real request over it. Steps 2 to 4 transmit; nothing is sent before Start.",
            xalign=0, wrap=True,
        )
        intro.add_css_class("dim-label")
        self.append(intro)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.append(Gtk.Label(label="Contact"))
        self._target = Gtk.DropDown.new_from_strings([])
        self._target.set_hexpand(True)
        row.append(self._target)
        reload_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
        reload_btn.set_tooltip_text("Reload the contact list")
        reload_btn.connect("clicked", lambda *_: self._load_targets())
        row.append(reload_btn)
        self._start = Gtk.Button.new_with_label("Start")
        self._start.add_css_class("suggested-action")
        self._start.connect("clicked", self._on_start)
        row.append(self._start)
        self._stop = Gtk.Button.new_with_label("Stop")
        self._stop.set_sensitive(False)
        self._stop.set_tooltip_text("Stop after the step that is running")
        self._stop.connect("clicked", self._on_stop)
        row.append(self._stop)
        self.append(row)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("panel-card")
        self._rows: dict[str, tuple[Gtk.Label, Gtk.Label]] = {}
        for step_id, title in STEPS:
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            mark = Gtk.Label(label=STATE_MARK["waiting"], xalign=0.5)
            mark.set_size_request(18, -1)
            name = Gtk.Label(label=title, xalign=0)
            name.set_size_request(150, -1)
            detail = Gtk.Label(label="", xalign=0, wrap=True, selectable=True)
            detail.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            detail.set_hexpand(True)
            detail.add_css_class("dim-label")
            for w in (mark, name, detail):
                line.append(w)
            card.append(line)
            self._rows[step_id] = (mark, detail)
        self.append(card)

        self._restore = Gtk.Button.new_with_label("Restore the previous route")
        self._restore.set_visible(False)
        self._restore.set_halign(Gtk.Align.START)
        self._restore.connect("clicked", self._on_restore)
        self.append(self._restore)

        self._note = Gtk.Label(label="", xalign=0, wrap=True)
        self._note.add_css_class("dim-label")
        self.append(self._note)

        self.connect("map", lambda *_: self._load_targets())

    # ------------------------------------------------------------------
    def _load_targets(self) -> None:
        if self._run is not None:
            return
        peers = [p for p in self._service.list_peers() if getattr(p, "public_key", None)]
        peers.sort(key=lambda p: (0 if getattr(p, "is_favorite", False) else 1, p.display_name.lower()))
        current = self._selected()
        self._targets = [p.display_name for p in peers]
        labels = [f"{p.display_name}  ({KIND.get(getattr(p, 'node_type', None) or (2 if p.is_repeater else 1), 'node')}, "
                  f"{p.public_key[:4].upper()})" for p in peers]
        self._target.set_model(Gtk.StringList.new(labels))
        if current in self._targets:
            self._target.set_selected(self._targets.index(current))
        available = hasattr(self._service, "pces_first_hops")
        self._start.set_sensitive(available and bool(self._targets))
        if not available:
            self._note.set_label("PCES needs the radio (not available in this mode).")

    def _selected(self) -> str | None:
        i = self._target.get_selected()
        return self._targets[i] if 0 <= i < len(self._targets) else None

    def _on_start(self, *_a) -> None:
        target = self._selected()
        if not target:
            return
        if not getattr(self._service.get_status(), "connected", False):
            self._note.set_label("Connect the radio first.")
            return
        self._restore.set_visible(False)
        self._note.set_label("")
        self._start.set_sensitive(False)
        self._stop.set_sensitive(True)

        def on_step(step: str, state: str, detail: str) -> None:
            GLib.idle_add(self._show_step, step, state, detail)

        self._run = PcesRun(backend=self._service, target=target, on_step=on_step)  # type: ignore[arg-type]
        run = self._run

        def work() -> None:
            try:
                result = run.run()
            except Exception as exc:  # noqa: BLE001
                logger.exception("PCES run failed")
                result = {"error": str(exc) or type(exc).__name__}
            GLib.idle_add(self._finished, target, result)

        threading.Thread(target=work, daemon=True, name="pces-run").start()

    def _on_stop(self, *_a) -> None:
        if self._run is not None:
            self._run.stop()
            self._stop.set_sensitive(False)
            self._note.set_label("Stopping after the step that is running…")

    def _show_step(self, step: str, state: str, detail: str) -> bool:
        mark, label = self._rows[step]
        mark.set_label(STATE_MARK.get(state, "?"))
        for st in STATE_MARK:
            mark.remove_css_class(f"pces-{st}")
        mark.add_css_class(f"pces-{state}")
        if state == "waiting":
            label.set_label("")
        elif detail or state != "running":
            label.set_label(detail)
        return False

    def _finished(self, target: str, result: dict) -> bool:
        self._run = None
        self._start.set_sensitive(True)
        self._stop.set_sensitive(False)
        if result.get("error"):
            self._note.set_label(f"Stopped by an error: {result['error']}")
        elif result.get("installed"):
            self._note.set_label(f"{target} now routes over the PCES route.")
            self._restore.set_visible(True)
            self._restore_for = (target, result.get("previous"))
        return False

    def _on_restore(self, *_a) -> None:
        target, previous = getattr(self, "_restore_for", (None, None))
        if target and hasattr(self._service, "pces_restore_route"):
            self._service.pces_restore_route(target, previous)
            self._note.set_label(f"{target}: previous route restored.")
            self._restore.set_visible(False)
