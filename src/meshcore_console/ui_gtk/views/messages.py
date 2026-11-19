from __future__ import annotations

import logging

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango

from meshcore_console.core.models import Channel, Message
from meshcore_console.core.radio import snr_to_quality
from meshcore_console.core.services import MeshcoreService
from meshcore_console.ui_gtk.compat import (
    activate_dialog_response,
    build_alert_dialog,
    present_dialog,
)
from meshcore_console.ui_gtk.helpers import clear_children, clear_listbox, navigate
from meshcore_console.ui_gtk.layout import Layout
from meshcore_console.ui_gtk.state import UiEventStore
from meshcore_console.core.time import to_local
from meshcore_console.ui_gtk.widgets import (
    DaySeparator,
    DetailRow,
    EmptyState,
    MessageBubble,
    PathVisualization,
)
from meshcore_console.ui_gtk.widgets.mention import parse_mentions
from meshcore_console.ui_gtk.widgets.node_badge import STYLE_DEFAULT, STYLE_SELF, find_peer_for_hop

logger = logging.getLogger(__name__)



HISTORY_FIRST = 100   # [history patch] messages shown when a channel opens
HISTORY_MORE = 200    # added by each "Show earlier messages"

class MessagesView(Gtk.Box):
    def __init__(self, service: MeshcoreService, event_store: UiEventStore, layout: Layout) -> None:
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._service = service
        self._event_store = event_store
        self._selected_channel_id = "public"
        self._last_message_count = 0
        self._last_channel_count = 0
        self._last_message_date: str | None = None
        self._selected_message: Message | None = None
        # Last trace per message id, so it is still there when the details panel
        # is closed and opened again: {"hops", "result", "target"}.
        self._message_traces: dict[str, dict] = {}
        self._message_traces_running: set[str] = set()
        # The details panel's current trace button + results box per message id
        # (the panel is rebuilt on every open; a running trace reports to the newest).
        self._trace_widgets: dict[str, tuple[Gtk.Button, Gtk.Box]] = {}

        # Main content area (channels + chat)
        split = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        split.set_vexpand(True)
        self.append(split)

        channel_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        channel_panel.set_size_request(layout.messages_channel_width, -1)

        # Wrap the channel list in a ScrolledWindow so many channels scroll
        # instead of growing the panel's natural height past the screen (#92).
        # Matches the pattern used by the Peers/Admin list columns.
        channel_scroll = Gtk.ScrolledWindow.new()
        channel_scroll.set_vexpand(True)
        channel_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        self._channel_list = Gtk.ListBox.new()
        self._channel_list.add_css_class("panel-card")
        self._channel_list.add_css_class("channel-list")
        self._channel_list.add_css_class("side-list")
        self._channel_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._channel_list.connect("row-selected", self._on_channel_selected)
        self._channel_list.set_vexpand(True)
        channel_scroll.set_child(self._channel_list)
        channel_panel.append(channel_scroll)

        add_channel_btn = Gtk.Button.new()
        add_channel_btn.set_child(Gtk.Label(label="+ Add Channel"))
        add_channel_btn.add_css_class("flat")
        add_channel_btn.set_margin_start(4)
        add_channel_btn.set_margin_end(4)
        add_channel_btn.set_margin_top(4)
        add_channel_btn.set_margin_bottom(4)
        add_channel_btn.connect("clicked", self._on_add_channel_clicked)
        channel_panel.append(add_channel_btn)

        split.append(channel_panel)

        # Chat area with scrolling
        self._chat_panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self._chat_panel.add_css_class("panel-card")
        self._chat_panel.add_css_class("chat-panel")
        self._chat_panel.set_hexpand(True)
        self._chat_panel.set_vexpand(True)

        self._thread_title = Gtk.Label(label="#public")
        self._thread_title.add_css_class("panel-title")
        self._thread_title.set_halign(Gtk.Align.START)
        self._thread_title.set_margin_start(12)
        self._thread_title.set_margin_top(8)
        self._thread_title.set_margin_bottom(8)
        self._chat_panel.append(self._thread_title)

        # Scrolled window for messages
        self._scroll = Gtk.ScrolledWindow.new()
        self._scroll.set_vexpand(True)
        self._scroll.set_hexpand(True)
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_propagate_natural_width(False)

        self._scroll_overlay = Gtk.Overlay.new()
        self._scroll_overlay.set_child(self._scroll)
        self._scroll_overlay.set_vexpand(True)
        self._scroll_overlay.set_hexpand(True)
        self._chat_panel.append(self._scroll_overlay)

        self._scroll_bottom_btn = Gtk.Button.new_from_icon_name("go-down-symbolic")
        self._scroll_bottom_btn.add_css_class("scroll-to-bottom-btn")
        self._scroll_bottom_btn.add_css_class("circular")
        self._scroll_bottom_btn.set_halign(Gtk.Align.END)
        self._scroll_bottom_btn.set_valign(Gtk.Align.END)
        self._scroll_bottom_btn.set_margin_end(16)
        self._scroll_bottom_btn.set_margin_bottom(16)
        self._scroll_bottom_btn.set_visible(False)
        self._scroll_bottom_btn.set_tooltip_text("Jump to latest messages")
        self._scroll_bottom_btn.connect("clicked", self._on_scroll_to_bottom_clicked)
        self._scroll_overlay.add_overlay(self._scroll_bottom_btn)

        self._is_at_bottom = True
        self._scroll.get_vadjustment().connect("value-changed", self._on_scroll_value_changed)
        # [chat-scroll patch] re-check the jump button when the content height changes
        # (loading a channel), not only when the view scrolls; follow the bottom then
        self._scroll.get_vadjustment().connect("notify::upper", self._on_chat_extent)
        self._scroll.get_vadjustment().connect("notify::page-size", self._on_chat_extent)
        wheel = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        wheel.connect("scroll", self._on_chat_wheel)
        self._scroll.add_controller(wheel)

        self._message_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self._message_box.set_margin_start(12)
        self._message_box.set_margin_end(12)
        self._message_box.set_margin_top(8)
        self._message_box.set_margin_bottom(8)
        self._scroll.set_child(self._message_box)

        # Arrow key navigation between message bubbles
        msg_key_ctrl = Gtk.EventControllerKey.new()
        msg_key_ctrl.connect("key-pressed", self._on_message_key)
        self._scroll.add_controller(msg_key_ctrl)

        # Message details revealer
        self._details_revealer = Gtk.Revealer.new()
        self._details_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_UP)
        self._details_revealer.set_reveal_child(False)
        self._chat_panel.append(self._details_revealer)

        self._details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self._details_box.add_css_class("message-details")
        self._details_box.set_margin_start(12)
        self._details_box.set_margin_end(12)
        self._details_box.set_margin_top(8)
        self._details_box.set_margin_bottom(8)
        self._details_revealer.set_child(self._details_box)

        split.append(self._chat_panel)

        # Compose area - inside chat panel at bottom
        compose = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        compose.add_css_class("composer-box")
        compose.set_margin_start(12)
        compose.set_margin_end(12)
        compose.set_margin_top(8)
        compose.set_margin_bottom(8)
        # Emoji picker button (popover created lazily to avoid Pango emoji
        # font lookup which crashes in headless / Nix environments)
        emoji_btn = Gtk.MenuButton.new()
        emoji_btn.set_icon_name("face-smile-symbolic")
        emoji_btn.set_tooltip_text("Insert emoji")
        emoji_btn.update_property([Gtk.AccessibleProperty.LABEL], ["Insert emoji"])
        emoji_btn.add_css_class("flat")
        emoji_btn.connect("notify::active", self._ensure_emoji_chooser)
        self._emoji_btn = emoji_btn
        compose.append(emoji_btn)

        self._entry = Gtk.Entry.new()
        self._entry.set_placeholder_text("Type message and press Send")
        self._entry.set_hexpand(True)
        self._entry.connect("activate", self._on_send)
        from meshcore_console.ui_gtk.widgets.auto_capitalize import attach_auto_capitalize

        attach_auto_capitalize(self._entry)
        compose.append(self._entry)

        self._send_button = Gtk.Button.new_with_label("Send")
        self._send_button.connect("clicked", self._on_send)
        compose.append(self._send_button)
        self._chat_panel.append(compose)

        self._send_status = Gtk.Label(label="")
        self._send_status.add_css_class("panel-muted")
        self._send_status.set_halign(Gtk.Align.START)
        self._send_status.set_margin_start(12)
        self._send_status.set_margin_bottom(4)
        self._chat_panel.append(self._send_status)

        self._reload_channels()
        self._refresh_compose_state()
        self._event_store.connect("events-available", lambda _store: self._poll_messages())

    def _poll_messages(self) -> bool:
        """Check for new messages/channels and refresh if changed."""
        channels = self._service.list_channels()
        if len(channels) != self._last_channel_count:
            self._reload_channels()
        else:
            messages = self._service.list_messages_for_channel(
                self._selected_channel_id, limit=getattr(self, "_history", HISTORY_FIRST)
            )
            new_count = len(messages)
            # [chat-100 patch] the list is capped at 100, so once a channel has 100
            # messages the count stops growing: find what is new by message id
            new_messages = self._new_since_shown(messages)
            if new_messages is None:
                self._reload_messages()
                new_messages = []
            if new_messages:
                # Remove the "no messages" placeholder if it was showing
                if self._last_message_count == 0:
                    clear_children(self._message_box)
                for message in new_messages:
                    msg_date = to_local(message.created_at).strftime("%Y-%m-%d")
                    if self._last_message_date and msg_date != self._last_message_date:
                        self._message_box.append(DaySeparator(msg_date))
                    self._last_message_date = msg_date
                    self._message_box.append(
                        MessageBubble(message, self._service, self._on_message_clicked)
                    )
                self._last_message_count = new_count
                self._last_message_id = messages[-1].message_id  # [chat-100 patch]
                if self._is_at_bottom:
                    GLib.idle_add(self._scroll_to_bottom)
                    self._service.mark_channel_read(self._selected_channel_id)
                    self._update_channel_unread_display(self._selected_channel_id, 0)
            elif new_count < self._last_message_count:
                # Message count decreased (e.g. clear) - full rebuild
                self._reload_messages()
        self._refresh_compose_state()
        return True

    def _new_since_shown(self, messages: list) -> list | None:  # [chat-100 patch]
        """Messages after the newest one on screen; None if the view must be rebuilt
        (cleared, or the newest shown one is no longer in the list)."""
        last_id = getattr(self, "_last_message_id", None)
        if last_id is None:
            return messages if self._last_message_count == 0 else None
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].message_id == last_id:
                return messages[i + 1 :]
        return None

    def _on_messages_shown(self, _widget) -> None:  # [chat-scroll fix]
        if getattr(self, "_scroll_pending", False):
            self._scroll_pending = False
            GLib.idle_add(self._scroll_to_bottom)

    def _scroll_to_bottom(self) -> bool:
        # [chat-scroll patch] Right after a channel loads, the new bubbles are not laid
        # out yet, so one set_value() lands short of the end. For the next 4 s (longer
        # while the content keeps growing),
        # follow the bottom whenever the content grows (after layout) and on frame
        # ticks; scrolling up with the wheel stops it at once.
        import time as _time

        self._pin_until = _time.monotonic() + 4.0  # a CM4 can take seconds to lay out 100 bubbles
        self._chat_to_bottom()
        if not getattr(self, "_pin_tick", 0):
            self._pin_tick = self._scroll.add_tick_callback(self._pin_bottom_tick)
        return False  # GLib.SOURCE_REMOVE

    def _pinning(self) -> bool:
        import time as _time

        return _time.monotonic() < getattr(self, "_pin_until", 0.0)

    def _chat_to_bottom(self, *_args) -> bool:
        adj = self._scroll.get_vadjustment()
        target = adj.get_upper() - adj.get_page_size()
        if adj.get_value() < target:
            adj.set_value(target)
        return False

    def _on_chat_extent(self, adj, _pspec) -> None:
        import time as _time

        self._on_scroll_value_changed(adj)
        if self._pinning():  # still growing: keep following a little longer
            self._pin_until = max(self._pin_until, _time.monotonic() + 0.5)
        if self._pinning() and not getattr(self, "_pin_idle", False):
            # setting the value during layout doesn't stick (same as the Admin
            # console): do it just after layout
            self._pin_idle = True

            def after_layout() -> bool:
                self._pin_idle = False
                self._chat_to_bottom()
                return False

            GLib.idle_add(after_layout)

    def _pin_bottom_tick(self, _widget, _clock) -> bool:
        if not self._pinning():
            self._pin_tick = 0
            return False
        self._chat_to_bottom()
        return True

    def _on_chat_wheel(self, _ctrl, _dx: float, dy: float) -> bool:
        if dy < 0:
            self._pin_until = 0.0  # the user is reading back: stop following
        return False

    def _scroll_to_widget(self, widget: Gtk.Widget) -> bool:
        allocation = widget.get_allocation()
        if allocation.height <= 0:
            return True  # Retry next idle (widget not laid out yet)
        adj = self._scroll.get_vadjustment()
        adj.set_value(max(0, allocation.y - 20))
        return False

    def _on_scroll_value_changed(self, adj: Gtk.Adjustment) -> None:
        at_bottom = adj.get_value() >= adj.get_upper() - adj.get_page_size() - 50
        if at_bottom != self._is_at_bottom:
            self._is_at_bottom = at_bottom
            self._scroll_bottom_btn.set_visible(not at_bottom)

    def _on_scroll_to_bottom_clicked(self, _button: Gtk.Button) -> None:
        logger.debug("UI: scroll to bottom clicked")
        self._scroll_to_bottom()
        self._service.mark_channel_read(self._selected_channel_id)
        self._update_channel_unread_display(self._selected_channel_id, 0)

    def _ensure_emoji_chooser(self, btn: Gtk.MenuButton, _pspec: object) -> None:
        """Lazily create the EmojiChooser on first activation."""
        if not btn.get_active() or btn.get_popover() is not None:
            return
        chooser = Gtk.EmojiChooser.new()
        chooser.connect("emoji-picked", self._on_emoji_picked)
        btn.set_popover(chooser)
        chooser.popup()

    def _on_emoji_picked(self, _chooser: Gtk.EmojiChooser, emoji: str) -> None:
        """Insert the chosen emoji at the cursor position in the entry."""
        logger.debug("UI: emoji picked: %s", emoji)
        pos = self._entry.get_position()
        self._entry.insert_text(emoji, pos)
        self._entry.set_position(pos + len(emoji))
        self._entry.grab_focus()

    def _refresh_compose_state(self) -> None:
        """Enable/disable compose area based on connection status."""
        connected = self._service.get_status().connected
        self._entry.set_sensitive(connected)
        self._send_button.set_sensitive(connected)
        self._emoji_btn.set_sensitive(connected)
        if connected:
            self._entry.set_placeholder_text("Type message and press Send")
        else:
            self._entry.set_placeholder_text("Connect to radio to send messages")

    def _reload_channels(self) -> None:
        clear_listbox(self._channel_list)

        channels = self._service.list_channels()
        self._last_channel_count = len(channels)
        if not channels:
            channels = [Channel(channel_id="public", display_name="#public")]

        selected_row: Gtk.ListBoxRow | None = None
        for index, channel in enumerate(channels):
            row = Gtk.ListBoxRow.new()
            row.add_css_class("side-list-row")
            setattr(row, "channel_id", channel.channel_id)

            body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            body.set_margin_top(8)
            body.set_margin_bottom(8)
            body.set_margin_start(10)
            body.set_margin_end(10)

            title = Gtk.Label(label=channel.display_name)
            title.set_halign(Gtk.Align.START)
            body.append(title)

            meta = Gtk.Label(label=f"{channel.unread_count} unread")
            meta.add_css_class("panel-muted")
            meta.set_halign(Gtk.Align.START)
            body.append(meta)

            row.set_child(body)

            # Right-click gesture for channel removal (not on #public)
            if channel.channel_id != "public":
                gesture = Gtk.GestureClick.new()
                gesture.set_button(Gdk.BUTTON_SECONDARY)
                gesture.connect(
                    "pressed", self._on_channel_right_click
                )  # [leak-fix patch] no row ref
                row.add_controller(gesture)

            self._channel_list.append(row)

            if channel.channel_id == self._selected_channel_id:
                selected_row = row
            if selected_row is None and index == 0:
                selected_row = row

        if selected_row is not None:
            self._channel_list.select_row(selected_row)
            self._selected_channel_id = getattr(
                selected_row, "channel_id", self._selected_channel_id
            )

        self._reload_messages()

    def _show_earlier(self, *_a) -> None:
        """[history patch] load HISTORY_MORE older messages, keeping the view where it was."""
        self._history = getattr(self, "_history", HISTORY_FIRST) + HISTORY_MORE
        self._reload_messages(keep_place=True)

    def _reload_messages(self, keep_place: bool = False) -> None:
        clear_children(self._message_box)

        # Hide details when reloading
        self._details_revealer.set_reveal_child(False)
        self._selected_message = None

        # [history patch] the newest HISTORY_FIRST of a channel, more on request
        if getattr(self, "_history_channel", None) != self._selected_channel_id:
            self._history_channel = self._selected_channel_id
            self._history = HISTORY_FIRST
        anchor_id = getattr(self, "_first_shown_id", None) if keep_place else None
        anchor: Gtk.Widget | None = None
        messages = self._service.list_messages_for_channel(self._selected_channel_id, limit=self._history + 1)
        if len(messages) > self._history:
            messages = messages[-self._history:]
            more = Gtk.Button.new_with_label("Show earlier messages")
            more.add_css_class("flat")
            more.set_halign(Gtk.Align.CENTER)
            more.connect("clicked", self._show_earlier)
            self._message_box.append(more)
        self._first_shown_id = messages[0].message_id if messages else None
        self._last_message_count = len(messages)
        self._last_message_id = messages[-1].message_id if messages else None  # [chat-100 patch]

        if not messages:
            self._last_message_date = None
            self._message_box.append(EmptyState("No messages in this channel yet.", vexpand=True))
            return

        today = GLib.DateTime.new_now_local().format("%Y-%m-%d")
        prev_date: str | None = None
        for message in messages:
            msg_date = to_local(message.created_at).strftime("%Y-%m-%d")
            if msg_date != prev_date and not (prev_date is None and msg_date == today):
                self._message_box.append(DaySeparator(msg_date))
            prev_date = msg_date
            bubble = MessageBubble(message, self._service, self._on_message_clicked)
            self._message_box.append(bubble)
            if anchor_id is not None and message.message_id == anchor_id:
                anchor = bubble
        self._last_message_date = prev_date

        if anchor is not None:
            GLib.idle_add(self._scroll_to_widget, anchor)   # stay on what was the oldest shown
            return
        GLib.idle_add(
            self._scroll_to_bottom
        )  # [chat-scroll patch] always open at the newest messages
        self._scroll_pending = not self.get_mapped()  # [chat-scroll fix] loaded while hidden
        if not getattr(self, "_scroll_map_hooked", False):
            self.connect("map", self._on_messages_shown)
            self._scroll_map_hooked = True

    def _on_message_clicked(self, _button: Gtk.Button, message: Message) -> None:
        """Show message details when clicked."""
        logger.debug("UI: message clicked id=%s", message.message_id)
        # Toggle if same message clicked again
        if self._selected_message and self._selected_message.message_id == message.message_id:
            self._details_revealer.set_reveal_child(False)
            self._selected_message = None
            return

        self._selected_message = message
        self._show_message_details(message)
        self._details_revealer.set_reveal_child(True)

    def _show_message_details(self, message: Message) -> None:
        """Populate the details panel for a message."""
        clear_children(self._details_box)

        # Separator
        sep = Gtk.Separator.new(Gtk.Orientation.HORIZONTAL)
        self._details_box.append(sep)

        # Header with sender and time
        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        sender = Gtk.Label(label=message.sender_id)
        sender.add_css_class("message-detail-sender")
        sender.set_halign(Gtk.Align.START)
        sender.set_hexpand(True)
        header.append(sender)

        time_label = Gtk.Label(label=to_local(message.created_at).strftime("%I:%M %p"))
        time_label.add_css_class("panel-muted")
        header.append(time_label)
        self._details_box.append(header)

        # Message preview (with @mention markup)
        peers = self._service.list_peers()
        markup = parse_mentions(message.body, peers)
        preview = Gtk.Label()
        preview.set_markup(markup)
        preview.add_css_class("message-body")
        preview.add_css_class("panel-muted")
        preview.set_halign(Gtk.Align.START)
        preview.set_wrap(True)
        preview.set_max_width_chars(40)
        preview.set_ellipsize(Pango.EllipsizeMode.END)
        preview.set_lines(2)
        preview.connect("activate-link", self._on_mention_clicked)
        self._details_box.append(preview)

        # Details section
        details_header = Gtk.Label(label="Details")
        details_header.add_css_class("message-detail-header")
        details_header.set_halign(Gtk.Align.START)
        details_header.set_margin_top(8)
        self._details_box.append(details_header)

        # Route / Hops
        if message.is_outgoing:
            self._details_box.append(DetailRow("Hops:", "Sent"))
        elif message.path_hops:
            route_label = Gtk.Label(label="Route:")
            route_label.add_css_class("detail-label")
            route_label.set_halign(Gtk.Align.START)
            self._details_box.append(route_label)

            all_peers = self._service.list_peers()
            sender_name = message.sender_id
            sender_peer = find_peer_for_hop(all_peers, sender_name)
            sender_prefix = (sender_name or "??")[:2].upper()
            self_key = self._service.get_self_public_key()
            self_prefix = (self_key or "")[:2].upper() or "Me"
            self_name = self._service.get_status().node_id

            path = PathVisualization(
                hops=list(reversed(message.path_hops)),
                peers=all_peers,
                arrow="\u2190",
                start=(self_prefix, self_name, None, STYLE_SELF),
                end=(sender_prefix, sender_name, sender_peer, STYLE_DEFAULT),
            )
            path.set_margin_top(4)
            path.set_min_children_per_line(
                min(len(message.path_hops) + 2, 6)
            )  # [channel-actions patch] one row
            self._details_box.append(path)
            from meshcore_console.ui_gtk.widgets.trace_view import enable_hop_targets

            enable_hop_targets(path)  # [hop-target patch] click a repeater: 'Trace to here'
        elif message.path_len == 0:
            self._details_box.append(DetailRow("Hops:", "Direct"))
        else:
            hops_text = f"{message.path_len} hop{'s' if message.path_len != 1 else ''}"
            self._details_box.append(DetailRow("Hops:", hops_text))

        # Time
        time_label = "Sent:" if message.is_outgoing else "Received:"
        time_value = to_local(message.created_at).strftime("%b %d, %Y at %I:%M %p")
        self._details_box.append(DetailRow(time_label, time_value))

        # SNR (only for incoming)
        if not message.is_outgoing and message.snr is not None:
            quality = snr_to_quality(message.snr)
            self._details_box.append(DetailRow("SNR:", f"{message.snr:.1f} dB ({quality})"))

        # RSSI (only for incoming)
        if not message.is_outgoing and message.rssi is not None:
            self._details_box.append(DetailRow("RSSI:", f"{message.rssi} dBm"))

        if not message.is_outgoing:  # [channel-actions patch] favourite + trace
            self._details_box.append(self._message_actions(message))

        # Close button
        close_btn = Gtk.Button.new_with_label("Close")
        close_btn.set_halign(Gtk.Align.END)
        close_btn.set_margin_top(8)
        close_btn.connect("clicked", self._on_close_details)
        self._details_box.append(close_btn)

    # --- [channel-actions patch] -------------------------------------------------
    # Channel messages carry only the sender's name (no key), so 'Favorite' works
    # when that name is already one of your contacts (heard from their advert).
    # 'Trace route' traces the repeaters the message came through, out to the one
    # nearest the sender and back: companions don't relay TRACE, repeaters do.
    def _message_actions(self, message: Message) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_margin_top(8)
        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.append(row)
        # [channel-reply patch] reply is the \u21a9 after each incoming message
        notes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        def note(text: str) -> None:
            lab = Gtk.Label(label=text)
            lab.add_css_class("panel-muted")
            lab.set_wrap(True)
            lab.set_xalign(0.0)
            lab.set_halign(Gtk.Align.START)
            notes.append(lab)

        contact = next(
            (
                p
                for p in self._service.list_peers()
                if not p.is_repeater and p.display_name == message.sender_id
            ),
            None,
        )
        if contact is not None:
            fav = Gtk.Button(
                label="\u2605 Unfavorite" if contact.is_favorite else "\u2606 Favorite"
            )
            fav.set_tooltip_text(
                f"Mark {contact.display_name} as a favourite under Peers \u203a Contacts"
            )
            fav.connect("clicked", self._on_message_fav_clicked, contact.peer_id)
            row.append(fav)
        else:
            note(
                f"{message.sender_id} isn't in your contacts yet: channel messages carry only a name. "
                "They'll appear (and can be favourited) once their advert is heard."
            )

        hops = [str(h) for h in reversed(message.path_hops or [])]  # our side first
        if hops and hasattr(self._service, "trace_hops"):
            results = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            trace = Gtk.Button(label="Trace route")
            trace.add_css_class("hop-trace-btn")  # [hop-target patch]
            trace.set_tooltip_text(
                "Round-trip TRACE through the repeaters this message came through, "
                "to the one nearest the sender and back: SNR for every link"
            )
            trace.connect("clicked", self._on_message_trace_clicked, hops, results, message)
            row.append(trace)
            box.append(notes)
            box.append(results)
            self._trace_widgets[message.message_id] = (trace, results)
            if message.message_id in self._message_traces_running:
                trace.set_sensitive(False)
                trace.set_label("Tracing\u2026")
            elif message.message_id in self._message_traces:
                self._show_message_trace(results, self._message_traces[message.message_id])
        else:
            if message.path_len == 0:
                note("It came directly (no repeaters), so there is no route to trace.")
            box.append(notes)
        return box

    def _on_message_reply_clicked(
        self, _btn: Gtk.Button, message: Message
    ) -> None:  # [channel-reply patch]
        """Start a reply: in a group channel, prefix the draft with @[sender] (the
        MeshCore mention format, shown as @sender); in a DM just focus the box."""
        channel = next(
            (c for c in self._service.list_channels() if c.channel_id == message.channel_id), None
        )
        is_group = channel is None or channel.kind == "group"
        text = self._entry.get_text()
        mention = f"@[{message.sender_id}] "
        if is_group and not text.startswith(mention):
            self._entry.set_text(mention + text)
        self._entry.grab_focus()
        self._entry.set_position(-1)

    def _on_message_fav_clicked(self, btn: Gtk.Button, peer_id: str) -> None:
        peer = next((p for p in self._service.list_peers() if p.peer_id == peer_id), None)
        if peer is None:
            return
        favorite = not peer.is_favorite  # decide first: the service may update this same object
        self._service.set_favorite(peer_id, favorite)
        btn.set_label("\u2605 Unfavorite" if favorite else "\u2606 Favorite")

    def _on_message_trace_clicked(
        self, btn: Gtk.Button, hops: list[str], results: Gtk.Box, message: Message
    ) -> None:
        import threading

        from meshcore_console.ui_gtk.widgets.trace_view import hops_to_target, trace_button_label

        hops = hops_to_target(btn, hops)  # [hop-target patch] only out to the picked repeater
        message_id = message.message_id

        btn.set_sensitive(False)
        btn.set_label("Tracing\u2026")
        clear_children(results)
        self._message_traces.pop(message_id, None)
        self._message_traces_running.add(message_id)
        peers = self._service.list_peers()
        target = find_peer_for_hop([p for p in peers if p.is_repeater], hops[-1])
        target_name = target.display_name if target is not None else hops[-1]

        def work() -> None:
            try:
                from meshcore_console.meshcore.trace import trace_source

                with trace_source("channels"):
                    result = self._service.trace_hops(hops)
            except Exception as exc:  # noqa: BLE001
                result = {"success": False, "reason": str(exc) or type(exc).__name__}

            def done() -> bool:
                trace = {"hops": hops, "result": result, "target": target_name}
                self._message_traces[message_id] = trace
                self._message_traces_running.discard(message_id)
                # Report to the panel showing this message now: it may have been
                # closed and reopened (a new button and box) while the trace ran.
                cur_btn, cur_results = self._trace_widgets.get(message_id, (btn, results))
                cur_btn.set_sensitive(True)
                cur_btn.set_label(trace_button_label(cur_btn))  # [hop-target patch]
                if cur_results.get_root() is None:
                    return False  # details panel is closed; shown when it reopens
                clear_children(cur_results)
                self._show_message_trace(cur_results, trace)
                return False

            GLib.idle_add(done)

        threading.Thread(target=work, daemon=True).start()

    def _show_message_trace(self, results: Gtk.Box, trace: dict) -> None:
        from meshcore_console.ui_gtk.widgets.trace_view import build_trace_view

        result = trace["result"]
        self_key = self._service.get_self_public_key() or ""
        results.append(
            build_trace_view(
                result,
                self._service.list_peers(),
                target=trace["target"],
                self_label=f"{self._service.get_status().node_id} ({self_key[:2].upper() or 'me'})",
                spreading_factor=self._service.get_settings().spreading_factor,
                compact=True,
            )
        )
        if not result.get("success") and not result.get("busy"):  # [find-break patch]
            from meshcore_console.ui_gtk.widgets.trace_view import find_break_widget

            results.append(find_break_widget(self._service, trace["hops"], "channels"))

    def _on_mention_clicked(self, _label: Gtk.Label, uri: str) -> bool:
        """Handle clicks on @mention links — navigate to the peer."""
        logger.debug("UI: mention clicked uri=%s", uri)
        if not uri.startswith("mention:"):
            return False
        peer_id = uri[len("mention:") :]
        navigate(self, "peers", ("select_peer", peer_id))
        return True

    def close_active_detail(self) -> bool:
        """Close the details panel if open. Returns True if something was closed."""
        if self._details_revealer.get_reveal_child():
            self._details_revealer.set_reveal_child(False)
            self._selected_message = None
            return True
        return False

    def get_default_focus(self) -> Gtk.Widget:
        """Return the widget that should receive focus when this view is shown."""
        return self._entry

    def _on_close_details(self, _button: Gtk.Button) -> None:
        logger.debug("UI: close message details")
        self._details_revealer.set_reveal_child(False)
        self._selected_message = None

    def _on_message_key(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        """Navigate between message bubbles with Up/Down arrows."""
        if keyval not in (Gdk.KEY_Up, Gdk.KEY_Down):
            return False

        # Find the currently focused bubble
        focus = self.get_root()
        if focus is not None:
            focus = focus.get_focus()
        if focus is None:
            return False

        # Walk up to the MessageBubble container (the Gtk.Box subclass)
        current = (
            focus.get_ancestor(MessageBubble) if not isinstance(focus, MessageBubble) else focus
        )
        if current is None:
            # No bubble focused — focus the first/last one
            child = (
                self._message_box.get_last_child()
                if keyval == Gdk.KEY_Up
                else self._message_box.get_first_child()
            )
            while child is not None:
                if isinstance(child, MessageBubble):
                    # Focus the button inside the bubble
                    btn = child.get_first_child()
                    while btn is not None:
                        if isinstance(btn, Gtk.Button):
                            btn.grab_focus()
                            return True
                        btn = btn.get_next_sibling()
                child = (
                    child.get_next_sibling() if keyval == Gdk.KEY_Down else child.get_prev_sibling()
                )
            return False

        # Move to next/previous bubble
        sibling = current.get_prev_sibling() if keyval == Gdk.KEY_Up else current.get_next_sibling()
        while sibling is not None:
            if isinstance(sibling, MessageBubble):
                btn = sibling.get_first_child()
                while btn is not None:
                    if isinstance(btn, Gtk.Button):
                        btn.grab_focus()
                        return True
                    btn = btn.get_next_sibling()
            sibling = (
                sibling.get_prev_sibling() if keyval == Gdk.KEY_Up else sibling.get_next_sibling()
            )
        return False

    def _on_channel_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        channel_id = getattr(row, "channel_id", None)
        if not channel_id:
            return
        logger.debug("UI: channel selected channel_id=%s", channel_id)
        self._selected_channel_id = channel_id
        self._update_thread_title(channel_id)
        self._reload_messages()
        self._service.mark_channel_read(channel_id)
        self._update_channel_unread_display(channel_id, 0)

    def _update_channel_unread_display(self, channel_id: str, count: int) -> None:
        """Update the unread label in the sidebar without rebuilding the channel list."""
        idx = 0
        row = self._channel_list.get_row_at_index(idx)
        while row is not None:
            if getattr(row, "channel_id", None) == channel_id:
                body = row.get_child()
                if body is not None:
                    # The body box has: [title_label, meta_label]
                    child = body.get_first_child()
                    if child is not None:
                        meta = child.get_next_sibling()
                        if isinstance(meta, Gtk.Label):
                            meta.set_text(f"{count} unread")
                return
            idx += 1
            row = self._channel_list.get_row_at_index(idx)

    def _on_channel_right_click(
        self,
        gesture: Gtk.GestureClick,
        _n_press: int,
        x: float,
        y: float,
    ) -> None:
        """Show context menu on right-click for channel actions."""
        row = gesture.get_widget()  # [leak-fix patch]
        channel_id = getattr(row, "channel_id", None)
        logger.debug("UI: channel right-click channel_id=%s", channel_id)
        if not channel_id:
            return

        channel = next(
            (c for c in self._service.list_channels() if c.channel_id == channel_id), None
        )
        is_group = channel is not None and channel.kind == "group"
        can_remove = channel_id != "public"
        if not is_group and not can_remove:
            return

        action_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        popover = Gtk.Popover.new()
        popover.set_child(action_box)

        if is_group:
            scope_btn = Gtk.Button.new_with_label("Set region scope")
            scope_btn.add_css_class("flat")
            scope_btn.connect("clicked", self._on_set_region_scope_clicked, channel_id, popover)
            action_box.append(scope_btn)

        if can_remove:
            remove_btn = Gtk.Button.new_with_label("Remove channel")
            remove_btn.add_css_class("flat")
            remove_btn.connect("clicked", self._on_remove_channel_clicked, channel_id, popover)
            action_box.append(remove_btn)

        popover.set_parent(row)
        popover.set_position(Gtk.PositionType.RIGHT)
        popover.set_pointing_to(Gdk.Rectangle())
        popover.popup()

    def _on_remove_channel_clicked(
        self, _button: Gtk.Button, channel_id: str, popover: Gtk.Popover
    ) -> None:
        """Show confirmation dialog before removing a channel."""
        logger.debug("UI: remove channel clicked channel_id=%s", channel_id)
        popover.popdown()

        display_name = self._get_channel_display_name(channel_id)
        dialog = build_alert_dialog(
            self.get_root(),
            f"Remove {display_name}?",
            "This will remove the channel and all its messages. This cannot be undone.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_remove_confirmed, channel_id)
        present_dialog(dialog, self.get_root())

    def _on_remove_confirmed(
        self, _dialog: Adw.AlertDialog, response: str, channel_id: str
    ) -> None:
        """Handle confirmation dialog response."""
        logger.debug("UI: remove confirmed response=%s channel_id=%s", response, channel_id)
        if response != "remove":
            return
        if self._service.remove_channel(channel_id):
            # Switch to #public if we removed the currently selected channel
            if self._selected_channel_id == channel_id:
                self._selected_channel_id = "public"
            self._reload_channels()

    def _on_set_region_scope_clicked(
        self, _button: Gtk.Button, channel_id: str, popover: Gtk.Popover
    ) -> None:
        """Show a dialog to set or clear the region scope for a channel."""
        logger.debug("UI: set region scope clicked channel_id=%s", channel_id)
        popover.popdown()

        display_name = self._get_channel_display_name(channel_id)
        current = self._service.get_channel_region_scope(channel_id) or ""
        dialog = build_alert_dialog(
            self.get_root(),
            f"Region scope for {display_name}",
            "Repeaters that filter by region only forward messages with a "
            "matching scope. Leave empty to use the default scope from Settings.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("set", "Set")
        dialog.set_response_appearance("set", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("set")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry.new()
        entry.set_placeholder_text("#region")
        entry.set_text(current)
        entry.set_hexpand(True)
        entry.set_margin_start(12)
        entry.set_margin_end(12)
        entry.set_margin_top(8)
        entry.set_margin_bottom(8)
        entry.connect("activate", lambda _e: activate_dialog_response(dialog, "set"))

        dialog.set_extra_child(entry)
        dialog.connect("response", self._on_region_scope_response, channel_id, entry)
        present_dialog(dialog, self.get_root())
        entry.grab_focus()

    def _on_region_scope_response(
        self, _dialog: Adw.AlertDialog, response: str, channel_id: str, entry: Gtk.Entry
    ) -> None:
        if response != "set":
            return
        text = entry.get_text().strip()
        logger.debug("UI: region scope set channel_id=%s scope=%s", channel_id, text or None)
        try:
            self._service.set_channel_region_scope(channel_id, text or None)
        except ValueError as exc:
            # Nothing is persisted: a scope the radio cannot hash would break
            # every send on this channel.
            logger.warning("Invalid region scope %r: %s", text, exc)
            error = build_alert_dialog(self.get_root(), "Invalid region scope", str(exc))
            error.add_response("ok", "OK")
            error.set_default_response("ok")
            error.set_close_response("ok")
            present_dialog(error, self.get_root())

    def _on_add_channel_clicked(self, _button: Gtk.Button) -> None:
        """Show a dialog to add a hashtag channel by name, optionally with a
        private secret key (issue #101)."""
        logger.debug("UI: add channel clicked")
        dialog = build_alert_dialog(
            self.get_root(),
            "Add Channel",
            "Leave the key empty for a public hashtag channel, or paste the "
            "channel's 32-character secret to join a private one.",
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("add", "Add")
        dialog.set_response_appearance("add", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("add")
        dialog.set_close_response("cancel")

        entry = Gtk.Entry.new()
        entry.set_placeholder_text("channel-name")

        prefix = Gtk.Label(label="#")
        prefix.add_css_class("panel-muted")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        row.set_margin_start(12)
        row.set_margin_end(12)
        row.set_margin_top(8)
        row.set_margin_bottom(8)
        row.append(prefix)
        row.append(entry)
        entry.set_hexpand(True)
        entry.connect("activate", lambda _e: activate_dialog_response(dialog, "add"))

        secret_entry = Gtk.Entry.new()
        secret_entry.set_placeholder_text("secret key (optional)")
        secret_entry.set_visibility(False)
        secret_entry.set_input_purpose(Gtk.InputPurpose.PASSWORD)
        secret_entry.set_margin_start(12)
        secret_entry.set_margin_end(12)
        secret_entry.set_margin_bottom(8)
        secret_entry.connect("activate", lambda _e: activate_dialog_response(dialog, "add"))

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        box.append(row)
        box.append(secret_entry)

        dialog.set_extra_child(box)
        dialog.connect("response", self._on_add_channel_response, entry, secret_entry)
        present_dialog(dialog, self.get_root())
        entry.grab_focus()

    def _on_add_channel_response(
        self,
        _dialog: Adw.AlertDialog,
        response: str,
        entry: Gtk.Entry,
        secret_entry: Gtk.Entry,
    ) -> None:
        if response != "add":
            return
        raw = entry.get_text().strip().lstrip("#").strip()
        if not raw:
            return
        channel_id = raw.lower()
        display_name = f"#{channel_id}"
        secret = secret_entry.get_text().strip()
        if secret:
            # Private channel: store the supplied PSK verbatim (issue #101).
            try:
                self._service.import_channel(channel_id, display_name, secret)
            except ValueError as exc:
                logger.warning("Invalid channel secret: %s", exc)
                error = build_alert_dialog(self.get_root(), "Invalid channel secret", str(exc))
                error.add_response("ok", "OK")
                error.set_default_response("ok")
                error.set_close_response("ok")
                present_dialog(error, self.get_root())
                return
        else:
            self._service.ensure_channel(channel_id, display_name)
        self._selected_channel_id = channel_id
        self._reload_channels()

    def _get_channel_display_name(self, channel_id: str) -> str:
        """Return the display name for a channel, falling back to channel_id."""
        channels = self._service.list_channels()
        for ch in channels:
            if ch.channel_id == channel_id:
                return ch.display_name
        return channel_id

    def _update_thread_title(self, channel_id: str) -> None:
        self._thread_title.set_text(self._get_channel_display_name(channel_id))

    def _on_send(self, *_args: object) -> None:
        from meshcore_console.ui_gtk.helpers import capitalize_first  # [capitalize patch]

        body = capitalize_first(self._entry.get_text().strip())
        logger.debug(
            "UI: send clicked channel=%s body_len=%d", self._selected_channel_id, len(body)
        )
        if not body:
            self._send_status.set_text("Enter a message before sending.")
            return
        try:
            self._service.send_message(peer_id=self._selected_channel_id, body=body)
        except Exception as exc:  # noqa: BLE001
            logger.error("Send failed: %s", exc)
            self._send_status.set_text(f"Send failed: {exc}")
            return

        display = self._get_channel_display_name(self._selected_channel_id)
        self._entry.set_text("")
        self._send_status.set_text(f"Sent to {display}")
        self._reload_messages()

    def select_channel(self, channel_id: str) -> None:
        """Select a channel programmatically (for direct messaging from peers view)."""
        # Ensure the channel exists in the service before trying to select it
        channel = self._service.ensure_channel(channel_id)

        # Use the normalized channel_id (lowercase for DMs)
        self._selected_channel_id = channel.channel_id

        # Reload channels to include the newly-ensured channel, then select it
        self._reload_channels()
        self._update_thread_title(channel.channel_id)
        self._reload_messages()
        self._service.mark_channel_read(channel.channel_id)
        self._update_channel_unread_display(channel.channel_id, 0)
