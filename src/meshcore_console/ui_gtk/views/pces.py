"""PCES page: get a best route for a contact from a Commsol PCES server and test it. [pces patch]

The four steps (meshcore.pces.PcesRun) run in a worker thread; each step's state and detail are
shown as they come. Nothing transmits before Start; a route is only installed after its TRACE
came back, and a failed real test puts the previous route back.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import UTC, datetime

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gdk, GLib, Gtk, Pango

from meshcore_console.core.services import MeshcoreService
from meshcore_console.meshcore.pces import STEPS, PcesRun

logger = logging.getLogger(__name__)

STATE_MARK = {"waiting": "·", "running": "…", "done": "✓", "failed": "✗", "skipped": "–"}
KIND = {2: "repeater", 3: "room", 1: "companion", 4: "sensor"}


def seek_index(names: list[str], current: int, typed: str) -> tuple[int | None, str]:
    """Type-to-seek: the next name (after *current*, wrapping) starting with *typed*.
    The same letter typed again moves to the next match instead of growing the prefix; a
    longer prefix may keep the current item. -> (index or None, the prefix to keep)."""
    typed = typed.lower()
    if len(typed) > 1 and typed == typed[0] * len(typed):
        typed = typed[0]
    start = max(current, 0) if len(typed) > 1 else current + 1
    order = list(range(start, len(names))) + list(range(0, min(start, len(names))))
    return next((i for i in order if names[i].lower().startswith(typed)), None), typed


HELP = [
    ("", "Asks a Commsol station (room server or repeater) advertising PCES for the best route to a "
         "contact, by its measured link metric, and installs it as that contact's route. Steps 2 and 3 "
         "transmit, and 4b may; nothing is sent before Start."),
    # What PCES is and how it scores links (Commsol's own explanation, adapted).
    ("Path Computation Element Service", "PCES follows the IETF's Path Computation Element architecture, "
         "RFC 4655: a service that computes paths on request from a database of link metrics.\n\n"
         "PCES collects TRACE packets and other data to compute link metrics, and gives them to PCES "
         "clients as Best Path responses. MeshCore links carry no metric (score) on their paths, MeshCore "
         "routes from the sender, and repeaters keep no routing tables. PCES adds its own metric "
         "(0–100), from the SNR measured at the receiving end of each link, per direction. Below, "
         "\"the PCES station\" means the MeshCore station that hosts PCES."),
    ("Data collection", "1. Overheard TRACE packets: as a trace travels, each hop appends the SNR it "
         "received the trace at before sending it on.\n"
         "2. Initiated traces: traces the PCES station sent rather than overheard. Their first leg (PCES "
         "station → first hop) counts too; an overheard trace's first leg can't, because the trace "
         "doesn't say who sent it. A link counts at most once an hour per traced route, overheard or "
         "initiated, so frequent self-initiated traces can't inflate it.\n"
         "3. Direct receptions: every packet the PCES station hears straight from a neighbouring repeater "
         "measures that link (neighbour → PCES station). Commsol keeps a running SNR average per "
         "neighbour; since one average stands for many receptions, it counts as up to 10 samples.\n"
         "4. Neighbour tables: rows of fetched repeater neighbour tables (neighbour → that repeater), "
         "one measurement per row."),
    ("Link metric, per direction", "1. Weight each measurement by age: w = 0.5^(age / 2 days). The "
         "weighted mean avg and standard deviation σ follow recent readings; w_n = Σw is the weighted "
         "count.\n"
         "2. Margin over the decode limit: margin = avg − σ − limit, with limit = −2.5 × (SF − 4), the SNR "
         "below which LoRa can't decode at that spreading factor. At SF7, limit = −2.5 × (7 − 4) = "
         "−7.5 dB. The station reports its SF and decode limit in INFO (step 2).\n"
         "3. Quality: q = clip(margin / 15, 0, 1). 15 dB of margin or more gets full marks.\n"
         "4. Confidence: c = w_n / (w_n + 3). 3 fresh measurements give half marks, and the score fades "
         "while nobody measures the link.\n"
         "5. metric = round(100 × q × c)\n\n"
         "A link's weaker direction is its overall score (what Commsol's map and Links table show). A "
         "Best Path is different: each leg is scored in the direction the path goes, A → B, not by the "
         "link's weaker score. A link with no measurement for 2 days is marked stale."),
    ("Best Path", "1. The Best Path is the one whose weakest leg scores highest: a path is only as good "
         "as its worst hop.\n"
         "2. If more than one path has the best score (e.g. two paths that both score 100), the one with "
         "the fewest hops wins. A path has at most 8 hops.\n"
         "3. A direction measured only the other way stands in for the missing one (links aren't always "
         "symmetric).\n"
         "4. The PCES station is only ever an end of a path, never a relay in the middle: whether it "
         "repeats depends on its mode, so no path relies on it.\n\n"
         "It is the same calculation as the room command /metric A B. Window: 7 days."),
    ("Worked example: Hilltop ↔ Ridge", "Hilltop → Ridge (Ridge hears Hilltop), last 3 h 0 min ago\n"
         "  margin = 6.50 − 2.00 − (−7.5) = 12.00 dB\n"
         "  q = 0.800   c = 12.4 / (12.4 + 3) = 0.805\n"
         "  metric = round(100 × 0.800 × 0.805) = 64\n"
         "  18 samples (overheard traces 15, heard directly 3), range 2.3…10.5 dB\n"
         "Ridge → Hilltop (Hilltop hears Ridge), last 3 h 0 min ago\n"
         "  margin = 1.75 − 2.75 − (−7.5) = 6.50 dB\n"
         "  q = 0.433   c = 5.1 / (5.1 + 3) = 0.630\n"
         "  metric = round(100 × 0.433 × 0.630) = 27\n"
         "  7 samples (overheard traces 7), range −3.5…5.0 dB\n"
         "Link metric = weaker direction = 27\n\n"
         "Made-up repeaters and measurements, at SF7 (decode limit −7.5 dB). A real link's calculation "
         "is in Commsol: pick its row on the Links tab, or click a Score box on the map."),
    ("PCES servers heard", "Stations whose advert carries Commsol's marker with the PCES bit, kept "
         "across restarts. Clear forgets them; a server shows again on its next PCES advert."),
    ("1. First hop R", "Repeaters this radio hears directly, best SNR first, plus the contact's current "
         "first hop. PCES computes the route from R, so several are kept to try."),
    ("2. PCES server", "A login to the PCES station (it answers logged-in clients only), then INFO: "
         "how many links it has measured, how fresh its data is, and the decode limit for its SF."),
    ("3. Route from PCES", "PATH from R to the contact (a companion never relays, so to its last relay). "
         "Shows the hops, the metric and the weakest leg's SNR. Hover a hash for the station's name."),
    ("4a. PCES data check", "Sends nothing. The route is installed only if its weakest leg is at least "
         "3 dB above the decode limit and PCES's newest measurement is at most an hour old."),
    ("4b. Install + test", "Installs the route (the previous one is kept for Restore), then teaches the "
         "contact the way back: one PATH packet sent along the route, carrying its reverse (for A > B > C, "
         "\"to reach me, use C > B > A\"), so its replies come back over the PCES route too. A repeater or "
         "room only takes it from a logged-in client, so a guest login (or the saved password) goes first, "
         "along the new route. It keeps that way back until it learns another (a flood, or the route "
         "breaking). It assumes the reverse direction works too, which PCES backs: it scores each link by "
         "its weaker direction. Then it tests the route only "
         "if a test is free: a login with a saved password, or to a repeater that took a guest login "
         "before; a guest login to a room; a DM with its ACK to a companion. These go out along the "
         "route and come back along the way back just taught. With no free test the route is "
         "kept unverified; a bad route repairs itself after two unanswered requests. Only a companion's "
         "unanswered DM puts the previous route back."),
    ("Trace (by hand)", "Trace route sends a TRACE out along the route and back on the exact path, "
         "measuring every leg both ways. It is a diagnostic, not a test the route has to pass: with no "
         "flood to fall back on, one lost relay anywhere fails it. Find break, after a failed trace, "
         "traces shorter parts of the route to find the leg that doesn't come back."),
    ("Auto", "When ticked, PCES is asked on its own when a contact's route fails (two unanswered "
         "requests clear it), when a repeater or contact is made a favourite, and when a PCES server's "
         "advert is heard (the Best Path to that server itself; not when it is heard directly). Not for "
         "other new contacts: adverts add them all the time. At most one query per node every 6 h and 6 an hour; only "
         "when nothing else works (a route learned meanwhile, or one answered in the last day, is kept); "
         "the same data check as above, and never a trace. Each query is logged in Repeaters > Log; "
         "accepted routes show what started them."),
    ("Hybrid routes (PCES+)", "When a relay has a PCES route in use, any contact whose learned route "
         "passes that relay gets the PCES route up to it, then its own learned path beyond it. The "
         "learned part is widened to the PCES hash size, and only where each short hash names exactly "
         "one known relay. Contacts with their own PCES route, heard directly, or flooding are left "
         "alone. When the relay's PCES route is dropped or restored, the hybrids go back to the routes "
         "they had. Badge: PCES+ (dashed); green PCES = confirmed, amber = unverified."),
    ("Compare routes", "Traces the PCES route and MeshCore's own fixed route alternately (never a flood), "
         "so both are compared the same way, direct route against direct route. The default is the "
         "contact's current route, or the one it had before the PCES route was installed; with none "
         "known, Run first finds the one MeshCore would learn with one flooded request (a login to a "
         "repeater or room, a path discovery to a companion; not retried) and puts the contact's route "
         "back. Pick the samples per route and the gap between traces. Shows delivery with a 95% "
         "interval, RTT and the weakest hop's SNR, with p-values for the differences (Fisher's exact "
         "test, Welch's t-test). Every sample is saved as it comes to a CSV in "
         "~/.local/state/meshcore-uconsole/pces-bench/. Nothing is installed or changed. A companion "
         "doesn't relay a trace, so for one only the relays are traced. The run goes on with the "
         "window closed; Start waits until it ends."),
    ("Accepted PCES routes", "One entry per contact, newest first. confirmed: its test answered, or a "
         "login, poll or trace to the contact has worked since. unverified: in use, nothing answered "
         "over it yet. failed: dropped, the contact floods again (two unanswered requests). replaced: "
         "it routes another way now. Clear forgets the list; the routes stay installed."),
]


HASH_RE = re.compile(r"(?<![0-9A-Za-z])[0-9A-F]{2,16}(?![0-9A-Za-z])")


def hash_at(text: str, char_index: int) -> str | None:
    """The hop hash (upper-case hex, an even 2..16 digits, standing alone) at *char_index*."""
    for m in HASH_RE.finditer(text):
        if m.start() <= char_index < m.end() and len(m.group()) % 2 == 0:
            return m.group()
    return None


def wrap_tokens(text: str, width: int) -> str:
    """Break *text* into lines of at most *width* characters at spaces, never inside a word
    (a hop hash stays whole for its tooltip). Fixed lines keep a long route from widening
    the window (GTK sizes a label by its unwrapped text)."""
    lines: list[str] = []
    cur = ""
    for word in text.split(" "):
        if cur and len(cur) + 1 + len(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}" if cur else word
    lines.append(cur)
    return "\n".join(lines)


class PcesView(Gtk.Box):
    def __init__(self, service: MeshcoreService) -> None:
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self._service = service
        self._run: PcesRun | None = None
        self._targets: list[str] = []
        for side in ("top", "bottom", "start", "end"):
            getattr(self, f"set_margin_{side}")(12)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        left.set_hexpand(True)
        self.append(left)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        banner = Gtk.Label(label="Path Computation Element Service", xalign=0, hexpand=True)
        banner.add_css_class("section-title")
        head.append(banner)
        self._auto = Gtk.CheckButton.new_with_label("Auto")
        self._auto.set_tooltip_text("Ask PCES on its own when a route fails, a node is made a favourite or a PCES server advertises "
                                    "(at most every 6 h per node and 6 an hour; see ?)")
        try:
            self._auto.set_active(bool(self._service.get_settings().pces_auto))
        except Exception:  # noqa: BLE001
            self._auto.set_sensitive(False)
        self._auto.connect("toggled", self._on_auto_toggled)
        head.append(self._auto)
        head.append(self._help_button())
        left.append(head)

        # The PCES servers this radio has heard (adverts with the Commsol marker + PCES bit).
        servers_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        servers_card.add_css_class("panel-card")
        servers_title = Gtk.Label(label="PCES servers heard", xalign=0)
        servers_title.add_css_class("heading")
        servers_title.set_hexpand(True)
        servers_head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        servers_head.append(servers_title)
        self._clear_servers = Gtk.Button.new_with_label("Clear")
        self._clear_servers.set_tooltip_text("Forget these; a server shows again on its next PCES advert")
        self._clear_servers.connect("clicked", self._on_clear_servers)
        servers_head.append(self._clear_servers)
        servers_card.append(servers_head)
        self._servers_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        servers_card.append(self._servers_box)
        left.append(servers_card)
        self._server_answered: str | None = None
        self._servers_timer: int | None = None

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        row.append(Gtk.Label(label="Contact"))
        self._target = Gtk.DropDown.new_from_strings([])
        self._target.set_hexpand(True)
        self._target.set_tooltip_text("Favorites (★) first; type a letter to jump to it")
        self._seek_buf, self._seek_at = "", 0.0
        self._seek_popover: Gtk.Widget | None = None
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_seek_key)
        self._target.add_controller(keys)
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
        self._compare = Gtk.Button.new_with_label("Compare routes…")
        self._compare.set_tooltip_text("Trace the PCES route and MeshCore's own route alternately, "
                                       "with statistics and a CSV (transmits; see the window)")
        self._compare.connect("clicked", self._on_compare)
        row.append(self._compare)
        left.append(row)
        self._bench_window = None

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("panel-card")
        self._rows: dict[str, tuple[Gtk.Label, Gtk.Label]] = {}
        self._spinners: dict[str, Gtk.Spinner] = {}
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
            self._hash_tooltips(detail)
            # A running step shows a spinner in the mark's place.
            spin = Gtk.Spinner()
            spin.set_size_request(18, 18)
            spin.set_valign(Gtk.Align.CENTER)
            spin.set_visible(False)
            self._spinners[step_id] = spin
            line.append(spin)
            for w in (mark, name, detail):
                line.append(w)
            if step_id == "trace":
                self._retry = Gtk.Button.new_with_label("Trace route")
                self._retry.set_tooltip_text("TRACE the route PCES gave, out and back (transmits). A diagnostic: "
                                             "it needs every hop both ways and no longer decides acceptance")
                self._retry.set_valign(Gtk.Align.START)
                self._retry.set_visible(False)
                self._retry.connect("clicked", self._on_retry_trace)
                line.append(self._retry)
                self._find_break = Gtk.Button.new_with_label("Find break")
                self._find_break.set_tooltip_text("Trace shorter parts of the route to find the leg "
                                                  "that doesn't come back (a few traces; transmits)")
                self._find_break.set_valign(Gtk.Align.START)
                self._find_break.set_visible(False)
                self._find_break.connect("clicked", self._on_find_break)
                line.append(self._find_break)
            card.append(line)
            self._rows[step_id] = (mark, detail)
        left.append(card)

        self._restore = Gtk.Button.new_with_label("Restore the previous route")
        self._restore.set_visible(False)
        self._restore.set_halign(Gtk.Align.START)
        self._restore.connect("clicked", self._on_restore)
        left.append(self._restore)

        self._note = Gtk.Label(label="", xalign=0, wrap=True)
        self._note.add_css_class("dim-label")
        left.append(self._note)

        self.append(self._build_accepted_panel())
        self._last_run: PcesRun | None = None

        self.connect("map", self._on_map)
        self.connect("unmap", self._on_unmap)

    def _on_map(self, *_a) -> None:
        self._load_targets()
        self._load_servers()
        self._load_accepted()
        if self._servers_timer is None:
            self._servers_timer = GLib.timeout_add_seconds(10, self._tick_servers)

    def _on_unmap(self, *_a) -> None:
        if self._servers_timer is not None:
            GLib.source_remove(self._servers_timer)
            self._servers_timer = None

    def _tick_servers(self) -> bool:
        self._load_servers()
        return True

    @staticmethod
    def _ago(when: datetime | None) -> str:
        if when is None:
            return "time unknown"
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        secs = max(0, int((datetime.now(UTC) - when).total_seconds()))
        if secs < 60:
            return f"{secs} s ago"
        if secs < 3600:
            return f"{secs // 60} min ago"
        if secs < 86400:
            return f"{secs // 3600} h ago"
        return f"{secs // 86400} d ago"

    def _on_auto_toggled(self, check: Gtk.CheckButton) -> None:
        settings = self._service.get_settings()
        settings.pces_auto = check.get_active()
        self._service.update_settings(settings)

    # ---- the page's explanations, behind "?" --------------------------------
    def _help_button(self) -> Gtk.Widget:
        btn = Gtk.MenuButton()
        btn.set_label("?")
        btn.set_tooltip_text("What this page does")
        btn.set_valign(Gtk.Align.CENTER)
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        for side in ("top", "bottom", "start", "end"):
            getattr(body, f"set_margin_{side}")(8)
        for title, text in HELP:
            if title:
                head = Gtk.Label(label=title, xalign=0)
                head.add_css_class("heading")
                body.append(head)
            lab = Gtk.Label(label=text, xalign=0, wrap=True)
            lab.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            lab.set_max_width_chars(70)
            lab.set_size_request(520, -1)   # fixed width: a wrapped label must not size the popover
            body.append(lab)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_max_content_height(520)
        scroll.set_propagate_natural_height(True)
        scroll.set_child(body)
        pop = Gtk.Popover()
        pop.set_child(scroll)
        btn.set_popover(pop)
        return btn

    # ---- names for hop hashes on hover --------------------------------------
    def _hash_tooltips(self, label: Gtk.Label) -> None:
        label.set_has_tooltip(True)
        label.connect("query-tooltip", self._on_hash_tooltip)

    def _on_hash_tooltip(self, label: Gtk.Label, x: int, y: int, _kbd: bool, tooltip: Gtk.Tooltip) -> bool:
        text = label.get_text()
        if not text or not hasattr(self._service, "pces_repeaters_matching"):
            return False
        ox, oy = label.get_layout_offsets()
        inside, index, _trailing = label.get_layout().xy_to_index((x - ox) * Pango.SCALE, (y - oy) * Pango.SCALE)
        if not inside:
            return False
        char_index = len(text.encode("utf-8")[:index].decode("utf-8", errors="ignore"))
        h = hash_at(text, char_index)
        if h is None:
            return False
        try:
            known = self._service.pces_repeaters_matching(h)
        except Exception:  # noqa: BLE001
            return False
        if not known:
            if h.isdigit():
                return False   # a plain number, not a hash
            tooltip.set_text(f"{h}: no known repeater")
        elif len(known) == 1:
            tooltip.set_text(f"{h}: {known[0]['name']}")
        else:
            names = "\n".join(f"  {k['name']} ({k['key'][:8].upper()})" for k in known[:8])
            more = f"\n  … {len(known) - 8} more" if len(known) > 8 else ""
            tooltip.set_text(f"{h}: {len(known)} known repeaters share it\n{names}{more}")
        return True

    # ---- routes PCES has been accepted for --------------------------------
    def _build_accepted_panel(self) -> Gtk.Widget:
        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        panel.add_css_class("panel-card")
        panel.set_size_request(380, -1)
        panel.set_hexpand(False)
        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        title = Gtk.Label(label="Accepted PCES routes", xalign=0, hexpand=True)
        title.add_css_class("heading")
        head.append(title)
        self._clear_accepted = Gtk.Button.new_with_label("Clear")
        self._clear_accepted.set_tooltip_text("Forget this list (the routes themselves stay installed)")
        self._clear_accepted.connect("clicked", self._on_clear_accepted)
        head.append(self._clear_accepted)
        panel.append(head)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)
        self._accepted_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        scroll.set_child(self._accepted_box)
        panel.append(scroll)
        return panel

    def _load_accepted(self) -> None:
        box = self._accepted_box
        child = box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            box.remove(child)
            child = nxt
        try:
            entries = self._service.pces_accepted() if hasattr(self._service, "pces_accepted") else None
        except Exception:  # noqa: BLE001
            logger.exception("PCES accepted list failed")
            entries = []
        self._clear_accepted.set_sensitive(bool(entries))
        if not entries:
            empty = Gtk.Label(label="Needs the radio (not available in this mode)." if entries is None
                              else "None yet.", xalign=0)
            empty.add_css_class("dim-label")
            box.append(empty)
            return
        for e in entries:
            item = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            key = str(e.get("key") or "")[:4].upper()
            name = Gtk.Label(label=f"{e.get('target') or '?'}" + (f"  ({key})" if key else ""), xalign=0, hexpand=True,
                             ellipsize=Pango.EllipsizeMode.END)
            name.add_css_class("heading")
            top.append(name)
            st = e.get("state") or ("unverified" if e.get("in_use") else "replaced")
            state = Gtk.Label(label=st)
            state.add_css_class({"confirmed": "pces-done", "unverified": "pces-unverified",
                                 "failed": "pces-failed"}.get(st, "dim-label"))
            state.set_tooltip_text({
                "confirmed": "In use, and an exchange with it has worked over this route"
                             + (f" ({e['confirmed_by']})" if e.get("confirmed_by") else ""),
                "unverified": "In use; nothing has been answered over it yet",
                "failed": "Dropped: it now floods, as after two unanswered requests",
                "replaced": "It routes another way now"}.get(st, ""))
            top.append(state)
            item.append(top)
            when = datetime.fromtimestamp(e.get("t") or 0).strftime("%b %d %H:%M")
            snr = "" if e.get("weakest_snr") is None else f" · weakest {float(e['weakest_snr']):+.1f} dB"
            for text in (" > ".join(e.get("route") or []) or "direct",
                         f"metric {e.get('metric', '?')}{snr} · via {e.get('server') or '?'}",
                         f"{when} · {e.get('proof') or ''}" + (f" · {e['trigger']}" if e.get("trigger") else "")):
                # Pre-wrapped by character count: a long hop list must not widen the window.
                text = wrap_tokens(text, 52)
                lab = Gtk.Label(label=text, xalign=0, selectable=True)
                self._hash_tooltips(lab)
                lab.add_css_class("dim-label")
                item.append(lab)
            box.append(item)

    def _on_clear_accepted(self, *_a) -> None:
        if hasattr(self._service, "pces_clear_accepted"):
            self._service.pces_clear_accepted()
        self._load_accepted()

    def _on_clear_servers(self, *_a) -> None:
        if hasattr(self._service, "pces_clear_servers"):
            self._service.pces_clear_servers()
        self._server_answered = None
        self._load_servers()

    def _load_servers(self) -> None:
        child = self._servers_box.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self._servers_box.remove(child)
            child = nxt
        if not hasattr(self._service, "pces_servers"):
            servers = None
        else:
            try:
                servers = self._service.pces_servers()
            except Exception:  # noqa: BLE001
                logger.exception("PCES server list failed")
                servers = []
        self._clear_servers.set_sensitive(bool(servers) and self._run is None)
        self._have_server = bool(servers)
        self._update_start()
        if not servers:
            empty = Gtk.Label(
                label="Needs the radio (not available in this mode)." if servers is None
                else "None yet: no station has advertised PCES (Commsol marker, bit 1) since start-up.",
                xalign=0, wrap=True,
            )
            empty.add_css_class("dim-label")
            self._servers_box.append(empty)
            return
        servers = sorted(servers, key=lambda sv: sv.get("last_heard") or datetime.min.replace(tzinfo=UTC),
                         reverse=True)
        for sv in servers:
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            name = Gtk.Label(label=sv["name"], xalign=0, ellipsize=Pango.EllipsizeMode.END)
            name.set_size_request(220, -1)
            line.append(name)
            hops = sv.get("hops")
            parts = [str(sv.get("key") or "")[:4].upper() or "?", KIND.get(sv.get("node_type"), ""),
                     "direct" if hops == 0 else (f"{hops} hop{'s' if hops != 1 else ''}" if hops is not None else ""),
                     "" if sv.get("snr") is None else f"{float(sv['snr']):+.1f} dB",
                     f"heard {self._ago(sv.get('last_heard'))}"]
            info = Gtk.Label(label=" · ".join(p for p in parts if p), xalign=0, hexpand=True,
                             ellipsize=Pango.EllipsizeMode.END)
            info.add_css_class("dim-label")
            line.append(info)
            if sv["name"] == self._server_answered:
                ok = Gtk.Label(label="✓ answered last run")
                ok.add_css_class("pces-done")
                line.append(ok)
            self._servers_box.append(line)

    # ------------------------------------------------------------------
    def _load_targets(self) -> None:
        if self._run is not None:
            return
        peers = [p for p in self._service.list_peers() if getattr(p, "public_key", None)]
        peers.sort(key=lambda p: (0 if getattr(p, "is_favorite", False) else 1, p.display_name.lower()))
        current = self._selected()
        self._targets = [p.display_name for p in peers]
        labels = [f"{'★ ' if getattr(p, 'is_favorite', False) else ''}{p.display_name}  ({KIND.get(getattr(p, 'node_type', None) or (2 if p.is_repeater else 1), 'node')}, "
                  f"{p.public_key[:4].upper()})" for p in peers]
        self._target.set_model(Gtk.StringList.new(labels))
        if current in self._targets:
            self._target.set_selected(self._targets.index(current))
        available = hasattr(self._service, "pces_first_hops")
        self._update_start()
        if not available:
            self._note.set_label("PCES needs the radio (not available in this mode).")

    # ---- type-to-seek in the contact list ---------------------------------
    @staticmethod
    def _find(widget: Gtk.Widget | None, kind: type) -> Gtk.Widget | None:
        while widget is not None:
            if isinstance(widget, kind):
                return widget
            found = PcesView._find(widget.get_first_child(), kind)
            if found is not None:
                return found
            widget = widget.get_next_sibling()
        return None

    def _hook_popover(self) -> None:
        """The open list lives in the drop-down's own popover; seek there too."""
        pop = self._find(self._target.get_first_child(), Gtk.Popover)
        if pop is None or pop is self._seek_popover:
            return
        self._seek_popover = pop
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_seek_key)
        pop.add_controller(keys)

    def _on_seek_key(self, _ctl, keyval: int, _code: int, state) -> bool:
        import time

        self._hook_popover()
        if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK):
            return False
        ch = chr(Gdk.keyval_to_unicode(keyval) or 0)
        if not ch.isprintable() or ch.isspace() or not self._targets:
            return False
        now = time.monotonic()
        buf = (self._seek_buf if now - self._seek_at < 1.0 else "") + ch.lower()
        self._seek_at = now
        hit, self._seek_buf = seek_index(self._targets, self._target.get_selected(), buf)
        if hit is None:
            return True
        pop = self._seek_popover
        lv = self._find(pop.get_first_child(), Gtk.ListView) if pop is not None and pop.get_visible() else None
        if lv is not None:
            lv.scroll_to(hit, Gtk.ListScrollFlags.FOCUS | Gtk.ListScrollFlags.SELECT, None)
        else:
            self._target.set_selected(hit)
        return True

    def _update_start(self) -> None:
        """Start only with no run going, the radio's PCES support, a contact, and a PCES server."""
        available = hasattr(self._service, "pces_first_hops")
        benching = self._bench_window is not None and self._bench_window.running()
        ok = (self._run is None and available and bool(self._targets)
              and getattr(self, "_have_server", False) and not benching)
        self._start.set_sensitive(ok)
        if benching:
            self._start.set_tooltip_text("A route comparison is running (Compare routes…)")
        elif ok or self._run is not None:
            self._start.set_tooltip_text(None)
        elif available and not getattr(self, "_have_server", False):
            self._start.set_tooltip_text("No PCES server heard yet: one shows under "
                                         "\u201cPCES servers heard\u201d when its advert comes in")
        elif not self._targets:
            self._start.set_tooltip_text("No contact with a public key yet")
        else:
            self._start.set_tooltip_text("PCES needs the radio (not available in this mode)")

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
        def on_step(step: str, state: str, detail: str) -> None:
            GLib.idle_add(self._show_step, step, state, detail)

        self._launch(PcesRun(backend=self._service, target=target, on_step=on_step), "run")  # type: ignore[arg-type]

    def _pces_route_for(self, target: str) -> tuple[list[str] | None, object]:
        """The PCES route to compare for *target* and the route kept when it was installed: this
        page's last run when it was for *target*, else the newest accepted PCES route."""
        run = self._last_run
        if run is not None and run.target == target and run.can_trace():
            prev = run.result.get("previous") if run.result.get("installed") else None
            return list((run._ctx or {}).get("out_path") or []), prev
        try:
            for e in self._service.pces_accepted():
                if e.get("target") == target and e.get("route") is not None:
                    return list(e["route"]), None
        except Exception:  # noqa: BLE001
            logger.exception("accepted PCES routes not read")
        return None, None

    def _on_compare(self, *_a) -> None:
        from meshcore_console.ui_gtk.widgets.pces_bench import PcesBenchWindow

        if not hasattr(self._service, "pces_discover_route"):
            self._note.set_label("Route comparison needs the radio (not available in this mode).")
            return
        target = self._selected()
        if not target:
            return
        if self._bench_window is None:
            self._bench_window = PcesBenchWindow(self._service, on_running=lambda _r: self._update_start())
            root = self.get_root()
            if isinstance(root, Gtk.Window):
                self._bench_window.set_transient_for(root)
        route, previous = self._pces_route_for(target)
        self._bench_window.show_for(target, route, previous,
                                    why_none=f"Needs a PCES route for {target} first: press Start on the "
                                    "PCES page. The comparison then traces it against MeshCore's own route.")

    def _on_retry_trace(self, *_a) -> None:
        run = self._last_run
        if run is None or not run.can_trace() or self._run is not None:
            return
        if not getattr(self._service.get_status(), "connected", False):
            self._note.set_label("Connect the radio first.")
            return
        self._launch(run, "trace_test")

    def _on_find_break(self, *_a) -> None:
        run = self._last_run
        if run is None or not run.can_trace() or self._run is not None:
            return
        if not getattr(self._service.get_status(), "connected", False):
            self._note.set_label("Connect the radio first.")
            return
        self._launch(run, "find_break")

    def _launch(self, run: PcesRun, method: str) -> None:
        """Run *method* of *run* (run / trace_test / find_break) in a worker thread."""
        self._restore.set_visible(False)
        self._retry.set_visible(False)
        self._find_break.set_visible(False)
        self._note.set_label("")
        self._start.set_sensitive(False)
        self._stop.set_sensitive(True)
        self._clear_servers.set_sensitive(False)  # the run is using this list
        self._run = self._last_run = run
        target = run.target

        def work() -> None:
            from meshcore_console.meshcore.pces import RUN_LOCK

            try:
                if RUN_LOCK.locked():
                    GLib.idle_add(self._note.set_label, "Waiting for an automatic PCES query to finish…")
                with RUN_LOCK:   # one PCES run on the air at a time
                    GLib.idle_add(self._note.set_label, "")
                    result = getattr(run, method)()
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
        spin, running = self._spinners[step], state == "running"
        spin.set_visible(running)
        spin.set_spinning(running)
        mark.set_visible(not running)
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
        for step, spin in self._spinners.items():   # a step left running (an error) stops spinning
            if spin.get_spinning():
                spin.set_spinning(False)
                spin.set_visible(False)
                mark = self._rows[step][0]
                mark.set_label(STATE_MARK["failed" if result.get("error") else "skipped"])
                mark.set_visible(True)
        if result.get("server"):
            self._server_answered = result["server"]
        self._load_servers()
        self._load_accepted()
        can = bool(self._last_run and self._last_run.can_trace() and not result.get("error"))
        self._retry.set_visible(can)
        # after a by-hand trace that didn't come back
        self._find_break.set_visible(can and result.get("trace_ok") is False
                                     and len(self._last_run.trace_route()) > 1)
        self._update_start()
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
