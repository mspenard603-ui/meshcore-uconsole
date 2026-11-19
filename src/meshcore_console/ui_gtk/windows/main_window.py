from __future__ import annotations

import logging
import os
import threading
from typing import TYPE_CHECKING, cast

import gi

if TYPE_CHECKING:
    from meshcore_console.ui_gtk.views.settings import SettingsView

logger = logging.getLogger(__name__)

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk
from gi.repository import Pango

from meshcore_console.core.services import MeshcoreService
from meshcore_console.platform.conflicts import ConflictError, ConflictReport
from meshcore_console.ui_gtk.compat import build_alert_dialog, build_toolbar_page, present_dialog
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.ui_gtk.widgets import ConflictScreen, LoadingScreen, StatusPill

# How long the header badge shows "Radio Error" before reverting to connection state.
RADIO_ERROR_BADGE_MS = 5000


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, application: Adw.Application, service: MeshcoreService) -> None:
        super().__init__(application=application)
        self._service = service
        self._event_store = UiEventStore(service)
        self._geom_debug = os.environ.get("MESHCORE_UI_GEOM_DEBUG", "0") == "1"
        self._target_width = 1280
        self._target_height = 720
        self._last_window_width = 0
        self._last_window_height = 0
        self._surface_debug_wired = False
        self._shutting_down = False
        self._radio_error_badge_id = 0
        self.set_title("Meshcore Console")
        self._apply_window_geometry()
        self.add_css_class("app-root")
        self._wire_style_manager()

        # Phase 1: show loading screen immediately
        self._loading_screen = LoadingScreen(title="MeshCore Console", status="Loading...")
        self._content_stack = Gtk.Stack.new()
        self._content_stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._content_stack.set_transition_duration(300)
        self._content_stack.add_named(self._loading_screen, "loading")
        self._content_stack.set_visible_child_name("loading")
        self.set_content(self._content_stack)

        self.connect("close-request", self._on_close_request)

        # Phase 2: build full UI on next idle tick
        GLib.idle_add(self._build_main_ui)

    # ------------------------------------------------------------------
    # Phase 2: deferred full UI construction
    # ------------------------------------------------------------------

    def _build_main_ui(self) -> bool:
        from meshcore_console.ui_gtk.layout import Layout
        from meshcore_console.ui_gtk.views.analyzer import AnalyzerView
        from meshcore_console.ui_gtk.views.map import MapView
        from meshcore_console.ui_gtk.views.messages import MessagesView
        from meshcore_console.ui_gtk.views.peers import PeersView
        from meshcore_console.ui_gtk.views.admin import AdminView
        from meshcore_console.ui_gtk.views.settings import SettingsView
        from meshcore_console.ui_gtk.views.pces import PcesView  # [pces patch]

        header_bar = self._build_header_bar()

        # Compute proportional layout from target screen width
        layout = Layout(content_width=self._target_width - 16)

        # Stack with views (no sidebar)
        self._stack = Gtk.Stack.new()
        self._stack.set_transition_type(Gtk.StackTransitionType.CROSSFADE)
        self._stack.set_hexpand(True)
        self._stack.set_vexpand(True)
        self._stack.add_named(AnalyzerView(self._service, self._event_store, layout), "analyzer")
        # [rooms patch] one PeersView per tab; "peers" stays the Repeaters page so
        # existing jumps to it keep working (contacts and rooms are routed below)
        self._stack.add_named(
            PeersView(self._service, self._event_store, layout, kind="contacts"), "contacts"
        )
        self._stack.add_named(
            PeersView(self._service, self._event_store, layout, kind="rooms"), "rooms"
        )
        # [admin-fold patch] Admin lives inside Repeaters (Status / Admin tabs)
        _repeaters = PeersView(self._service, self._event_store, layout, kind="repeaters")
        _repeaters.attach_admin(AdminView(self._service, self._event_store, layout))
        self._stack.add_named(_repeaters, "peers")
        self._stack.add_named(MessagesView(self._service, self._event_store, layout), "messages")
        self._stack.add_named(MapView(self._service, self._event_store, layout), "map")
        # [admin-fold patch] (Admin page: see Repeaters)
        self._stack.add_named(SettingsView(self._service), "settings")
        self._stack.add_named(PcesView(self._service), "pces")  # [pces patch] right-hand header button
        self._stack.set_visible_child_name("analyzer")

        # Now safe to set nav button active (after _stack exists)
        self._nav_buttons["analyzer"].set_active(True)

        content_pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content_pane.add_css_class("content-pane")
        content_pane.set_hexpand(True)
        content_pane.set_vexpand(True)
        # [fit-screen patch] pages scroll vertically instead of forcing the
        # window taller than the screen
        self._page_scroll = Gtk.ScrolledWindow()
        self._page_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._page_scroll.set_propagate_natural_height(False)
        self._page_scroll.set_hexpand(True)
        self._page_scroll.set_vexpand(True)
        self._stack.set_vhomogeneous(False)  # each page only as tall as itself needs
        self._page_scroll.set_child(self._stack)
        content_pane.append(self._page_scroll)
        self._overflow_logged: set[str] = set()
        GLib.timeout_add_seconds(5, self._check_page_overflow)

        page = build_toolbar_page(header_bar, content_pane)

        self._toast_overlay = Adw.ToastOverlay.new()
        self._toast_overlay.set_child(page)

        self._content_stack.add_named(self._toast_overlay, "main")
        self._content_stack.set_visible_child_name("main")

        self._wire_keyboard_shortcuts()
        # Wire signal-driven event flow: notify → schedule_pump → events-available
        self._service.set_event_notify(self._event_store.schedule_pump)
        self._event_store.pump()  # Drain pre-queued events (e.g. mock boot)
        self._event_cursor = 0
        self._event_store.connect("events-available", self._on_events_available)
        GLib.timeout_add_seconds(30, self._safety_net_pump)
        GLib.idle_add(self._wire_surface_debug)
        if self._geom_debug:
            GLib.timeout_add(600, self._debug_geometry_tick)
        if self._service.get_settings().autoconnect:
            GLib.idle_add(self._autoconnect)

        return False  # Don't repeat idle callback

    def _build_header_bar(self) -> Adw.HeaderBar:
        header_bar = Adw.HeaderBar.new()
        header_bar.add_css_class("app-header")

        # Navigation buttons on the left (set_active called after _stack is created)
        self._nav_buttons: dict[str, Gtk.ToggleButton] = {}
        for label, page_name in [
            ("Analyzer", "analyzer"),  # [rooms patch] Peers split into Contacts / Rooms / Repeaters
            ("Contacts", "contacts"),
            ("Channels", "messages"),
            ("Rooms", "rooms"),
            ("Repeaters", "peers"),
            ("Map", "map"),  # [admin-fold patch] Admin is a tab inside Repeaters
        ]:
            btn = Gtk.ToggleButton.new_with_label(label)
            btn.add_css_class("nav-button")
            btn.connect("toggled", self._on_nav_button_toggled, page_name)
            self._nav_buttons[page_name] = btn
            header_bar.pack_start(btn)

        # Title in center
        title_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        title = Gtk.Label(label="MeshCore Console")
        title.add_css_class("app-title")
        title.set_halign(Gtk.Align.CENTER)
        status = self._service.get_status()
        self._subtitle = Gtk.Label(label=self._subtitle_text(status.node_id))
        self._subtitle.add_css_class("app-subtitle")
        self._subtitle.set_halign(Gtk.Align.CENTER)
        self._subtitle.set_ellipsize(Pango.EllipsizeMode.END)
        self._subtitle.set_max_width_chars(36)  # [self-hash patch] room for the hash
        self._subtitle.set_single_line_mode(True)
        title_box.append(title)
        title_box.append(self._subtitle)
        header_bar.set_title_widget(title_box)

        # Right side: status badge, connect button, settings button
        status_text = "Connected" if status.connected else "Offline"
        self._status_badge = StatusPill(status_text, state="ok" if status.connected else "offline")
        self._status_badge.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [f"Connection status: {status_text}"],
        )
        header_bar.pack_end(self._status_badge)

        self._connect_button = Gtk.Button.new_with_label(
            "Disconnect" if status.connected else "Connect"
        )
        self._connect_button.connect("clicked", self._on_connect_toggle)
        header_bar.pack_end(self._connect_button)

        settings_btn = Gtk.Button.new_from_icon_name("emblem-system-symbolic")
        settings_btn.set_tooltip_text("Settings")
        settings_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Settings"])
        settings_btn.connect("clicked", self._on_settings_clicked)
        header_bar.pack_end(settings_btn)

        # Advert button with popover for route type selection
        self._advert_btn = Gtk.MenuButton.new()
        self._advert_btn.set_icon_name("network-transmit-symbolic")
        self._advert_btn.set_tooltip_text("Send Advert")
        self._advert_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Send Advert"])
        self._advert_btn.set_sensitive(status.connected)
        advert_popover = Gtk.Popover.new()
        advert_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        advert_box.set_margin_top(8)
        advert_box.set_margin_bottom(8)
        advert_box.set_margin_start(8)
        advert_box.set_margin_end(8)
        flood_btn = Gtk.Button.new_with_label("Flood Advert")
        flood_btn.connect("clicked", self._on_advert_flood, advert_popover)
        advert_box.append(flood_btn)
        direct_btn = Gtk.Button.new_with_label("Direct Advert")
        direct_btn.connect("clicked", self._on_advert_direct, advert_popover)
        advert_box.append(direct_btn)
        advert_popover.set_child(advert_box)
        self._advert_btn.set_popover(advert_popover)
        header_bar.pack_end(self._advert_btn)

        # [pces patch] PCES: best route from a Commsol PCES server, and its test
        # A toggle styled like the page buttons, pressed while the PCES page shows.
        pces_btn = Gtk.ToggleButton.new_with_label("PCES")
        pces_btn.add_css_class("nav-button")
        pces_btn.set_tooltip_text("Path Computation Element Service: get and test a best route")
        pces_btn.update_property([Gtk.AccessibleProperty.LABEL], ["PCES"])
        pces_btn.connect("toggled", self._on_pces_toggled)
        self._pces_btn = pces_btn
        header_bar.pack_end(pces_btn)

        return header_bar

    # ------------------------------------------------------------------
    # Shutdown interception
    # ------------------------------------------------------------------

    def _on_close_request(self, _window: Adw.ApplicationWindow) -> bool:
        if self._shutting_down:
            return True  # Already shutting down, suppress duplicate close

        self._shutting_down = True
        logger.info("Shutdown requested, showing shutdown screen")

        if self._radio_error_badge_id:
            GLib.source_remove(self._radio_error_badge_id)
            self._radio_error_badge_id = 0

        shutdown_screen = LoadingScreen(title="MeshCore Console", status="Shutting down...")
        self._content_stack.add_named(shutdown_screen, "shutdown")
        self._content_stack.set_visible_child_name("shutdown")

        def do_disconnect() -> None:
            try:
                self._service.disconnect()
            except Exception:  # noqa: BLE001
                logger.exception("Error during shutdown disconnect")

            def finish_shutdown() -> bool:
                app = self.get_application()
                if app is not None:
                    app.quit()
                return False

            GLib.idle_add(finish_shutdown)

        threading.Thread(target=do_disconnect, daemon=True).start()
        return True  # Suppress default close; we'll quit after disconnect

    # ------------------------------------------------------------------
    # Navigation
    # ------------------------------------------------------------------

    def _switch_to_page(self, page_name: str) -> None:
        """Switch the stack to *page_name*, skipping crossfade when a
        transition is already in-flight to avoid a GTK4 freeze-count
        underflow (``gdk_surface_thaw_updates`` assertion).
        """
        # Dismiss any active popover on the current view to avoid
        # surface freeze-count conflicts with the stack crossfade.
        focus = self.get_focus()
        if focus is not None:
            popover = focus.get_ancestor(Gtk.Popover)
            if popover is not None and popover.get_visible():
                popover.popdown()

        if (
            page_name == "settings"
        ):  # [settings-close patch] remember where Settings was opened from
            current = self._stack.get_visible_child_name()
            if current and current != "settings":
                self._before_settings = current
        self._sync_pces_button(page_name)  # [pces patch]
        if self._stack.get_transition_running():
            saved = self._stack.get_transition_type()
            self._stack.set_transition_type(Gtk.StackTransitionType.NONE)
            self._stack.set_visible_child_name(page_name)
            self._stack.set_transition_type(saved)
        else:
            self._stack.set_visible_child_name(page_name)

    def close_settings(self) -> None:  # [settings-close patch]
        self.navigate_to(getattr(self, "_before_settings", None) or "analyzer")

    def _page_for_peer(self, peer_id: str) -> str:  # [rooms patch]
        """Which tab lists this peer: Repeaters (\"peers\"), Rooms or Contacts."""
        peer = next((p for p in self._service.list_peers() if p.peer_id == peer_id), None)
        if peer is None or peer.is_repeater:
            return "peers"
        return "rooms" if getattr(peer, "node_type", None) == 3 else "contacts"

    def navigate_to(self, page_name: str, then: object = None) -> None:
        """Navigate to *page_name* and optionally call *then* on the target view.

        *then* should be a ``(method_name, arg)`` tuple — e.g.
        ``("select_peer", peer_id)`` — or ``None`` to just switch pages.
        """
        if page_name == "peers" and then is not None and then[0] == "select_peer":  # [rooms patch]
            page_name = self._page_for_peer(then[1])
        # Update the nav buttons first. Deactivating the last active button
        # makes _on_nav_button_toggled switch it back on, which switches the
        # page with it, so a page change before this one gets undone (#85).
        if page_name == "settings":
            for btn in self._nav_buttons.values():
                btn.set_active(False)
        elif page_name in self._nav_buttons:
            for name, btn in self._nav_buttons.items():
                btn.set_active(name == page_name)
        self._switch_to_page(page_name)
        self._focus_current_view()
        # Call target method if requested
        if then is not None:
            method_name, arg = then
            view = self._stack.get_child_by_name(page_name)
            if view is not None:
                fn = getattr(view, method_name, None)
                if fn is not None:
                    fn(arg)

    def _on_nav_button_toggled(self, button: Gtk.ToggleButton, page_name: str) -> None:
        logger.debug("UI: nav button toggled page=%s active=%s", page_name, button.get_active())
        if button.get_active():
            # Deactivate other nav buttons
            for name, btn in self._nav_buttons.items():
                if name != page_name:
                    btn.set_active(False)
            self._switch_to_page(page_name)
            self._focus_current_view()
        elif all(not btn.get_active() for btn in self._nav_buttons.values()) and (
            self._stack.get_visible_child_name() in self._nav_buttons
        ):
            # Don't allow all buttons to be deactivated while one of their pages shows
            # (Settings and PCES have none of them pressed).
            button.set_active(True)

    def _on_settings_clicked(self, _button: Gtk.Button) -> None:
        logger.debug("UI: settings button clicked")
        # Switch first, then deactivate all nav buttons (none is pressed on Settings)
        self._switch_to_page("settings")
        for btn in self._nav_buttons.values():
            btn.set_active(False)
        self._focus_current_view()

    def _on_pces_toggled(self, button: Gtk.ToggleButton) -> None:  # [pces patch]
        if getattr(self, "_pces_syncing", False):
            return
        if not button.get_active():
            # Clicking it again while on the PCES page: stay there, pressed.
            if self._stack.get_visible_child_name() == "pces":
                self._sync_pces_button("pces")
            return
        self._switch_to_page("pces")
        for btn in self._nav_buttons.values():   # after the switch: none is pressed on PCES
            btn.set_active(False)
        self._focus_current_view()

    def _sync_pces_button(self, page_name: str) -> None:
        """Pressed exactly while the PCES page shows (set without re-entering its handler)."""
        btn = getattr(self, "_pces_btn", None)
        if btn is None or btn.get_active() == (page_name == "pces"):
            return
        self._pces_syncing = True
        try:
            btn.set_active(page_name == "pces")
        finally:
            self._pces_syncing = False

    def _on_advert_flood(self, _button: Gtk.Button, popover: Gtk.Popover) -> None:
        logger.debug("UI: flood advert button clicked")
        popover.popdown()
        self._send_advert(route_type="flood")

    def _on_advert_direct(self, _button: Gtk.Button, popover: Gtk.Popover) -> None:
        logger.debug("UI: direct advert button clicked")
        popover.popdown()
        self._send_advert(route_type="direct")

    def _send_advert(self, route_type: str) -> None:
        def do_send() -> None:
            error: str | None = None
            try:
                self._service.send_advert(route_type=route_type)
            except Exception as exc:  # noqa: BLE001
                error = str(exc) or type(exc).__name__

            def on_done() -> bool:
                if error:
                    logger.error("Advert failed: %s", error)
                    logger.debug("UI: toast 'Advert failed: %s'", error)
                    self._toast_overlay.add_toast(Adw.Toast.new(f"Advert failed: {error}"))
                else:
                    logger.debug("UI: toast 'Sent %s advert'", route_type)
                    self._toast_overlay.add_toast(Adw.Toast.new(f"Sent {route_type} advert"))
                return False

            GLib.idle_add(on_done)

        threading.Thread(target=do_send, daemon=True).start()

    # ------------------------------------------------------------------
    # Style / geometry
    # ------------------------------------------------------------------

    def _wire_style_manager(self) -> None:
        manager = Adw.StyleManager.get_default()
        manager.set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self._sync_theme_class()

    def _sync_theme_class(self) -> None:
        self.remove_css_class("mc-light")
        self.remove_css_class("mc-dark")
        self.add_css_class("mc-dark")

    def _apply_window_geometry(self) -> None:
        width = 1280
        height = 720
        display = Gdk.Display.get_default()
        if display is not None:
            monitors = display.get_monitors()
            if monitors.get_n_items() > 0:
                monitor = monitors.get_item(0)
                if monitor is not None:
                    geometry = monitor.get_geometry()
                    screen_w, screen_h = geometry.width, geometry.height
                    logger.debug("MainWindow: screen geometry %dx%d", screen_w, screen_h)
                    # On small screens (like uconsole 1280x720), maximize to fit.
                    # Cap at 1280x720 — some compositors report a larger logical
                    # geometry than the physical display which causes overflow.
                    if screen_h <= 720:
                        self._target_width = min(screen_w, 1280)
                        self._target_height = min(screen_h, 720)
                        self.set_default_size(self._target_width, self._target_height)
                        self.maximize()
                        return
                    width = min(width, screen_w)
                    height = min(height, screen_h - 100)  # Reserve for panels
        self._target_width = width
        self._target_height = height
        self.set_default_size(width, height)
        self.set_resizable(True)

    def _wire_surface_debug(self) -> bool:
        if not self._geom_debug:
            return False
        if self._surface_debug_wired:
            return False
        native = self.get_native()
        if native is None:
            return True
        surface = native.get_surface()
        if surface is None:
            return True

        def on_layout(s: Gdk.Surface, width: int, height: int) -> None:
            print(
                f"[ui-geom] surface-layout width={width} height={height} "
                f"surface_now={s.get_width()}x{s.get_height()} "
                f"window_now={self.get_width()}x{self.get_height()}"
            )

        surface.connect("layout", on_layout)
        if isinstance(surface, Gdk.Toplevel):
            toplevel: Gdk.Toplevel = surface

            def on_state_change(obj: object, _pspec: object) -> None:
                try:
                    state = toplevel.get_state()
                    print(f"[ui-geom] toplevel-state changed state={int(state)}")
                except Exception as exc:  # noqa: BLE001
                    print(f"[ui-geom] toplevel-state logging error: {exc}")

            surface.connect("notify::state", on_state_change)

        self._surface_debug_wired = True
        print("[ui-geom] surface debug wired")
        return False

    def _check_page_overflow(self) -> bool:  # [fit-screen patch]
        """Log (once per page and size) which widgets make a page taller than the window."""
        try:
            avail = self._page_scroll.get_height()
            page = self._stack.get_visible_child()
            name = self._stack.get_visible_child_name() or "?"
            if page is None or avail <= 0:
                return True
            width = max(1, self._page_scroll.get_width())
            need = page.measure(Gtk.Orientation.VERTICAL, width)[0]
            if need <= avail:
                return True
            key = f"{name}:{need}"
            if key in self._overflow_logged:
                return True
            self._overflow_logged.add(key)
            chain = []
            w = page
            for _depth in range(14):
                kids = []
                c = w.get_first_child()
                while c is not None:
                    if c.get_visible():
                        kids.append((c.measure(Gtk.Orientation.VERTICAL, -1)[0], c))
                    c = c.get_next_sibling()
                if not kids:
                    break
                h, w = max(kids, key=lambda k: k[0])
                css = ".".join(w.get_css_classes()[:3])
                text = w.get_label() if isinstance(w, (Gtk.Label, Gtk.Button)) else ""
                chain.append(
                    f"{type(w).__name__}{('.' + css) if css else ''}"
                    f"{(' ' + repr(str(text)[:30])) if text else ''}={h}"
                )
            logger.warning(
                "[ui-overflow] %s page needs %d px, window gives %d px (scrolls). "
                "Tallest chain: %s",
                name,
                need,
                avail,
                " > ".join(chain),
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("overflow check failed: %s", exc)
        return True

    def _debug_geometry_tick(self) -> bool:
        try:
            win_w = self.get_width()
            win_h = self.get_height()
            visible = self._stack.get_visible_child_name()
            print(f"[ui-geom] window={win_w}x{win_h} visible={visible}")
            print(f"[ui-geom] stack={self._stack.get_width()}x{self._stack.get_height()}")
            for name in ("analyzer", "peers", "messages", "map", "admin", "settings"):
                child = self._stack.get_child_by_name(name)
                if child is not None:
                    min_w, nat_w, _min_b, _nat_b = child.measure(Gtk.Orientation.HORIZONTAL, -1)
                    print(f"[ui-geom] {name} pref={min_w}/{nat_w}")
            if win_w != self._last_window_width or win_h != self._last_window_height:
                self._debug_display_state("window-size-changed")
                self._last_window_width = win_w
                self._last_window_height = win_h
        except Exception as exc:  # noqa: BLE001
            print(f"[ui-geom] logging error: {exc}")
        return True

    def _debug_display_state(self, reason: str) -> None:
        display = Gdk.Display.get_default()
        if display is None:
            print(f"[ui-geom] display-state({reason}) no display")
            return
        print(f"[ui-geom] display-state({reason}) name={display.get_name()}")
        monitors = display.get_monitors()
        n = monitors.get_n_items()
        print(f"[ui-geom] display-state({reason}) monitors={n}")
        for i in range(n):
            monitor = monitors.get_item(i)
            if monitor is None:
                continue
            geometry = monitor.get_geometry()
            print(
                f"[ui-geom] monitor[{i}] geom={geometry.width}x{geometry.height}+{geometry.x}+{geometry.y} "
                f"scale={monitor.get_scale_factor()} scale_f={monitor.get_scale()}"
            )
        native = self.get_native()
        if native is None:
            print(f"[ui-geom] display-state({reason}) no native")
            return
        surface = native.get_surface()
        if surface is None:
            print(f"[ui-geom] display-state({reason}) no surface")
            return
        print(
            f"[ui-geom] surface={surface.get_width()}x{surface.get_height()} "
            f"scale={surface.get_scale_factor()} scale_f={surface.get_scale()}"
        )

    # ------------------------------------------------------------------
    # Connection
    # ------------------------------------------------------------------

    def _autoconnect(self) -> bool:
        """Attempt to connect to the radio automatically on startup."""
        logger.info("Autoconnect enabled, connecting...")
        self._connect_button.set_sensitive(False)
        self._connect_button.set_label("Connecting...")

        def do_connect() -> None:
            error: str | None = None
            conflict_report: ConflictReport | None = None
            try:
                self._service.connect()
            except ConflictError as exc:
                conflict_report = exc.report
                error = str(exc)
            except Exception as exc:  # noqa: BLE001
                error = str(exc)
            GLib.idle_add(self._finish_connect_toggle, False, error, conflict_report)

        threading.Thread(target=do_connect, daemon=True).start()
        return False  # Don't repeat idle callback

    def _on_connect_toggle(self, _button: Gtk.Button) -> None:
        # Use button label to determine action (avoids state sync issues)
        current_label = self._connect_button.get_label()
        is_disconnect = current_label == "Disconnect"
        logger.debug(
            "UI: connect toggle clicked, action=%s", "disconnect" if is_disconnect else "connect"
        )

        # Disable button and show pending state
        self._connect_button.set_sensitive(False)
        self._connect_button.set_label("Disconnecting..." if is_disconnect else "Connecting...")

        def do_toggle() -> None:
            error: str | None = None
            conflict_report: ConflictReport | None = None
            try:
                if is_disconnect:
                    self._service.disconnect()
                else:
                    self._service.connect()
            except ConflictError as exc:
                conflict_report = exc.report
                error = str(exc)
            except Exception as exc:  # noqa: BLE001
                error = str(exc)

            # Schedule UI update on main thread
            GLib.idle_add(self._finish_connect_toggle, is_disconnect, error, conflict_report)

        threading.Thread(target=do_toggle, daemon=True).start()

    def _finish_connect_toggle(
        self,
        was_disconnect: bool,
        error: str | None,
        conflict_report: ConflictReport | None = None,
    ) -> bool:
        self._connect_button.set_sensitive(True)
        if conflict_report is not None:
            self._show_conflict_screen(conflict_report)
        elif error:
            logger.error("Connection error: %s", error)
            logger.debug("UI: toast 'Connection error: %s'", error)
            self._toast_overlay.add_toast(Adw.Toast.new(f"Connection error: {error}"))
        else:
            msg = "Disconnected" if was_disconnect else "Connected"
            logger.debug("UI: toast '%s'", msg)
            self._toast_overlay.add_toast(Adw.Toast.new(msg))
        self._refresh_connection_state()
        return False  # Don't repeat

    # ------------------------------------------------------------------
    # Conflict screen
    # ------------------------------------------------------------------

    def _show_conflict_screen(self, report: ConflictReport) -> None:
        """Display the conflict screen over the main UI."""
        logger.warning("Showing conflict screen: %d conflict(s)", len(report.conflicts))

        # Remove previous conflict screen if any
        existing = self._content_stack.get_child_by_name("conflict")
        if existing is not None:
            self._content_stack.remove(existing)

        screen = ConflictScreen(
            report,
            on_retry=self._on_conflict_retry,
            on_stop_service=self._on_conflict_stop_service,
            on_settings=self._on_conflict_settings,
        )
        self._content_stack.add_named(screen, "conflict")
        self._content_stack.set_visible_child_name("conflict")

        # Show service stop dialog if not suppressed
        settings = self._service.get_settings()
        if report.has_service_conflict and not settings.suppress_service_dialog:
            self._show_service_conflict_dialog(report)

    def _on_conflict_settings(self) -> None:
        """Open the settings screen from the conflict screen.

        ``navigate_to`` switches the inner page stack only. The conflict
        screen sits in the outer content stack, so this must leave that stack
        as well or the button looks dead (#85).
        """
        self._content_stack.set_visible_child_name("main")
        self.navigate_to("settings")

    def _on_conflict_retry(self) -> None:
        """Retry connection from the conflict screen."""
        # Switch back to main UI and trigger connect
        self._content_stack.set_visible_child_name("main")
        self._on_connect_toggle(self._connect_button)

    def _on_conflict_stop_service(self, service_name: str) -> None:
        """Stop a conflicting service via pkexec."""
        logger.info("Attempting to stop service: %s", service_name)

        def do_stop() -> None:
            import subprocess

            error: str | None = None
            try:
                result = subprocess.run(
                    ["pkexec", "systemctl", "stop", service_name],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode != 0:
                    error = result.stderr.strip() or f"pkexec exited with code {result.returncode}"
            except FileNotFoundError:
                error = "pkexec not found — run manually: sudo systemctl stop " + service_name
            except subprocess.TimeoutExpired:
                error = "Timed out waiting for authentication"
            except Exception as exc:  # noqa: BLE001
                error = str(exc)

            def on_done() -> bool:
                if error:
                    logger.error("Failed to stop %s: %s", service_name, error)
                    self._toast_overlay.add_toast(
                        Adw.Toast.new(f"Could not stop {service_name}: {error}")
                    )
                else:
                    logger.info("Stopped %s, retrying connection", service_name)
                    self._toast_overlay.add_toast(Adw.Toast.new(f"Stopped {service_name}"))
                    # Auto-retry after a brief delay
                    GLib.timeout_add(1000, self._delayed_retry)
                return False

            GLib.idle_add(on_done)

        threading.Thread(target=do_stop, daemon=True).start()

    def _delayed_retry(self) -> bool:
        """Auto-retry connection after stopping a conflicting service."""
        self._content_stack.set_visible_child_name("main")
        self._on_connect_toggle(self._connect_button)
        return False  # Don't repeat

    def _show_service_conflict_dialog(self, report: ConflictReport) -> None:
        """Show an alert dialog offering to stop the conflicting service."""
        service_names = report.service_names
        if not service_names:
            return
        svc = service_names[0]

        dialog = build_alert_dialog(
            self,
            f"{svc} is running",
            (
                f"The {svc} service is using the radio hardware. "
                f"Would you like to stop it so MeshCore can connect?"
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("stop", "Stop Service")
        dialog.add_response("suppress", "Don't Ask Again")
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("stop")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_service_dialog_response, svc)
        present_dialog(dialog, self)

    def _on_service_dialog_response(
        self, dialog: Adw.AlertDialog, response: str, service_name: str
    ) -> None:
        if response == "stop":
            self._on_conflict_stop_service(service_name)
        elif response == "suppress":
            settings = self._service.get_settings()
            settings.suppress_service_dialog = True
            self._service.update_settings(settings)

    def _set_status_badge(self, text: str, state: str) -> None:
        self._status_badge.set_text(text)
        self._status_badge.set_state(state)
        self._status_badge.update_property(
            [Gtk.AccessibleProperty.LABEL],
            [f"Connection status: {text}"],
        )

    def _flash_radio_error(self) -> None:
        """Show a transient error badge, then revert to the connection state.

        Radio errors can arrive continuously (e.g. CRC noise), so the badge must
        not latch — otherwise it permanently hides Connected/Offline.
        """
        self._set_status_badge("Radio Error", "warn")
        if self._radio_error_badge_id:
            GLib.source_remove(self._radio_error_badge_id)
        self._radio_error_badge_id = GLib.timeout_add(
            RADIO_ERROR_BADGE_MS, self._clear_radio_error_badge
        )

    def _clear_radio_error_badge(self) -> bool:
        self._radio_error_badge_id = 0
        status = self._service.get_status()
        self._set_status_badge(
            "Connected" if status.connected else "Offline",
            "ok" if status.connected else "offline",
        )
        return GLib.SOURCE_REMOVE

    def _refresh_connection_state(self) -> None:
        if self._radio_error_badge_id:
            GLib.source_remove(self._radio_error_badge_id)
            self._radio_error_badge_id = 0
        status = self._service.get_status()
        self._set_status_badge(
            "Connected" if status.connected else "Offline",
            "ok" if status.connected else "offline",
        )
        self._connect_button.set_label("Disconnect" if status.connected else "Connect")
        self._advert_btn.set_sensitive(status.connected)
        self._subtitle.set_text(self._subtitle_text(status.node_id))
        # Refresh the settings public key (only available after connect)
        settings_widget = self._stack.get_child_by_name("settings")
        if settings_widget is not None:
            settings_view = cast("SettingsView", settings_widget)
            settings_view.refresh_public_key()

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def _on_events_available(self, _store: object) -> None:
        """Handle events-available signal from UiEventStore."""
        self._event_cursor, events = self._event_store.since(self._event_cursor, limit=200)
        for event in events:
            etype = event.get("type", "")
            if etype == "settings_updated":
                self._refresh_connection_state()
            elif etype in ("session_connected", "session_disconnected"):
                self._refresh_connection_state()
            elif etype == "radio_error":
                msg = (event.get("data") or {}).get("message", "Unknown radio error")
                if self._service.get_settings().show_radio_error_toasts:
                    self._toast_overlay.add_toast(Adw.Toast.new(msg))
                self._flash_radio_error()
        self._service.flush_stores()

    def _safety_net_pump(self) -> bool:
        """Low-frequency backup flush + pump in case notify was missed."""
        self._service.flush_stores()
        self._event_store.pump()
        return True

    # ------------------------------------------------------------------
    # Keyboard shortcuts
    # ------------------------------------------------------------------

    def _wire_keyboard_shortcuts(self) -> None:
        controller = Gtk.EventControllerKey.new()
        controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(controller)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        state: Gdk.ModifierType,
    ) -> bool:
        # Escape: close active detail panel in the current view
        if keyval == Gdk.KEY_Escape:
            view = self._stack.get_visible_child()
            close_fn = getattr(view, "close_active_detail", None)
            if close_fn is not None and close_fn():
                return True
            return False

        if not (state & Gdk.ModifierType.CONTROL_MASK):
            return False

        if keyval in (Gdk.KEY_f, Gdk.KEY_F):  # [peer-search patch] Ctrl+F: the view's search
            view = self._stack.get_visible_child()
            search_fn = getattr(view, "start_search", None)
            return bool(search_fn is not None and search_fn())

        mapping = {
            Gdk.KEY_1: "analyzer",  # [rooms patch] same order as the tabs
            Gdk.KEY_2: "contacts",
            Gdk.KEY_3: "messages",
            Gdk.KEY_4: "rooms",
            Gdk.KEY_5: "peers",
            Gdk.KEY_6: "map",
            Gdk.KEY_7: "settings",  # [admin-fold patch]
        }
        page = mapping.get(keyval)
        if page is None:
            return False

        logger.debug("UI: keyboard shortcut Ctrl+%s → %s", keyval - Gdk.KEY_0, page)
        self._switch_to_page(page)
        # Update nav button states
        if page == "settings":
            for btn in self._nav_buttons.values():
                btn.set_active(False)
        elif page in self._nav_buttons:
            for name, btn in self._nav_buttons.items():
                btn.set_active(name == page)
        self._focus_current_view()
        return True

    def _focus_current_view(self) -> None:
        """Move focus to the default widget in the current view after transition."""

        def do_focus() -> bool:
            view = self._stack.get_visible_child()
            focus_fn = getattr(view, "get_default_focus", None)
            if focus_fn is not None:
                target = focus_fn()
                if target is not None:
                    target.grab_focus()
            return False  # GLib.SOURCE_REMOVE

        GLib.idle_add(do_focus)

    def _subtitle_text(self, node_id: str) -> str:
        """'Node: mikes603 · 593A': name plus this node's path hash at the width
        set by path_hash_mode (0 = 1 byte, 1 = 2, 2 = 3). [self-hash patch]"""
        text = node_id or "Node: unknown"  # [rooms patch] shorter: 7 tabs share the header
        try:
            key = (self._service.get_self_public_key() or "").upper()
        except Exception:  # noqa: BLE001
            key = ""
        if not key:
            if hasattr(self, "_subtitle"):
                self._subtitle.set_tooltip_text(None)
            return text
        try:
            mode = int(getattr(self._service.get_settings(), "path_hash_mode", 0) or 0)
        except Exception:  # noqa: BLE001
            mode = 0
        width = min(max(mode, 0), 2) + 1
        tip = (
            f"Your path hash: {key[: width * 2]} ({width}-byte, path hash mode {mode}). "
            f"1-byte: {key[:2]}  2-byte: {key[:4]}  3-byte: {key[:6]}\nPublic key: {key}"
        )
        if hasattr(self, "_subtitle"):
            self._subtitle.set_tooltip_text(tip)
        else:
            GLib.idle_add(lambda: self._subtitle.set_tooltip_text(tip) and False)
        return f"{text} \u00b7 {key[: width * 2]}"
