from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from datetime import UTC, datetime
from typing import Callable
from uuid import uuid4

from meshcore_console.core.enums import EventType, PayloadType
from meshcore_console.core.models import Channel, DeviceStatus, Message, Peer, RepeaterLoginState
from meshcore_console.core.radio import rssi_to_signal_percent
from meshcore_console.core.services import MeshcoreService
from meshcore_console.core.types import MeshEventDict, SendResultDict
from meshcore_console.meshcore.channel_db import (
    ChannelDatabase,
    normalize_channel_name,
    normalize_channel_secret,
)
from meshcore_console.meshcore.region import normalize_region_scope
from meshcore_console.meshcore.config import runtime_config_from_settings
from meshcore_console.meshcore.db import open_db
from meshcore_console.meshcore.logging_setup import install_radio_error_handler
from meshcore_console.meshcore.packet_codec import repair_utf8
from meshcore_console.meshcore.packet_store import PacketStore
from meshcore_console.meshcore.repeater_store import RepeaterPasswordStore
from meshcore_console.meshcore.session import OpenHopCoreSession
from meshcore_console.meshcore.settings import MeshcoreSettings, expired_repeaters
from meshcore_console.meshcore.settings_store import SettingsStore
from meshcore_console.meshcore.state_store import MessageStore, PeerStore, UIChannelStore
from meshcore_console.platform.gps import GpsProvider, create_gps_provider

logger = logging.getLogger(__name__)

_EXPIRY_CHECK_SECONDS = 600  # how often poll_events looks for expired repeaters

_ROUTING_FIELDS = ("path_hops", "path_len", "snr", "rssi")


def _propagate_routing_fields(packet_data: dict, handler_data: dict) -> None:
    for key in _ROUTING_FIELDS:
        val = packet_data.get(key)
        if val is not None and handler_data.get(key) is None:
            handler_data[key] = list(val) if isinstance(val, list) else val


ROOM_LIVE_WINDOW_S = 600


def room_post_time(ts: int, now: datetime) -> datetime:
    """When to file a post the room pushed at its own clock time *ts*.

    A live post (room time within ROOM_LIVE_WINDOW_S of ours, or ahead of it)
    is filed at *now*, on our clock like our own posts, so a room's reply never
    sorts above the post it answers when the room's clock runs slow. Older
    history pushed after a login keeps the room's time."""
    if ts <= 1_600_000_000:
        return now
    room = datetime.fromtimestamp(ts, UTC)
    if (now - room).total_seconds() < ROOM_LIVE_WINDOW_S:
        return now
    return room


class MeshcoreClient(MeshcoreService):
    """openhop_core-backed adapter for the UI layer."""

    def __init__(
        self,
        node_name: str = "uconsole-node",
        session: OpenHopCoreSession | None = None,
        *,
        require_openhop: bool = True,
        settings_store: SettingsStore | None = None,
        packet_store: PacketStore | None = None,
        message_store: MessageStore | None = None,
        peer_store: PeerStore | None = None,
        channel_store: UIChannelStore | None = None,
        gps_provider: GpsProvider | None = None,
    ) -> None:
        self._connected = False
        self._event_notify: Callable[[], None] | None = None
        self._event_buffer: list[MeshEventDict] = []
        self._event_history: list[MeshEventDict] = []
        # Cross-batch queues for enriching packet events with handler data.
        # The raw packet callback fires before handler decryption, so these
        # hold packet data dicts until the corresponding handler event arrives.
        self._unenriched_grp: deque[dict] = deque(maxlen=20)
        self._unenriched_txt: deque[dict] = deque(maxlen=20)
        self._db = open_db()
        self._settings_store = settings_store or SettingsStore(self._db)
        self._packet_store = packet_store or PacketStore(self._db)
        self._message_store = message_store or MessageStore(self._db)
        self._peer_store = peer_store or PeerStore(self._db)
        self._channel_store = channel_store or UIChannelStore(self._db)
        self._repeater_password_store = RepeaterPasswordStore(self._db)
        from meshcore_console.meshcore.repeater_stats import open_sample_store

        self._repeater_samples = open_sample_store()  # [repeater-stats patch]
        from meshcore_console.meshcore import activity_log  # [persist patch]

        activity_log.ACTIVITY.attach_store(self._repeater_samples)
        self._channel_secrets = ChannelDatabase(self._db)
        self._repeater_sessions: dict[str, RepeaterLoginState] = {}
        self._room_sessions: dict[str, dict] = {}
        self._room_relogin_lock = threading.Lock()
        # Load persisted state
        self._messages: list[Message] = self._message_store.get_all()
        self._channels: dict[str, Channel] = self._channel_store.get_all()
        self._peers: dict[str, Peer] = self._peer_store.get_all()
        self._advert_features: dict[str, int | None] = {}  # [pces patch] pubkey -> advert feature 1
        from meshcore_console.meshcore import airtime_policy as _ap
        from meshcore_console.meshcore.pces_auto import PcesAuto

        self._pces_auto = PcesAuto(self)  # [pces patch] automatic queries
        _ap.ROUTE_FORGOTTEN_LISTENERS.append(self._on_route_forgotten)
        _ap.ROUTE_FORGOTTEN_LISTENERS.append(self._pces_auto.route_failed)
        try:  # [pces patch] PCES servers seen before this start
            self._advert_features.update(self._repeater_samples.pces_features())
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not load PCES servers: %s", exc)
        try:  # [rooms patch] node types are kept beside the app's peers table
            _types = self._repeater_samples.node_types()
            for _p in self._peers.values():
                if _p.public_key:
                    _p.node_type = _types.get(_p.public_key.lower())
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not load node types: %s", exc)
        self._sync_channel_secrets_to_ui()
        self._settings = self._settings_store.load()
        if node_name != "uconsole-node":
            self._settings.node_name = node_name
        # Built after the settings load so the configured gps_device takes effect.
        self._gps_provider_injected = gps_provider is not None
        self._gps_provider = gps_provider or create_gps_provider(
            serial_port=self._settings.gps_device
        )
        self._session = session if session is not None else self._new_session()
        self._config = runtime_config_from_settings(self._settings)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None

        if require_openhop:
            try:
                import openhop_core  # noqa: F401

                self._openhop_available = True
            except ImportError:
                self._openhop_available = False
        else:
            self._openhop_available = True

        self._radio_error_handler = install_radio_error_handler(self._on_radio_error)

    def _sync_channel_secrets_to_ui(self) -> None:
        """Ensure every channel secret has a corresponding UI channel entry."""
        for row in self._channel_secrets.get_channels():
            original_name = row["name"]  # Preserve original case for openhop_core
            channel_id = original_name.lower()
            if channel_id not in self._channels:
                channel = Channel(
                    channel_id=channel_id,
                    display_name=f"#{original_name}",
                    unread_count=0,
                )
                self._channels[channel_id] = channel
                self._channel_store.add_or_update(channel)

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Start a persistent event loop in a background thread if needed."""
        if self._loop is not None and self._loop.is_running():
            return self._loop
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True, name="meshcore-aio")
        thread.start()
        self._loop = loop
        self._loop_thread = thread
        return loop

    def _run_async(self, coro: object, *, timeout: float | None = None) -> object:
        """Submit a coroutine to the persistent loop and block for its result."""
        loop = self._ensure_loop()
        if timeout is not None:
            coro = asyncio.wait_for(coro, timeout=timeout)  # type: ignore[arg-type]
        future = asyncio.run_coroutine_threadsafe(coro, loop)  # type: ignore[arg-type]
        return future.result()

    def _shutdown_loop(self) -> None:
        """Stop the persistent event loop and join the thread."""
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=3.0)
        if self._loop is not None:
            self._loop.close()
        self._loop = None
        self._loop_thread = None

    def connect(self) -> None:
        if not self._openhop_available:
            raise RuntimeError(
                "openhop_core is not installed. Run in mock mode or install openhop_core."
            )
        runtime_connected = bool(self._session.status().get("connected"))
        if self._connected and runtime_connected:
            return
        if self._connected and not runtime_connected:
            self._connected = False

        # Pre-flight: detect conflicting services / busy hardware before
        # touching openhop_core (which calls sys.exit on GPIO failures).
        from meshcore_console.platform.conflicts import ConflictError, run_preflight_checks

        hardware = self._config.hardware
        if hardware is not None:
            report = run_preflight_checks(hardware)
            if report.has_conflicts:
                raise ConflictError(report)

        try:
            self._run_async(self._session.start(), timeout=8.0)
        except SystemExit as exc:
            # openhop_core calls sys.exit() on fatal GPIO errors.  Convert to
            # RuntimeError so the UI can show the failure instead of crashing.
            self._session = self._new_session()
            self._connected = False
            raise RuntimeError(f"Radio hardware init failed (exit code {exc.code})") from exc
        except Exception:
            # Recover from partial startup by creating a clean session for next attempt.
            self._session = self._new_session()
            self._connected = False
            raise
        self._connected = True
        self._session.set_is_favorite_fn(self._is_peer_favorite)
        self._session.set_telemetry_data_fn(self._get_local_telemetry)
        self._seed_contact_book()
        try:  # [pces patch] routes through relays with a PCES route
            self.pces_apply_hybrids()
        except Exception:  # noqa: BLE001
            logger.exception("hybrid routes not applied at start")
        self._gps_provider.start()
        self._append_event(
            {"type": EventType.SESSION_CONNECTED, "data": {"node_name": self._settings.node_name}}
        )
        # A fresh radio session has no room logins: get them back once the
        # radio has settled.
        relogin = threading.Timer(15.0, self.relogin_rooms)
        relogin.daemon = True
        relogin.start()

    def disconnect(self) -> None:
        runtime_connected = bool(self._session.status().get("connected"))
        if self._connected or runtime_connected:
            try:
                self._run_async(self._session.stop(), timeout=10.0)
            except (TimeoutError, RuntimeError):
                pass
            finally:
                # Always rotate to a fresh session after disconnect to avoid stale IRQ state.
                self._session = self._new_session()
                self._shutdown_loop()
        self._connected = False
        self._repeater_sessions.clear()
        self._room_sessions.clear()  # the rooms stop pushing to us; relogin on connect
        self._gps_provider.stop()
        self._append_event(
            {
                "type": EventType.SESSION_DISCONNECTED,
                "data": {"node_name": self._settings.node_name},
            }
        )

    def get_status(self) -> DeviceStatus:
        runtime = self._session.status()
        return DeviceStatus(
            node_id=runtime["node_name"],
            connected=self._connected,
            rssi=None,
            battery_percent=None,
            last_seen=datetime.now(UTC),
        )

    def list_peers(self) -> list[Peer]:
        return sorted(self._peers.values(), key=lambda p: p.display_name)

    def list_messages(self, limit: int = 50) -> list[Message]:
        return self._messages[-limit:]

    def list_channels(self) -> list[Channel]:
        if not self._channels:
            channel = Channel(channel_id="public", display_name="#public", unread_count=0)
            self._channels["public"] = channel
            self._channel_store.add_or_update(channel)
        return sorted(
            (
                c for c in self._channels.values() if c.kind != "room"
            ),  # [room-chat patch] rooms have their own tab
            key=lambda c: c.display_name.lower(),
        )

    def ensure_channel(self, channel_id: str, display_name: str | None = None) -> Channel:
        """Ensure a channel exists, creating it if necessary."""
        is_group = (
            channel_id == "public"
            or channel_id.startswith("#")
            or (display_name is not None and display_name.startswith("#"))
        )
        # DM channel IDs are always lowercase for consistency
        normalized_id = channel_id if is_group else channel_id.lower()
        if normalized_id in self._channels:
            return self._channels[normalized_id]
        channel = Channel(
            channel_id=normalized_id,
            display_name=display_name or (f"#{channel_id}" if is_group else channel_id),
            unread_count=0,
            peer_name=channel_id if not is_group else None,
            kind="group" if is_group else "dm",
        )
        self._channels[normalized_id] = channel
        self._channel_store.add_or_update(channel)
        if is_group:
            # Hashtag channels need a row in channel_secrets or openhop_core cannot
            # encrypt for them at send time and cannot match them at receive
            # time (issue #81).
            self._ensure_channel_secret(channel)
        return channel

    def import_channel(self, channel_id: str, display_name: str, secret: str) -> Channel:
        """Create a private channel with an explicit PSK (issue #101).

        Unlike ``ensure_channel``, which derives the deterministic hashtag
        secret, this stores the caller-supplied key verbatim so the channel is
        only readable by nodes holding the same secret. The secret is validated
        and normalized (32 hex chars) before anything is written.
        """
        clean_secret = normalize_channel_secret(secret)
        name = normalize_channel_name(display_name or channel_id)
        if not name:
            raise ValueError("Channel name is required")
        if name == "public":
            # The Public channel's shared secret is fixed by the MeshCore spec;
            # overwriting it would silently split the network for this node.
            raise ValueError("The Public channel secret cannot be replaced")
        existing = self._channels.get(name)
        if existing is not None and existing.kind == "dm":
            # A private channel and a DM would share one conversation ID, and
            # replies would silently follow the older channel's kind — a
            # private reply could then broadcast to the group (or vice versa).
            raise ValueError(
                f"A direct message named '{name}' already exists; choose a different channel name"
            )
        # The secrets table's primary key is case-sensitive while lookups are
        # not, so re-importing a channel stored under a different casing (e.g.
        # 'Emergency' via the CLI) must update that row instead of inserting a
        # second one the sender may never pick.
        stored_name = self._channel_secrets.resolve_name(name) or name
        self._channel_secrets.add_channel(stored_name, clean_secret)
        channel = Channel(
            channel_id=name,
            display_name=f"#{name}",
            unread_count=0,
            kind="group",
        )
        self._channels[name] = channel
        self._channel_store.add_or_update(channel)
        return channel

    def _ensure_channel_secret(self, channel: Channel) -> str:
        """Ensure a group channel has a secret, and return its on-the-wire name."""
        name = channel.display_name.lstrip("#") or channel.channel_id
        self._channel_secrets.ensure_channel_secret(name)
        # openhop_core matches channels_config by exact name, so send with the name
        # as stored ("Public"), not the UI display name ("#public").
        return self._channel_secrets.resolve_name(name) or name

    def list_messages_for_channel(self, channel_id: str, limit: int = 50) -> list[Message]:
        filtered = [m for m in self._messages if m.channel_id == channel_id]
        return filtered[-limit:]

    def remove_channel(self, channel_id: str) -> bool:
        """Remove a channel and its messages. Returns False if channel cannot be removed."""
        if channel_id == "public":
            return False
        removed = self._channels.pop(channel_id, None)
        if removed is not None and removed.kind == "group":
            # Only derived hashtag secrets are dropped; an imported secret is
            # not recoverable, so it outlives the channel entry (issue #81).
            name = removed.display_name.lstrip("#") or removed.channel_id
            self._channel_secrets.remove_derived_secret(name)
        self._messages = [m for m in self._messages if m.channel_id != channel_id]
        self._channel_store.remove(channel_id)
        self._message_store.remove_for_channel(channel_id)
        return True

    def mark_channel_read(self, channel_id: str) -> None:
        if channel_id in self._channels:
            self._channels[channel_id].unread_count = 0
            self._channel_store.reset_unread(channel_id)

    def get_channel_region_scope(self, channel_id: str) -> str | None:
        """Return the region scope for a group channel, or None if unset."""
        channel = self._channels.get(channel_id)
        if channel is None or channel.kind != "group":
            return None
        name = channel.display_name.lstrip("#") or channel.channel_id
        return self._channel_secrets.get_region_scope(name)

    def set_channel_region_scope(self, channel_id: str, scope: str | None) -> None:
        """Set or clear the region scope for a group channel."""
        channel = self._channels.get(channel_id)
        if channel is None or channel.kind != "group":
            return
        name = self._ensure_channel_secret(channel)
        self._channel_secrets.set_region_scope(name, normalize_region_scope(scope))

    def send_message(self, peer_id: str, body: str) -> Message:
        if not self._connected:
            self.connect()

        # Look up existing channel to determine kind; fall back to string heuristic
        # for channels not yet in the store (e.g. first DM send).
        existing = self._channels.get(peer_id.lower()) or self._channels.get(peer_id)
        if existing is not None:
            is_group = existing.kind == "group"
        else:
            is_group = peer_id == "public" or peer_id.startswith("#")
        # DM channel IDs are always lowercase to match _process_message_event
        channel_id = peer_id if is_group else peer_id.lower()
        if channel_id not in self._channels:
            display = f"#{channel_id}" if is_group else peer_id
            channel = Channel(
                channel_id=channel_id,
                display_name=display,
                peer_name=peer_id if not is_group else None,
                kind="group" if is_group else "dm",
            )
            self._channels[channel_id] = channel
            self._channel_store.add_or_update(channel)

        if is_group:
            # Ensure a secret exists and resolve the name openhop_core knows the
            # channel by. Done on every send, not just for newly created
            # channels, so a channel that predates issue #81 is repaired too.
            channel_name = self._ensure_channel_secret(self._channels[channel_id])
            region_scope = self._channel_secrets.get_region_scope(channel_name)
            self._run_async(
                self._session.send_group_text(
                    channel_name=channel_name, message=body, region_scope=region_scope
                )
            )
        else:
            # Use the original-case peer name from the channel so openhop_core
            # can find the contact in the contact book (case-sensitive lookup).
            channel = self._channels.get(channel_id)
            resolved_name = (channel.peer_name or channel.display_name) if channel else peer_id
            self._run_async(self._session.send_text(peer_name=resolved_name, message=body))
        message = Message(
            message_id=str(uuid4()),
            sender_id=self._settings.node_name,
            body=body,
            channel_id=channel_id,
            created_at=datetime.now(UTC),
            is_outgoing=True,
        )
        self._messages.append(message)
        self._message_store.append(message)
        self._append_event(
            {
                "type": EventType.MESSAGE_SENT,
                "data": {
                    "peer_id": peer_id,
                    "channel_id": channel_id,
                    "body": body,
                    "at": message.created_at.isoformat(),
                },
            }
        )
        return message

    def send_advert(self, name: str | None = None, *, route_type: str = "flood") -> SendResultDict:
        if not self._connected:
            self.connect()
        lat, lon = 0.0, 0.0
        if self._settings.share_position:
            pos = self._resolve_position()
            if pos:
                lat, lon = pos
        result = self._run_async(
            self._session.send_advert(name=name, lat=lat, lon=lon, route_type=route_type)
        )
        self._append_event(
            {
                "type": EventType.ADVERT_SENT,
                "data": {
                    "name": name or self._settings.node_name,
                    "route_type": route_type,
                    "success": bool(result.get("success")),
                    "tx_metadata": result.get("tx_metadata"),
                },
            }
        )
        return result

    def poll_events(self, limit: int = 50) -> list[MeshEventDict]:
        events: list[MeshEventDict] = []
        try:
            drained = self._session.drain_events(max_items=limit)
            if isinstance(drained, list):
                events.extend(drained)
        except (RuntimeError, OSError) as exc:
            logger.debug("drain_events error: %s", exc)
        if self._event_buffer:
            events.extend(self._event_buffer)
            self._event_buffer.clear()

        self._maybe_expire_repeaters()

        # Enrich packet events with sender names before processing/persisting
        self._enrich_sender_names(events)

        for event in events:
            self._append_history(event)
            self._process_event_for_peers(event)
            self._record_heard_sample(event)  # [repeater-stats patch]
            # Persist packet events to state storage
            if event.get("type") in (EventType.PACKET, EventType.RAW_PACKET):
                try:
                    self._packet_store.append(event)
                except OSError as exc:
                    # Log but don't let storage failures break event processing
                    logger.warning("packet_store error: %s: %s", type(exc).__name__, exc)

        if len(events) > limit:
            return events[-limit:]
        return events

    def _build_peer_lookup(self) -> dict[str, str]:
        """Build a reverse lookup from peer_id/pubkey to display_name."""
        lookup: dict[str, str] = {}
        for peer in self._peers.values():
            if peer.peer_id:
                lookup[peer.peer_id] = peer.display_name
            if peer.public_key:
                lookup[peer.public_key] = peer.display_name
                # Also index by truncated key (sender_id is often first 16 hex chars)
                if len(peer.public_key) > 16:
                    lookup[peer.public_key[:16]] = peer.display_name
        return lookup

    def _enrich_sender_names(self, events: list[MeshEventDict]) -> None:
        """Best-effort enrichment of packet events for the analyzer display.

        openhop_core's raw packet callback fires *before* handler processing, so
        ``packet`` events often lack sender_name (and GRP_TXT/TXT_MSG lack
        channel_name / payload_text).  We try two strategies:

        1. Peer-registry lookup — matches sender_id / sender_pubkey to a
           known peer display name.
        2. Handler-event correlation — when a handler event
           (mesh.channel.message.new / mesh.message.new) arrives (possibly in
           a later poll batch), we propagate its fields back to the packet
           event.  The unenriched queues persist across batches so the
           correlation works even when the handler event is drained separately.

        This is best-effort for display only — message routing uses handler
        events directly (see _process_event_for_peers).
        """
        peer_lookup = self._build_peer_lookup()

        for event in events:
            event_type = event.get("type", "")
            data = event.get("data")
            if not isinstance(data, dict):
                continue

            if event_type in (EventType.PACKET, EventType.RAW_PACKET):
                if not data.get("sender_name"):
                    resolved = self._resolve_sender_from_peers(data, peer_lookup)
                    if resolved:
                        data["sender_name"] = resolved

                # Only queue "packet" events (not "raw_packet") for handler
                # correlation — both are emitted per packet, but we only need
                # one enriched copy.
                if event_type == EventType.PACKET:
                    payload_type = data.get("payload_type_name", "")
                    if payload_type == PayloadType.GRP_TXT and not data.get("channel_name"):
                        self._unenriched_grp.append(data)
                    elif payload_type == PayloadType.TXT_MSG and not data.get("sender_name"):
                        self._unenriched_txt.append(data)

            elif event_type == EventType.MESH_CHANNEL_MESSAGE_NEW:
                if self._unenriched_grp:
                    target = self._unenriched_grp.popleft()
                    updates: dict[str, str] = {}
                    sender = data.get("sender_name") or data.get("peer_name")
                    if sender and not target.get("sender_name"):
                        target["sender_name"] = repair_utf8(str(sender))
                        updates["sender_name"] = target["sender_name"]
                    channel = data.get("channel_name")
                    if channel:
                        target["channel_name"] = str(channel)
                        updates["channel_name"] = target["channel_name"]
                    msg_text = data.get("message_text")
                    if msg_text and not target.get("payload_text"):
                        target["payload_text"] = str(msg_text)
                        updates["payload_text"] = target["payload_text"]
                    if updates:
                        packet_hash = target.get("packet_hash")
                        if packet_hash:
                            self._packet_store.update_by_hash(packet_hash, updates)
                    _propagate_routing_fields(target, data)

            elif event_type == EventType.MESH_MESSAGE_NEW:
                if self._unenriched_txt:
                    target = self._unenriched_txt.popleft()
                    sender = data.get("sender_name") or data.get("peer_name")
                    if sender:
                        target["sender_name"] = repair_utf8(str(sender))
                        packet_hash = target.get("packet_hash")
                        if packet_hash:
                            self._packet_store.update_by_hash(
                                packet_hash, {"sender_name": target["sender_name"]}
                            )
                    _propagate_routing_fields(target, data)

    def _enrich_stored_sender_names(self, events: list[MeshEventDict]) -> None:
        """Enrich stored packet events with sender names from the peer registry."""
        peer_lookup = self._build_peer_lookup()
        for event in events:
            data = event.get("data")
            if isinstance(data, dict) and not data.get("sender_name"):
                resolved = self._resolve_sender_from_peers(data, peer_lookup)
                if resolved:
                    data["sender_name"] = resolved

    @staticmethod
    def _resolve_sender_from_peers(data: dict, peer_lookup: dict[str, str]) -> str | None:
        """Try to resolve sender_name from peer lookup using sender_id or sender_pubkey."""
        sender_id = data.get("sender_id")
        if sender_id and sender_id in peer_lookup:
            return peer_lookup[sender_id]
        sender_pubkey = data.get("sender_pubkey")
        if sender_pubkey and sender_pubkey in peer_lookup:
            return peer_lookup[sender_pubkey]
        return None

    def _process_event_for_peers(self, event: MeshEventDict) -> None:
        """Extract peer info from events and update the peers list."""
        event_type = event.get("type", "")
        data = event.get("data")
        if not isinstance(data, dict):
            return

        # raw_packet events are for the analyzer only — skip peer/message processing
        # to avoid double-processing (each packet produces both "packet" and "raw_packet").
        if event_type == EventType.RAW_PACKET:
            return

        payload_type_name = data.get("payload_type_name", "")

        # Check for ADVERT packets to add new peers
        if payload_type_name == PayloadType.ADVERT or event_type in (
            EventType.CONTACT_RECEIVED,
            EventType.ADVERT_RECEIVED,
            EventType.MESH_CONTACT_NEW,
            EventType.MESH_NODE_DISCOVERED,
        ):
            self._process_advert_event(data)

        # Check for incoming messages.
        # For encrypted types (GRP_TXT, TXT_MSG) the "packet" event arrives
        # before decryption — it has no usable text or channel info.  Only the
        # handler events (mesh.channel.message.new / mesh.message.new) carry
        # the decrypted content, so we route messages exclusively from those.
        if event_type in (EventType.MESH_CHANNEL_MESSAGE_NEW, EventType.MESH_MESSAGE_NEW):
            self._process_message_event(data, event_type=event_type)

    def _process_advert_event(self, data: MeshEventDict) -> None:
        """Process an advert event and update or create peer."""
        peer_name = (
            data.get("sender_name")
            or data.get("advert_name")
            or data.get("peer_name")
            or data.get("name")
        )
        if not peer_name:
            return
        peer_name = repair_utf8(str(peer_name))

        peer_id = data.get("sender_id") or data.get("peer_id")
        public_key = data.get("sender_pubkey") or data.get("public_key")

        # Skip our own advert reflected back through a repeater.
        self_pubkey = self.get_self_public_key()
        if self_pubkey and public_key and self_pubkey == public_key:
            return
        # [pces patch] an advert's feature 1 field (Commsol's marker: PCES servers), per key
        if public_key and "advert_feature1" in data:
            from meshcore_console.meshcore.pces import is_pces_server

            pk, f1 = str(public_key).lower(), data.get("advert_feature1")
            was, now = self._advert_features.get(pk), is_pces_server(f1)
            self._advert_features[pk] = f1
            if now != is_pces_server(was) or (now and f1 != was):   # store only changes
                try:
                    self._repeater_samples.set_pces_feature(pk, f1 if now else None)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("could not store PCES server %s: %s", pk[:8], exc)

        # [path-order patch] Flood paths arrive in relay order (sender side
        # first). Reverse to outbound order (our side first) for display
        # and for the contact's direct-route out_path.
        path_hops = list(reversed(data.get("path_hops") or []))
        rssi_raw = data.get("rssi")
        snr_raw = data.get("snr")

        # Convert to typed values
        rssi: int | None = int(rssi_raw) if rssi_raw is not None else None
        snr: float | None = float(snr_raw) if snr_raw is not None else None

        # Extract GPS coordinates from ADVERT (packet events use advert_lat/lon,
        # NODE_DISCOVERED events use lat/lon).
        advert_lat_raw = (
            data.get("advert_lat") if data.get("advert_lat") is not None else data.get("lat")
        )
        advert_lon_raw = (
            data.get("advert_lon") if data.get("advert_lon") is not None else data.get("lon")
        )
        advert_lat: float | None = float(advert_lat_raw) if advert_lat_raw is not None else None
        advert_lon: float | None = float(advert_lon_raw) if advert_lon_raw is not None else None
        has_location = (
            advert_lat is not None
            and advert_lon is not None
            and (advert_lat != 0.0 or advert_lon != 0.0)
        )

        signal = rssi_to_signal_percent(rssi) if rssi is not None else None

        # Determine repeater status from advert_type (lower nibble of ADVERT flags byte).
        # ADV_TYPE_REPEATER = 2 per openhop_core.
        advert_type = data.get("advert_type") or data.get("contact_type")
        is_repeater = int(advert_type) == 2 if advert_type is not None else False

        # Extract raw routing path so the ContactBook Contact gets
        # out_path/out_path_len for direct routing.  NODE_DISCOVERED events
        # carry inbound_path (bytes) + path_len_encoded directly; for "packet"
        # events reconstruct from the decoded path_hops list.  Only derive
        # path when the event actually carries routing data ("path_hops" key
        # present) — identity-only events like mesh.contact.new must not
        # overwrite a previously learned route.
        inbound_path: bytes | None = data.get("inbound_path")  # type: ignore[assignment]
        path_len_encoded: int | None = data.get("path_len_encoded")  # type: ignore[assignment]
        if inbound_path and path_len_encoded is not None:  # [path-order patch]
            _hs = (path_len_encoded >> 6) + 1
            _b = bytes(inbound_path)
            inbound_path = b"".join(_b[i : i + _hs] for i in reversed(range(0, len(_b), _hs)))
        if path_len_encoded is None and public_key and "path_hops" in data:
            if not path_hops:
                inbound_path = b""
                path_len_encoded = 0
            else:
                hash_size = len(path_hops[0]) // 2 or 1
                inbound_path = bytes.fromhex("".join(path_hops))
                path_len_encoded = ((hash_size - 1) << 6) | len(path_hops)

        if peer_name in self._peers:
            self._update_existing_peer(
                peer_name,
                signal,
                path_hops,
                rssi,
                snr,
                public_key,
                has_location,
                advert_lat,
                advert_lon,
                is_repeater,
                inbound_path=inbound_path,
                path_len_encoded=path_len_encoded,
            )
        else:
            self._create_new_peer(
                peer_name,
                peer_id,
                signal,
                public_key,
                path_hops,
                is_repeater,
                rssi,
                snr,
                has_location,
                advert_lat,
                advert_lon,
                inbound_path=inbound_path,
                path_len_encoded=path_len_encoded,
            )
        if advert_type is not None:  # [rooms patch] remember room servers / sensors
            _peer = self._peers.get(peer_name)
            try:
                _t = int(advert_type)
            except (TypeError, ValueError):
                _t = None
            if _peer is not None and _t is not None and _peer.node_type != _t:
                _peer.node_type = _t
                if _peer.public_key:
                    try:
                        self._repeater_samples.set_node_type(_peer.public_key, _t)
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("could not store node type: %s", exc)
        if public_key and "advert_feature1" in data:  # [pces patch] a PCES server: ask it the way to itself
            from meshcore_console.meshcore.pces import is_pces_server

            if is_pces_server(data.get("advert_feature1")) and getattr(self, "_pces_auto", None) is not None:
                try:
                    self._pces_auto.server_advert(peer_name)
                except Exception:  # noqa: BLE001
                    logger.exception("automatic PCES query for %s not queued", peer_name)

    def _update_existing_peer(
        self,
        peer_name: str,
        signal: int | None,
        path_hops: list[str],
        rssi: int | None,
        snr: float | None,
        public_key: str | None,
        has_location: bool,
        advert_lat: float | None,
        advert_lon: float | None,
        is_repeater: bool = False,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Update an existing peer with new advert data."""
        existing = self._peers[peer_name]
        # RSSI/SNR belong to the last relay, not to the station, when the copy came relayed. A
        # station heard directly keeps its direct signal: a relayed copy of the same advert
        # (a weak far relay seconds later) used to overwrite it, so PCES step 1 ranked
        # NH-MANCH at -5.75 dB below a station heard only at the noise floor.
        relayed = bool(path_hops) or (path_len_encoded is not None and (path_len_encoded & 0x3F) > 0)
        if relayed and existing.last_path == [] and existing.snr is not None:
            signal = rssi = snr = None   # keep the direct reading
        existing.signal_quality = signal if signal is not None else existing.signal_quality
        existing.last_advert_time = datetime.now(UTC)
        if path_hops:
            existing.last_path = path_hops
        elif path_len_encoded is not None:
            # The event carries the route it came by. An empty one means the advert was heard
            # directly, and that must replace an older relayed route: keeping it sent every
            # direct request for a neighbour through a relay that can't hear us. NODE_DISCOVERED
            # events carry it as bytes (already our side first) instead of path_hops.
            size = (path_len_encoded >> 6) + 1
            raw = bytes(inbound_path or b"")[: (path_len_encoded & 0x3F) * size]
            existing.last_path = [raw[i:i + size].hex().upper() for i in range(0, len(raw), size)]
        existing.rssi = rssi if rssi is not None else existing.rssi
        existing.snr = snr if snr is not None else existing.snr
        existing.is_repeater = is_repeater
        if public_key:
            existing.public_key = public_key
            self._sync_contact_to_book(
                peer_name, public_key, inbound_path=inbound_path, path_len_encoded=path_len_encoded
            )
            # Keep the stored path equal to the route actually used: _seed_contact_book rebuilds
            # routes from last_path on every start, so a relayed copy the contact book refused
            # (route-pref) must not come back as the route after a restart.
            book = getattr(getattr(self, "_session", None), "contact_book", None)
            contact = book.get_by_name(peer_name) if book is not None else None
            olen = getattr(contact, "out_path_len", -1) if contact is not None else -1
            if olen is not None and olen >= 0:
                size = (olen >> 6) + 1
                raw = bytes(contact.out_path or b"")[: (olen & 0x3F) * size]
                existing.last_path = [raw[i:i + size].hex().upper() for i in range(0, len(raw), size)]
            if existing.last_path and getattr(self, "_pces_auto", None) is not None:
                try:  # [pces patch] a route learned through a relay with a PCES route
                    self.pces_apply_hybrids(only=peer_name)
                except Exception:  # noqa: BLE001
                    logger.exception("hybrid route for %s not applied", peer_name)
        if has_location and advert_lat is not None and advert_lon is not None:
            existing.latitude = advert_lat
            existing.longitude = advert_lon
            existing.location_updated = datetime.now(UTC)
        self._peer_store.add_or_update(existing)

    def _create_new_peer(
        self,
        peer_name: str,
        peer_id: str | None,
        signal: int | None,
        public_key: str | None,
        path_hops: list[str],
        is_repeater: bool,
        rssi: int | None,
        snr: float | None,
        has_location: bool,
        advert_lat: float | None,
        advert_lon: float | None,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Create a new peer from advert data."""
        peer = Peer(
            peer_id=peer_id or peer_name,
            display_name=peer_name,
            signal_quality=signal,
            public_key=public_key,
            last_advert_time=datetime.now(UTC),
            last_path=path_hops,
            is_repeater=is_repeater,
            rssi=rssi,
            snr=snr,
            latitude=advert_lat if has_location else None,
            longitude=advert_lon if has_location else None,
            location_updated=datetime.now(UTC) if has_location else None,
        )
        self._peers[peer_name] = peer
        self._peer_store.add_or_update(peer)
        if public_key:
            self._sync_contact_to_book(
                peer_name, public_key, inbound_path=inbound_path, path_len_encoded=path_len_encoded
            )

    def _process_message_event(self, data: MeshEventDict, event_type: str = "") -> None:
        """Process an incoming message event."""
        sender_name = repair_utf8(
            str(data.get("sender_name") or data.get("peer_name") or "Unknown")
        )
        message_text = (
            data.get("payload_text") or data.get("message_text") or data.get("text") or ""
        )
        if not message_text:
            return

        room = self._room_for_sender(sender_name)  # [room-chat patch] a room's pushed posts
        if room is not None and (data.get("sender_prefix") or data.get("txt_type") == 2):
            self._store_room_post(room, data, str(message_text))
            return

        # Direct messages (TXT_MSG) have no channel_name — route to a per-contact channel.
        # Detect via: payload_type_name, EventService event type, or absence of channel_name.
        payload_type_name = data.get("payload_type_name", "")
        is_direct = (
            payload_type_name == PayloadType.TXT_MSG
            or event_type == EventType.MESH_MESSAGE_NEW
            or not data.get("channel_name")
        )
        if is_direct:
            raw_channel = sender_name
        else:
            raw_channel = data["channel_name"]
        channel_name = raw_channel.lower()
        # Preserve the original-case sender name so we can resolve contacts later.
        peer_display_name = sender_name if is_direct else None

        # Deduplicate by message_id — handles radio retransmissions of the
        # same packet (openhop_core derives a deterministic id from the decrypted
        # timestamp + content hash, so copies of the same packet share an id).
        msg_id = data.get("message_id") or str(uuid4())
        existing_ids = {m.message_id for m in self._messages[-100:]}
        if msg_id in existing_ids:
            return

        snr = data.get("snr")
        rssi = data.get("rssi")
        path_len = data.get("path_len") or 0
        path_hops = data.get("path_hops", [])
        message = Message(
            message_id=msg_id,
            sender_id=sender_name,
            body=message_text,
            channel_id=channel_name,
            created_at=datetime.now(UTC),
            is_outgoing=False,
            path_len=int(path_len) if path_len else 0,
            path_hops=list(path_hops) if path_hops else [],
            snr=float(snr) if snr is not None else None,
            rssi=int(rssi) if rssi is not None else None,
        )
        self._messages.append(message)
        self._message_store.append(message)

        # Ensure channel exists
        if channel_name not in self._channels:
            display = sender_name if is_direct else f"#{channel_name}"
            channel = Channel(
                channel_id=channel_name,
                display_name=display,
                unread_count=1,
                peer_name=peer_display_name,
                kind="dm" if is_direct else "group",
            )
            self._channels[channel_name] = channel
            self._channel_store.add_or_update(channel)
        else:
            self._channels[channel_name].unread_count += 1
            self._channel_store.add_or_update(self._channels[channel_name])

    # --- [room-chat patch] -----------------------------------------------------
    # Room servers push their posts as signed text (author key prefix + text),
    # one at a time, each waiting for our ACK (openhop_core sends it). Posts are
    # kept in a per-room channel of kind "room", hidden from Channels.
    def _room_for_sender(self, name: str):
        peer = self._peers.get(name)
        return peer if peer is not None and getattr(peer, "node_type", None) == 3 else None

    @staticmethod
    def room_channel_id(room: Peer) -> str:
        return "room:" + (room.public_key or room.display_name).lower()[:16]

    def _room_channel(self, room: Peer) -> Channel:
        cid = self.room_channel_id(room)
        chan = self._channels.get(cid)
        if chan is None:
            chan = Channel(
                channel_id=cid,
                display_name=room.display_name,
                unread_count=0,
                peer_name=room.display_name,
                kind="room",
            )
            self._channels[cid] = chan
            self._channel_store.add_or_update(chan)
        return chan

    def _room_author(self, room: Peer, prefix: str) -> str:
        prefix = (prefix or "").lower()
        if not prefix:
            return room.display_name
        own = (self.get_self_public_key() or "").lower()
        if own.startswith(prefix):
            return self._settings.node_name
        if (room.public_key or "").lower().startswith(prefix):
            return room.display_name  # the room's own (system) posts
        found = next(
            (
                p
                for p in self._peers.values()
                if p.public_key and p.public_key.lower().startswith(prefix)
            ),
            None,
        )
        return found.display_name if found is not None else prefix.upper()

    def _store_room_post(self, room: Peer, data: MeshEventDict, text: str) -> None:
        try:
            ts = int(data.get("timestamp") or 0)
        except (TypeError, ValueError):
            ts = 0
        prefix = str(data.get("sender_prefix") or "")
        chan = self._room_channel(room)
        msg_id = f"room_{(room.public_key or '')[:8]}_{ts}_{prefix}"
        if any(m.message_id == msg_id for m in self._messages if m.channel_id == chan.channel_id):
            return  # re-pushed after a missed ACK
        created = room_post_time(ts, datetime.now(UTC))
        snr, rssi = data.get("snr"), data.get("rssi")
        message = Message(
            message_id=msg_id,
            sender_id=self._room_author(room, prefix),
            body=text,
            channel_id=chan.channel_id,
            created_at=created,
            is_outgoing=False,
            snr=float(snr) if snr is not None else None,
            rssi=int(rssi) if rssi is not None else None,
        )
        self._messages.append(message)
        self._message_store.append(message)
        chan.unread_count += 1
        self._channel_store.add_or_update(chan)
        if room.public_key and ts:
            try:
                self._repeater_samples.set_room_sync(room.public_key, ts)
            except Exception as exc:  # noqa: BLE001
                logger.debug("room sync not saved: %s", exc)

    def list_room_posts(self, room_name: str, limit: int = 200) -> list[Message]:
        room = self._peers.get(room_name)
        if room is None:
            return []
        cid = self.room_channel_id(room)
        return [m for m in self._messages if m.channel_id == cid][-limit:]

    def mark_room_read(self, room_name: str) -> None:
        room = self._peers.get(room_name)
        chan = self._channels.get(self.room_channel_id(room)) if room is not None else None
        if chan is not None and chan.unread_count:
            chan.unread_count = 0
            self._channel_store.add_or_update(chan)

    def room_unread(self, room_name: str) -> int:
        room = self._peers.get(room_name)
        chan = self._channels.get(self.room_channel_id(room)) if room is not None else None
        return chan.unread_count if chan is not None else 0

    def get_room_login_state(self, room_name: str) -> dict | None:
        return self._room_sessions.get(room_name)

    def relogin_rooms(self, *, max_age: float | None = None) -> None:
        """Log in to every room with a saved password that has no session, or
        (with ``max_age``) a session older than that many seconds.

        A room stops pushing to a client after 3 missed push ACKs and only
        resumes once it hears a login, so a session we think is live can be
        dead on the room's side. Blocking; one run at a time."""
        import time as _time

        if not self._room_relogin_lock.acquire(blocking=False):
            return
        try:
            rooms = [p.display_name for p in list(self._peers.values()) if p.node_type == 3]
            for name in rooms:
                if not self._connected:
                    return
                password = self.get_saved_repeater_password(name)
                if password is None:
                    continue
                state = self._room_sessions.get(name)
                if state is not None and (
                    max_age is None or _time.time() - state["time"] < max_age
                ):
                    continue
                try:
                    result = self.login_to_room(name, password, save_password=True)
                except Exception as exc:  # noqa: BLE001
                    result = {"success": False, "reason": str(exc)}
                if not result.get("success"):
                    logger.info("room auto-login to %s failed: %s", name, result.get("reason"))
        finally:
            self._room_relogin_lock.release()

    def login_to_room(self, room_name: str, password: str, *, save_password: bool = False) -> dict:
        """Log in to a room server; it then pushes posts newer than our saved sync point."""
        import time as _time

        if not self._connected:
            return {"success": False, "reason": "Radio not connected"}
        room = self._peers.get(room_name)
        if room is None or not room.public_key:
            return {"success": False, "reason": "Room not known (no advert heard yet)"}
        book = self._session.contact_book
        contact = book.get_by_name(room_name)
        if contact is None:
            self._sync_contact_to_book(room_name, room.public_key)
            contact = book.get_by_name(room_name)
        if contact is None:
            return {"success": False, "reason": "Room is not in the contact book"}
        contact.type = 3  # CONTACT_TYPE_ROOM_SERVER: the login then carries 'sync since'
        try:
            contact.sync_since = self._repeater_samples.room_sync(room.public_key)
        except Exception:  # noqa: BLE001
            contact.sync_since = 0
        try:
            result = self._run_async(
                self._session.send_repeater_login(room_name, password), timeout=15.0
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "reason": str(exc) or type(exc).__name__}
        if result.get("success"):
            perms = int(result.get("acl_permissions") or 0) & 3
            if result.get("is_admin"):
                perms = 3
            self._room_sessions[room_name] = {
                "time": _time.time(),
                "perms": perms,
                "role": {3: "admin", 2: "read/write", 1: "read-only"}.get(
                    perms, "guest (read-only)"
                ),
            }
            if save_password:
                self._repeater_password_store.save_password(room_name, password)
        self._pces_login_ok(room_name, result)  # [pces patch]
        return result

    def send_room_post(self, room_name: str, text: str) -> dict:
        """Post to a room (a plain text message to it; the room ACKs and stores it)."""
        room = self._peers.get(room_name)
        if room is None or not self._connected:
            return {"success": False, "reason": "Radio not connected" if room else "Room not known"}
        sent_at = datetime.now(UTC)  # before the ACK wait: the room may answer first
        ok, reason = self._post_to_room(room_name, text)
        if not ok:
            # The room may have dropped us (missed push ACKs, reboot): with a
            # saved password, log in again and retry once.
            password = self.get_saved_repeater_password(room_name)
            if password is not None:
                self._room_sessions.pop(room_name, None)
                if self.login_to_room(room_name, password, save_password=True).get("success"):
                    ok, reason = self._post_to_room(room_name, text)
        if ok:
            chan = self._room_channel(room)
            msg = Message(
                message_id=str(uuid4()),
                sender_id=self._settings.node_name,
                body=text,
                channel_id=chan.channel_id,
                created_at=sent_at,
                is_outgoing=True,
            )
            self._messages.append(msg)
            self._message_store.append(msg)
        return {"success": ok, "reason": reason}

    def _post_to_room(self, room_name: str, text: str) -> tuple[bool, str]:
        try:
            res = self._run_async(
                self._session.send_text(peer_name=room_name, message=text), timeout=30.0
            )
        except Exception as exc:  # noqa: BLE001
            return False, str(exc) or type(exc).__name__
        ok = bool(res.get("success")) if isinstance(res, dict) else bool(res)
        return ok, "" if ok else "No ACK from the room (not delivered, or no write access)"

    def list_recent_events(self, limit: int = 50) -> list[MeshEventDict]:
        if limit <= 0:
            return []
        return self._event_history[-limit:]

    def list_stored_packets(self, limit: int = 100) -> list[MeshEventDict]:
        """Return packets from persistent storage."""
        packets = self._packet_store.get_recent(limit)
        self._enrich_stored_sender_names(packets)
        return packets

    def flush_stores(self) -> None:
        """Flush any dirty stores to disk."""
        self._packet_store.flush_if_dirty()
        self._message_store.flush_if_dirty()
        self._peer_store.flush_if_dirty()
        self._channel_store.flush_if_dirty()

    def get_stored_packet_count(self) -> int:
        """Return the number of packets in persistent storage."""
        return len(self._packet_store)

    def get_settings(self) -> MeshcoreSettings:
        return self._settings.clone()

    def update_settings(self, settings: MeshcoreSettings) -> None:
        updated = settings.clone()
        gps_device_changed = updated.gps_device != self._settings.gps_device
        expiry_changed = updated.repeater_expiry != self._settings.repeater_expiry
        self._settings = updated
        self._settings_store.save(updated)
        if expiry_changed:
            self.expire_repeaters()  # a shorter period applies now, not at the next check
        self._config = runtime_config_from_settings(self._settings)

        # Rebuild the GPS provider if the device path changed, so the setting
        # takes effect without an app restart. A provider injected by a test or
        # mock is left alone.
        if gps_device_changed and not self._gps_provider_injected:
            self._gps_provider.stop()
            self._gps_provider = create_gps_provider(serial_port=updated.gps_device)
            if self._connected:
                self._gps_provider.start()

        # Prepare a fresh session so the next connect() picks up new config,
        # but do NOT restart the radio here — the user must restart the app
        # for radio-parameter changes to take effect.
        if not self._connected:
            self._session = self._new_session()

        self._append_event(
            {"type": EventType.SETTINGS_UPDATED, "data": {"node_name": updated.node_name}}
        )

    @staticmethod
    def _valid_coords(lat: float, lon: float) -> bool:
        import math

        return (
            math.isfinite(lat)
            and math.isfinite(lon)
            and -90.0 <= lat <= 90.0
            and -180.0 <= lon <= 180.0
            and (lat != 0.0 or lon != 0.0)
        )

    def _resolve_position(self, *, use_settings: bool = True) -> tuple[float, float] | None:
        """Live GPS first, then settings fixed position as fallback."""
        loc = self._gps_provider.get_location()
        if loc and self._valid_coords(loc[0], loc[1]):
            return loc
        if use_settings:
            lat, lon = self._settings.latitude, self._settings.longitude
            if self._valid_coords(lat, lon):
                return (lat, lon)
        return None

    def get_device_location(self) -> tuple[float, float] | None:
        return self._resolve_position(use_settings=self._settings.share_position)

    def _on_radio_error(self, message: str) -> None:
        """Callback from RadioErrorHandler — emit as a UI event."""
        self._append_event({"type": EventType.RADIO_ERROR, "data": {"message": message}})

    def is_mock_mode(self) -> bool:
        return False

    def cycle_mock_gps(self) -> bool:
        """Cycle to next mock GPS position. Returns True if successful."""
        return False

    def poll_gps(self) -> bool:
        """Poll GPS for new data. Call periodically from UI."""
        return self._gps_provider.poll()

    def get_gps_error(self) -> str | None:
        """Get the last GPS error message, if any."""
        return self._gps_provider.get_last_error()

    def has_gps_fix(self) -> bool:
        """Return True if GPS has acquired a satellite fix."""
        return self._gps_provider.has_fix()

    def set_favorite(self, peer_id: str, favorite: bool) -> None:
        """Toggle the favorite flag on a peer."""
        for peer in self._peers.values():
            if peer.peer_id == peer_id:
                peer.is_favorite = favorite
                self._peer_store.set_favorite(peer_id, favorite)
                if favorite and peer.public_key:  # [pces patch] worth a measured route
                    try:
                        self._pces_auto.favourite(peer.display_name)
                    except Exception:  # noqa: BLE001
                        logger.exception("automatic PCES query for %s not queued", peer.display_name)
                return

    def delete_peer(self, peer_id: str) -> bool:
        """Delete one contact or repeater. [delete-peer patch]"""
        name = next((n for n, p in self._peers.items() if p.peer_id == peer_id), None)
        if name is None:
            return False
        peer = self._peers.pop(name)
        self._peer_store.delete_peers([peer.peer_id])
        if peer.public_key:
            book = self._session.contact_book
            book.contacts[:] = [c for c in book.contacts if c.public_key != peer.public_key]
        return True

    def expire_repeaters(self, now: datetime | None = None) -> int:
        """Remove repeaters unheard for longer than Settings > Repeaters > Remove
        after, favourites excepted. Returns how many went."""
        doomed = expired_repeaters(
            self._peers.values(), self._settings.repeater_expiry, now or datetime.now(UTC)
        )
        for peer in doomed:
            self.delete_peer(peer.peer_id)
        if doomed:
            logger.info(
                "Removed %d repeater(s) not heard for %s: %s",
                len(doomed),
                self._settings.repeater_expiry,
                ", ".join(p.display_name for p in doomed),
            )
        return len(doomed)

    def _maybe_expire_repeaters(self) -> None:
        import time as _time

        now = _time.monotonic()
        if now < getattr(self, "_next_expiry_check", 0.0):
            return
        self._next_expiry_check = now + _EXPIRY_CHECK_SECONDS
        try:
            self.expire_repeaters()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Repeater expiry check failed: %s", exc)

    def delete_peers(self, repeaters: bool, keep_favorites: bool = False) -> int:
        """Delete every contact or every repeater. [clear-peers patch]"""
        doomed = [
            name
            for name, p in list(self._peers.items())
            if bool(p.is_repeater) == repeaters and not (keep_favorites and p.is_favorite)
        ]
        removed = [self._peers.pop(name) for name in doomed]
        self._peer_store.delete_peers([p.peer_id for p in removed])
        keys = {p.public_key for p in removed if p.public_key}
        if keys:
            book = self._session.contact_book
            book.contacts[:] = [c for c in book.contacts if c.public_key not in keys]
        return len(removed)

    # --- [repeater-stats patch] -----------------------------------------------
    def _record_heard_sample(self, event: MeshEventDict) -> None:
        """Log a flood packet's RSSI/SNR against the repeater we heard it from."""
        if event.get("type") != EventType.PACKET:
            return
        data = event.get("data")
        if not isinstance(data, dict) or not data.get("rssi"):
            return
        from meshcore_console.meshcore.repeater_stats import heard_transmitter, match_repeater

        try:
            hop = heard_transmitter(data)
            if not hop:
                return
            key = match_repeater(hop, [p for p in self._peers.values() if p.is_repeater])
            if key:
                snr = data.get("snr")
                self._repeater_samples.add(
                    key, "heard", rssi=float(data["rssi"]), snr=None if snr is None else float(snr)
                )
        except Exception as exc:  # noqa: BLE001 - history is best-effort
            logger.debug("repeater sample error: %s", exc)

    def request_repeater_stats(self, peer_name: str) -> dict:
        """Poll a logged-in repeater's RepeaterStats and store them."""
        from meshcore_console.meshcore.repeater_stats import request_status, stats_sample

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        try:
            result = self._run_async(
                request_status(node=node, contact_name=peer_name, timeout=10.0), timeout=15.0
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "reason": str(exc) or type(exc).__name__}
        peer = self._peers.get(peer_name)
        if result.get("success") and peer is not None and peer.public_key:
            self._repeater_samples.add(peer.public_key, "stats", **stats_sample(result["stats"]))
        return result

    def request_repeater_neighbours(self, peer_name: str) -> dict:
        """Neighbour list via REQ_TYPE_GET_NEIGHBOURS; guest login is enough. [neighbours-request patch]"""
        from meshcore_console.meshcore.repeater_stats import request_neighbours

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        try:
            result = self._run_async(
                request_neighbours(node=node, contact_name=peer_name, timeout=10.0), timeout=50.0
            )
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "reason": str(exc) or type(exc).__name__}
        self._save_neighbour_table(peer_name, result)  # [favorite-links patch]
        return result

    def _save_neighbour_table(self, peer_name: str, result: dict) -> None:
        """Keep a repeater's latest keyed neighbour table for the Map's favourite links."""
        from meshcore_console.meshcore.favorite_links import save_neighbour_table

        peer = self._peers.get(peer_name)
        if not result.get("success") or peer is None or not peer.public_key:
            return
        try:
            save_neighbour_table(self._repeater_samples, peer.public_key, result.get("rows", []))
        except Exception:  # noqa: BLE001 - the table is a nice-to-have
            logger.exception("could not save the neighbour table of %s", peer_name)

    def request_repeater_neighbour_counts(self, peer_name: str) -> dict:
        """Neighbour list without key prefixes (26 per reply, so 2 replies for a full
        50-entry table), summarised for the graph. Guest login is enough. [neighbour-graph patch]"""
        from meshcore_console.meshcore.repeater_stats import neighbour_counts, request_neighbours

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        # [favorite-links patch] favourites are polled with 4-byte key prefixes, so the
        # Map can tell which favourites hear each other; the rest stay prefix-less
        # (26 entries a reply instead of 14: half the airtime).
        peer = self._peers.get(peer_name)
        keyed = peer is not None and peer.is_favorite and bool(peer.public_key)
        try:
            result = self._run_async(
                request_neighbours(
                    node=node,
                    contact_name=peer_name,
                    timeout=10.0,
                    prefix_len=4 if keyed else 0,
                    max_pages=4 if keyed else 3,
                ),
                timeout=50.0 if keyed else 40.0,
            )
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "reason": str(exc) or type(exc).__name__}
        if not result.get("success"):
            return result
        if keyed:
            self._save_neighbour_table(peer_name, result)
        counts = neighbour_counts(result.get("rows", []), result.get("total", 0))
        if peer is not None and peer.public_key:
            self._repeater_samples.add(peer.public_key, "neighbours", data=counts)
        return {"success": True, **counts}

    def request_repeater_owner_info(self, peer_name: str) -> dict:
        """Firmware version, name and owner info via REQ_TYPE_GET_OWNER_INFO. [owner-info patch]"""
        from meshcore_console.meshcore.repeater_stats import request_owner_info

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        try:
            return self._run_async(
                request_owner_info(node=node, contact_name=peer_name, timeout=10.0), timeout=15.0
            )
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "reason": str(exc) or type(exc).__name__}

    def trace_hops(self, hops: list[str]) -> dict:
        """Round-trip TRACE out along *hops* (hash prefixes, our side first) to the
        last one and back, e.g. the relays of a received message. [channel-trace patch]"""
        from meshcore_console.meshcore.trace import log_trace, run_trace, trace_route_hops

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        try:
            route, width = trace_route_hops(hops)
        except ValueError as exc:
            return {"success": False, "reason": str(exc)}
        try:
            result = self._run_async(
                run_trace(node=node, route=route, width=width, timeout=20.0), timeout=25.0
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "reason": str(exc) or type(exc).__name__, "route": route}
        # log it against the target repeater when its hash names exactly one
        target = str(hops[-1]).lower()
        matches = [
            p
            for p in self._peers.values()
            if p.is_repeater and p.public_key and p.public_key.lower().startswith(target)
        ]
        if len(matches) == 1:
            log_trace(
                self._repeater_samples,
                matches[0].public_key,
                result,
                self._settings.spreading_factor,
            )
        return result

    # ---- [pces patch] the PcesBackend calls meshcore.pces.PcesRun makes (from its own thread) ----
    def pces_width(self) -> int:
        """Bytes per path hop: this radio's path hash mode + 1."""
        return min(max(int(getattr(self._settings, "path_hash_mode", 0) or 0), 0), 2) + 1

    def _contact_route(self, name: str) -> list[str] | None:
        """The stored route to *name* (hop hashes, our side first), None if it floods."""
        contact = self._session.contact_book.get_by_name(name) if self._session else None
        if contact is None or getattr(contact, "out_path_len", -1) < 0:
            return None
        plen = int(contact.out_path_len)
        n, size = plen & 0x3F, (plen >> 6) + 1
        raw = bytes(contact.out_path or b"")[: n * size]
        return [raw[i * size:(i + 1) * size].hex().upper() for i in range(n)]

    def pces_target(self, name: str) -> dict | None:
        p = self._peers.get(name)
        if p is None:
            return None
        route = self._contact_route(name)
        return {"name": name, "key": p.public_key,
                "node_type": p.node_type or (2 if p.is_repeater else None),
                # None: no route known at all (never heard, or forgotten) - not "direct"
                "path": route if route is not None
                else (None if p.last_advert_time is None else list(p.last_path or []))}

    def pces_first_hops(self) -> list[dict]:
        """Repeaters heard directly (their last advert came with no relays), best SNR first."""
        hs = [p for p in self._peers.values()
              if p.is_repeater and p.public_key and not p.last_path and p.snr is not None]
        hs.sort(key=lambda p: -float(p.snr or 0))
        return [{"name": p.display_name, "key": p.public_key, "snr": p.snr} for p in hs]

    def pces_repeaters_matching(self, prefix: str) -> list[dict]:
        """Known repeaters / room servers (stations that relay) whose public key starts with *prefix*."""
        pre = prefix.lower()
        return [{"name": name, "key": p.public_key} for name, p in self._peers.items()
                if p.public_key and p.public_key.lower().startswith(pre)
                and (p.is_repeater or p.node_type in (2, 3))]

    def pces_servers(self) -> list[dict]:
        """Stations (room servers or repeaters) whose advert carries Commsol's marker with the PCES bit."""
        from meshcore_console.meshcore.pces import is_pces_server

        return [{"name": name, "key": p.public_key, "snr": p.snr, "hops": len(p.last_path or []), "node_type": p.node_type or (2 if p.is_repeater else None),
                 "last_heard": p.last_advert_time}
                for name, p in self._peers.items()
                if p.public_key and is_pces_server(self._advert_features.get(p.public_key.lower()))]

    def pces_record_accepted(self, entry: dict) -> None:
        self._repeater_samples.add_pces_accepted(entry)
        self.__dict__.pop("_pces_badge_cache", None)

    def pces_confirm(self, name: str, route: list[str], proof: str) -> None:
        """An exchange over *name*'s PCES route worked (e.g. a trace by hand): confirm it, and log
        it in Repeaters > Log."""
        from meshcore_console.meshcore.activity_log import ACTIVITY

        peer = self._peers.get(name)
        pubkey = peer.public_key if peer is not None else None
        if self._repeater_samples.confirm_pces_accepted(name, pubkey, route, proof):
            self.__dict__.pop("_pces_badge_cache", None)
        try:
            ACTIVITY.add(pubkey or (peer.peer_id if peer is not None else name), name, "Trace (PCES)", proof, True)
        except Exception:  # noqa: BLE001
            logger.exception("could not log the PCES trace")

    def _pces_login_ok(self, name: str, result: dict) -> None:
        """A login to *name* was answered over its route: if that route is the PCES one, it is
        confirmed now (the badge turns green at once, not at its next 30 s refresh)."""
        if not result.get("success"):
            return
        try:
            route = self._contact_route(name)
            peer = self._peers.get(name)
            if route is not None and self._repeater_samples.confirm_pces_accepted(
                name, peer.public_key if peer is not None else None, route, "login answered"
            ):
                self.__dict__.pop("_pces_badge_cache", None)
                notify = getattr(self, "_event_notify", None)
                if notify is not None:
                    notify()
        except Exception:  # noqa: BLE001 - a badge must never break a login
            logger.exception("could not confirm the PCES route of %s", name)

    def pces_recent_ok(self, name: str, within_s: float) -> bool:
        """Has an exchange with *name* (login, poll, trace) worked in the last *within_s*?"""
        import time as _time

        from meshcore_console.meshcore.activity_log import ACTIVITY

        peer = self._peers.get(name)
        key = (peer.public_key or peer.peer_id) if peer is not None else name
        cut = _time.time() - within_s
        return any(e.ok and e.ts > cut and e.kind != "PCES (auto)" for e in ACTIVITY.entries(key))

    def pces_badge(self, name: str) -> str | None:
        """The PCES state of *name*'s route for a badge (confirmed / unverified), or None when its
        route isn't one PCES gave. The accepted list is read at most every 30 s."""
        import time as _time

        h = self._hybrids().get(name)
        if h is not None:
            cur = self._contact_route(name)
            if cur is not None and [x.upper() for x in cur] == h.get("path"):
                return "hybrid"
        cache = self.__dict__.get("_pces_badge_cache")
        if cache is None or _time.monotonic() - cache[0] > 30:
            try:
                accepted = [e for e in self.pces_accepted() if e.get("in_use")]
            except Exception:  # noqa: BLE001
                accepted = []
            cache = (_time.monotonic(), {e.get("target"): e.get("state") for e in accepted},
                     {e.get("target"): e.get("metric") for e in accepted})
            self.__dict__["_pces_badge_cache"] = cache
        return cache[1].get(name)

    def pces_badge_metric(self, name: str) -> int | None:
        """PCES's metric (0-100) for *name*'s route when it is a plain PCES route (not a hybrid)."""
        state = self.pces_badge(name)
        if state not in ("confirmed", "unverified"):
            return None
        cache = self.__dict__.get("_pces_badge_cache")
        m = cache[2].get(name) if cache is not None and len(cache) > 2 else None
        return int(m) if isinstance(m, (int, float)) else None

    def pces_accepted(self) -> list[dict]:
        """Routes accepted from PCES, newest first. Each gets in_use (still the target's route)
        and state: confirmed (its test answered, or a request to the target worked since),
        unverified (in use, nothing has worked over it yet), failed (dropped: the target now
        floods, which is what two unanswered requests do) or replaced (another route since)."""
        from meshcore_console.meshcore.activity_log import ACTIVITY

        out = self._repeater_samples.pces_accepted()
        for e in out:
            cur = self._contact_route(e.get("target") or "")
            e["in_use"] = cur is not None and [h.upper() for h in cur] == [h.upper() for h in e.get("route") or []]
            status = e.get("status") or ("confirmed" if "answered" in str(e.get("proof")) else "unverified")
            if e["in_use"]:
                if status != "confirmed":
                    peer = self._peers.get(e.get("target") or "")
                    key = (peer.public_key or peer.peer_id) if peer is not None else (e.get("target") or "")
                    since = [x for x in ACTIVITY.entries(key) if x.ok and x.ts > (e.get("t") or 0)]
                    if since:
                        status = "confirmed"
                        e["confirmed_by"] = f"{since[-1].kind}: {since[-1].text}"
                e["state"] = status
            else:
                e["state"] = "failed" if cur is None else "replaced"
        return out

    def pces_clear_accepted(self) -> None:
        self._repeater_samples.clear_pces_accepted()
        self.__dict__.pop("_pces_badge_cache", None)

    def pces_clear_servers(self) -> None:
        """Forget the PCES servers heard so far; a room shows again on its next PCES advert."""
        from meshcore_console.meshcore.pces import is_pces_server

        for key in [k for k, f in self._advert_features.items() if is_pces_server(f)]:
            del self._advert_features[key]
        try:
            self._repeater_samples.clear_pces_servers()
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not clear stored PCES servers: %s", exc)

    PCES_LOGIN_REUSE_S = 900   # a PCES server login is reused this long before logging in again

    def pces_login(self, room: str, force: bool = False) -> dict:
        """Guest login (or the saved password): PCES answers logged-in clients only. A login from
        the last PCES_LOGIN_REUSE_S is reused (no transmission) unless *force*; PcesRun logs in
        again if INFO then gets no answer.

        The PCES marker can sit on a room server or on a repeater, and each needs its own login:
        a room login marks the contact as a room (type 3, with 'sync since'), which is wrong
        for a repeater."""
        import time as _time

        logins = self.__dict__.setdefault("_pces_logins", {})
        if not force and _time.monotonic() - logins.get(room, -1e9) < self.PCES_LOGIN_REUSE_S:
            return {"success": True, "cached": True}
        r = self._pces_login_now(room)
        if r.get("success"):
            logins[room] = _time.monotonic()
        else:
            logins.pop(room, None)
        return r

    def _pces_login_now(self, room: str) -> dict:
        password = self.get_saved_repeater_password(room) or ""
        peer = self._peers.get(room)
        if peer is None or not peer.public_key:
            return {"success": False, "reason": "Server not known (no advert heard yet)"}
        if peer.node_type == 3:
            return self.login_to_room(room, password)
        if not self._connected:
            return {"success": False, "reason": "Radio not connected"}
        contact = self._session.contact_book.get_by_name(room)
        if contact is None:
            self._sync_contact_to_book(room, peer.public_key)
            contact = self._session.contact_book.get_by_name(room)
        if contact is None:
            return {"success": False, "reason": "Server is not in the contact book"}
        if getattr(contact, "type", None) == 3:
            contact.type = 2  # undo an earlier room login's marking: this is a repeater
        try:
            return self.login_to_repeater(room, password)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "reason": str(exc) or type(exc).__name__}

    def pces_request(self, room: str, data: bytes) -> dict:
        from meshcore_console.meshcore.pces import request

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        try:
            return self._run_async(request(node=node, contact_name=room, data=data, timeout=15.0), timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "reason": str(exc) or type(exc).__name__}

    def pces_trace(self, hops: list[str]) -> dict:
        return self.trace_hops(hops)

    def pces_seed_return(self, name: str, route: list[str]) -> dict:
        """Teach *name* its way back to us: one PATH packet DIRECT along *route*, carrying its
        reverse (meshcore.pces.return_path_packet). Transmits; logged in Repeaters > Log."""
        from meshcore_console.meshcore.activity_log import ACTIVITY
        from meshcore_console.meshcore.pces import return_path_packet

        node = getattr(self._session, "_node", None)
        peer = self._peers.get(name)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        if peer is None or not peer.public_key:
            return {"success": False, "reason": "no public key known"}
        back = " > ".join(reversed([h.upper() for h in route])) or "direct"
        try:
            pkt = return_path_packet(local_identity=node.identity, contact_pubkey=bytes.fromhex(peer.public_key),
                                     route=route)
            self._run_async(node.dispatcher.send_packet(pkt, wait_for_ack=False), timeout=15.0)
        except Exception as exc:  # noqa: BLE001
            logger.exception("PCES return path to %s not sent", name)
            return {"success": False, "reason": str(exc) or type(exc).__name__}
        try:
            ACTIVITY.add(peer.public_key, name, "PCES way back", f"taught {back} (PATH along the PCES route)", None)
        except Exception:  # noqa: BLE001
            logger.exception("could not log the PCES return path")
        return {"success": True}

    def pces_route_now(self, name: str) -> list[str] | None:
        """The contact's route now (hop hashes, our side first); None when it floods."""
        return self._contact_route(name)

    def pces_discover_route(self, name: str) -> dict:
        """MeshCore's own route to *name*, found by one flooded request whose reply comes back as
        a PATH packet and teaches it: a login to a repeater / room, a telemetry request (path
        discovery) to a companion. Not retried. The contact's route is put back afterwards, so
        nothing changes. Transmits. -> {success, route} or {success: False, reason}."""
        from meshcore_console.meshcore.pces import discovery_request

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        book = self._session.contact_book
        contact = book.get_by_name(name)
        peer = self._peers.get(name)
        if contact is None and peer is not None and peer.public_key:
            self._sync_contact_to_book(name, peer.public_key)
            contact = book.get_by_name(name)
        if contact is None or peer is None:
            return {"success": False, "reason": f"{name} is not in the contact book"}
        saved = (contact.out_path, getattr(contact, "out_path_len", -1),
                 list(peer.last_path) if peer.last_path is not None else None)
        contact.out_path, contact.out_path_len = [], -1   # flood, so the reply teaches a route
        try:
            if (peer.node_type or (2 if peer.is_repeater else None)) in (2, 3):
                r = self._pces_login_now(name)
            else:
                try:
                    r = self._run_async(discovery_request(node=node, contact_name=name, timeout=30.0), timeout=35.0)
                except Exception as exc:  # noqa: BLE001
                    r = {"success": False, "reason": str(exc) or type(exc).__name__}
            learned = self._contact_route(name)
        finally:
            contact = book.get_by_name(name) or contact
            contact.out_path, contact.out_path_len = saved[0], saved[1]
            if saved[2] is not None:
                self._set_peer_path(name, saved[2])
        if learned is None:
            return {"success": False, "reason": r.get("reason") or "no reply in 30 s"}
        return {"success": True, "route": learned}

    def pces_install_route(self, name: str, hops: list[str]):
        """Set *name*'s out path to *hops* (our side first); returns the previous route to restore.
        Routes of others through *name* become hybrids (pces_apply_hybrids)."""
        previous = self._install_path(name, hops)
        try:
            self.pces_apply_hybrids(extra_base=(name, hops))
        except Exception:  # noqa: BLE001 - hybrids are a bonus; the route itself is installed
            logger.exception("hybrid routes through %s not applied", name)
        return previous

    def _install_path(self, name: str, hops: list[str]):
        book = self._session.contact_book
        contact = book.get_by_name(name)
        if contact is None:
            peer = self._peers.get(name)
            if peer is not None and peer.public_key:
                self._sync_contact_to_book(name, peer.public_key)
                contact = book.get_by_name(name)
        if contact is None:
            raise RuntimeError(f"{name} is not in the contact book")
        peer = self._peers.get(name)
        previous = (contact.out_path, getattr(contact, "out_path_len", -1),
                    list(peer.last_path) if peer is not None and peer.last_path is not None else None)
        size = max(1, len(hops[0]) // 2) if hops else 1
        contact.out_path = list(bytes.fromhex("".join(hops)))
        contact.out_path_len = ((size - 1) << 6) | len(hops)
        self._set_peer_path(name, [h.upper() for h in hops])
        return previous

    def pces_restore_route(self, name: str, previous) -> None:
        contact = self._session.contact_book.get_by_name(name)
        if contact is not None and previous is not None:
            contact.out_path, contact.out_path_len = previous[0], previous[1]
            if len(previous) > 2 and previous[2] is not None:
                self._set_peer_path(name, previous[2])
        self.pces_revert_hybrids(name)

    # ---- [pces patch] hybrid routes: PCES up to a relay, the learned path beyond it ----
    def _hybrids(self) -> dict[str, dict]:
        h = self.__dict__.get("_pces_hybrids")
        if h is None:
            try:
                h = self._repeater_samples.pces_hybrids()
            except Exception:  # noqa: BLE001
                h = {}
            self.__dict__["_pces_hybrids"] = h
        return h

    def _hybrid_bases(self) -> dict[str, tuple[str, list[str]]]:
        """Relays (repeaters, rooms) whose route in use is the one PCES gave: name -> (key, route).
        Read at most every 30 s (adverts ask for it all the time)."""
        import time as _time

        cache = self.__dict__.get("_pces_bases_cache")
        if cache is not None and _time.monotonic() - cache[0] < 30:
            return cache[1]
        bases = {}
        accepted = self._repeater_samples.pces_accepted()
        self.__dict__["_pces_own"] = {e.get("target") for e in accepted}
        for e in accepted:
            name = e.get("target") or ""
            p = self._peers.get(name)
            if p is None or not p.public_key or not (p.is_repeater or p.node_type in (2, 3)):
                continue
            cur = self._contact_route(name)
            if cur is not None and [h.upper() for h in cur] == [h.upper() for h in e.get("route") or []]:
                bases[name] = (p.public_key, [h.upper() for h in cur])
        self.__dict__["_pces_bases_cache"] = (_time.monotonic(), bases)
        return bases

    def pces_apply_hybrids(self, only: str | None = None,
                           extra_base: tuple[str, list[str]] | None = None) -> list[str]:
        """Give every contact whose learned route passes a relay with a PCES route that route up
        to the relay (see meshcore.pces_hybrid). -> the names rewritten."""
        import time as _time

        from meshcore_console.meshcore.pces_hybrid import hybrid_route

        if self._session is None or not self._connected:
            return []
        bases = dict(self._hybrid_bases())
        if extra_base is not None:
            name, hops = extra_base
            p = self._peers.get(name)
            if p is not None and p.public_key and (p.is_repeater or p.node_type in (2, 3)):
                bases[name] = (p.public_key, [h.upper() for h in hops])
                self.__dict__.pop("_pces_bases_cache", None)
        if not bases:
            return []
        own = self.__dict__.get("_pces_own") or set()
        hybrids = self._hybrids()
        for name, h in list(hybrids.items()):   # hybrids made before loops were refused
            path = h.get("path") or []
            if (only is None or name == only) and len(set(path)) != len(path):
                if [x.upper() for x in (self._contact_route(name) or [])] == path:
                    self._install_path(name, h.get("orig") or [])
                del hybrids[name]
                self._repeater_samples.set_pces_hybrid(name, None)
        width = self.pces_width()
        done = []
        for name, p in list(self._peers.items()):
            if (only is not None and name != only) or not p.public_key or name in bases:
                continue
            route = self._contact_route(name)
            if not route:
                continue           # unknown (floods) or heard directly
            if name in own and name not in hybrids:
                continue           # it has a PCES route of its own (or had one): leave it
            res = hybrid_route(route, bases, width, self.pces_repeaters_matching)
            if res is None:
                continue
            base, new = res
            orig = hybrids.get(name, {}).get("orig") or [h.upper() for h in route]
            self._install_path(name, new)
            hybrids[name] = {"base": base, "orig": orig, "path": new, "t": _time.time()}
            self._repeater_samples.set_pces_hybrid(name, hybrids[name])
            logger.info("hybrid route for %s via %s: %s (was %s)", name, base, " > ".join(new), " > ".join(route))
            done.append(name)
        return done

    def pces_revert_hybrids(self, base: str) -> list[str]:
        """*base*'s PCES route is gone: put back the routes made from it (if still in use)."""
        hybrids = self._hybrids()
        back = []
        for name, h in list(hybrids.items()):
            if h.get("base") != base:
                continue
            cur = self._contact_route(name)
            if cur is not None and [x.upper() for x in cur] == h.get("path"):
                self._install_path(name, h.get("orig") or [])
                back.append(name)
            del hybrids[name]
            self._repeater_samples.set_pces_hybrid(name, None)
        self.__dict__.pop("_pces_bases_cache", None)
        if back:
            logger.info("hybrid routes through %s put back: %s", base, ", ".join(back))
        return back

    def _on_route_forgotten(self, name: str, dropped: list[str]) -> None:
        """Two unanswered requests cleared *name*'s route: its hybrids go, and so does its own."""
        try:
            self.pces_revert_hybrids(name)
            if self._hybrids().pop(name, None) is not None:
                self._repeater_samples.set_pces_hybrid(name, None)
        except Exception:  # noqa: BLE001
            logger.exception("could not clear hybrid routes for %s", name)

    def _set_peer_path(self, name: str, hops: list[str]) -> None:
        """The stored path follows the route in use: the Repeaters page shows it, and the next
        start rebuilds the route from it (_seed_contact_book)."""
        self.__dict__.pop("_pces_badge_cache", None)
        peer = self._peers.get(name)
        if peer is None:
            return
        peer.last_path = list(hops)
        try:
            self._peer_store.add_or_update(peer)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not store the path of %s: %s", name, exc)
        notify = getattr(self, "_event_notify", None)
        if notify is not None:
            try:
                notify()
            except Exception:  # noqa: BLE001
                pass

    def _guest_ok(self, name: str) -> bool:
        """Has this repeater taken a guest (blank password) login from us before?"""
        from meshcore_console.meshcore.activity_log import ACTIVITY

        st = self._repeater_sessions.get(name)
        if st is not None and getattr(st, "is_guest", False):
            return True
        peer = self._peers.get(name)
        key = (peer.public_key or peer.peer_id) if peer is not None else name
        return any(e.ok and "guest" in f"{e.kind} {e.text}".lower() for e in ACTIVITY.entries(key))

    def pces_free_test(self, name: str, node_type: int | None) -> dict:
        """A test of a newly installed route that costs nothing extra to be sure of: one that goes
        out along the route and comes back by flood (the direction the route is for). Repeaters
        may have guest logins off, so a repeater is tested only with a saved password or when it
        took a guest login before. -> {kind: None, why} when none is free."""
        import time as _time

        password = self.get_saved_repeater_password(name) or ""
        if node_type == 3:
            kind, call = ("login with the saved password" if password else "guest login"), \
                (lambda: self.login_to_room(name, password))
        elif node_type == 2:
            if password:
                kind = "login with the saved password"
            elif self._guest_ok(name):
                kind = "guest login (it took one before)"
            else:
                return {"kind": None, "why": "no saved password, and it never took a guest login from us"}
            call = lambda: self.login_to_repeater(name, password)  # noqa: E731
        else:
            kind = "DM, waiting for its ACK"

            def call() -> dict:
                r = self._run_async(self._session.send_text(peer_name=name, message="PCES route test"), timeout=40.0)
                return r if isinstance(r, dict) else {"success": bool(r)}
        t0 = _time.monotonic()
        try:
            r = call()
        except Exception as exc:  # noqa: BLE001
            r = {"success": False, "reason": str(exc) or type(exc).__name__}
        out = {"kind": kind, "success": bool(r.get("success")), "reason": r.get("reason")}
        if out["success"]:
            out["rtt_ms"] = r.get("rtt_ms") or round((_time.monotonic() - t0) * 1000)
        return out

    def get_repeater_samples(self):
        return self._repeater_samples

    def trace_repeater(self, peer_name: str) -> dict:
        """Round-trip TRACE to a repeater along its stored path. [trace patch]"""
        from meshcore_console.meshcore.activity_log import log_trace_activity
        from meshcore_console.meshcore.trace import current_trace_source

        result = self._trace_repeater(peer_name)
        peer = self._peers.get(peer_name)
        key = (peer.public_key or peer.peer_id) if peer is not None else peer_name
        log_trace_activity(key, peer_name, result, current_trace_source())  # Repeaters > Log
        return result

    def _trace_repeater(self, peer_name: str) -> dict:
        from meshcore_console.meshcore.trace import run_trace, trace_route

        node = getattr(self._session, "_node", None)
        if not self._connected or node is None:
            return {"success": False, "reason": "Radio not connected"}
        peer = self._peers.get(peer_name)
        if peer is None or not peer.public_key:
            return {"success": False, "reason": "Unknown repeater"}
        route, width = trace_route(list(peer.last_path or []), peer.public_key)
        try:
            result = self._run_async(
                run_trace(node=node, route=route, width=width, timeout=20.0), timeout=25.0
            )
        except Exception as exc:  # noqa: BLE001
            result = {"success": False, "reason": str(exc) or type(exc).__name__, "route": route}
        from meshcore_console.meshcore.trace import log_trace  # [trace-log patch]

        log_trace(self._repeater_samples, peer.public_key, result, self._settings.spreading_factor)
        return result

    def get_self_public_key(self) -> str | None:
        """Return this node's public key as a hex string, or None if unavailable."""
        return self._session.get_public_key()

    def request_telemetry(self, peer_name: str) -> dict:
        """Request telemetry data from a remote peer."""
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_telemetry_request(peer_name, timeout=10.0),
            timeout=15.0,
        )
        self._append_event(
            {
                "type": EventType.TELEMETRY_RECEIVED,
                "data": {"peer_name": peer_name, "telemetry": result},
            }
        )
        return result  # type: ignore[return-value]

    # -- Repeater admin --------------------------------------------------------

    def login_to_repeater(
        self, peer_name: str, password: str, *, save_password: bool = False
    ) -> dict:
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_repeater_login(peer_name, password),
            timeout=15.0,
        )
        if result.get("success"):
            state = RepeaterLoginState(
                peer_name=peer_name,
                is_admin=result.get("is_admin", False),
                is_guest=password == "",
                keep_alive_interval=result.get("keep_alive_interval", 0),
                acl_permissions=result.get("acl_permissions", 0),
                firmware_ver_level=result.get("firmware_ver_level"),
            )
            self._repeater_sessions[peer_name] = state
            if save_password:
                self._repeater_password_store.save_password(peer_name, password)
        self._append_event(
            {
                "type": EventType.REPEATER_LOGIN,
                "data": {
                    "peer_name": peer_name,
                    "success": result.get("success"),
                    "is_admin": result.get("is_admin", False),
                },
            }
        )
        self._pces_login_ok(peer_name, result)  # [pces patch]
        return result

    def guest_login_to_repeater(self, peer_name: str) -> dict:
        return self.login_to_repeater(peer_name, password="")

    def logout_from_repeater(self, peer_name: str) -> None:
        if self._connected:
            try:
                self._run_async(self._session.send_repeater_logout(peer_name), timeout=5.0)
            except (RuntimeError, TimeoutError):
                pass
        self._repeater_sessions.pop(peer_name, None)
        self._append_event({"type": EventType.REPEATER_LOGOUT, "data": {"peer_name": peer_name}})

    def send_repeater_command(self, peer_name: str, command: str) -> dict:
        if not self._connected:
            self.connect()
        result = self._run_async(
            self._session.send_repeater_cli(peer_name, command),
            timeout=20.0,
        )
        self._append_event(
            {
                "type": EventType.REPEATER_COMMAND_RESPONSE,
                "data": {
                    "peer_name": peer_name,
                    "command": command,
                    "success": result.get("success"),
                    "response_text": result.get("response_text"),
                },
            }
        )
        return result

    def get_repeater_login_state(self, peer_name: str) -> RepeaterLoginState | None:
        return self._repeater_sessions.get(peer_name)

    def list_logged_in_repeaters(self) -> list[str]:
        return list(self._repeater_sessions.keys())


    def has_direct_route(self, peer_name: str) -> bool:
        """[airtime] Does the contact hold a route (zero- or multi-hop)? False: requests flood."""
        from meshcore_console.meshcore.airtime_policy import has_route

        if self._session is None:
            return False
        return has_route(self._session.contact_book.get_by_name(peer_name))
    def get_saved_repeater_password(self, peer_name: str) -> str | None:
        return self._repeater_password_store.get_password(peer_name)

    def delete_saved_repeater_password(self, peer_name: str) -> None:
        self._repeater_password_store.delete_password(peer_name)

    def _get_local_telemetry(self) -> dict:
        """Provide local telemetry data for inbound requests."""
        pos = self._resolve_position(use_settings=self._settings.allow_telemetry)
        return {
            "allow": self._settings.allow_telemetry,
            "favorites_only": self._settings.telemetry_favorites_only,
            "lat": pos[0] if pos else None,
            "lon": pos[1] if pos else None,
            "voltage": self._read_battery_voltage(),
        }

    def _is_peer_favorite(self, public_key_hex: str) -> bool:
        key_lower = public_key_hex.lower()
        return any(
            peer.is_favorite
            for peer in self._peers.values()
            if peer.public_key and peer.public_key.lower() == key_lower
        )

    @staticmethod
    def _read_battery_voltage() -> float | None:
        try:
            with open("/sys/class/power_supply/axp20x-battery/voltage_now") as f:
                return int(f.read().strip()) / 1_000_000
        except (FileNotFoundError, ValueError, OSError):
            return None

    def _seed_contact_book(self) -> None:
        """Populate the session's contact book with known peers that have public keys."""
        book = self._session.contact_book
        for peer in self._peers.values():
            if not peer.public_key:
                continue
            book.add_contact({"name": peer.display_name, "public_key": peer.public_key})
            contact = book.get_by_name(peer.display_name)
            # Never heard (e.g. added by hand): its route is unknown, so leave it to flood. The
            # store saves an empty path as "direct", which would send to it with no relays.
            if contact is not None and peer.last_path is not None and peer.last_advert_time is not None:
                if not peer.last_path:
                    contact.out_path = []
                    contact.out_path_len = 0
                else:
                    hash_size = len(peer.last_path[0]) // 2 or 1
                    contact.out_path = list(bytes.fromhex("".join(peer.last_path)))
                    contact.out_path_len = ((hash_size - 1) << 6) | len(peer.last_path)

    def _sync_contact_to_book(
        self,
        name: str,
        public_key: str,
        inbound_path: bytes | None = None,
        path_len_encoded: int | None = None,
    ) -> None:
        """Add or update a single contact in the session's contact book."""
        if not self._connected:
            return
        book = self._session.contact_book
        book.add_contact({"name": name, "public_key": public_key})
        if path_len_encoded is not None:
            contact = book.get_by_name(name)
            # [route-pref patch] An advert heard via a relay must not replace a
            # shorter known route: the last copy to arrive used to win, so a
            # weak multi-hop copy overwrote the direct route to a nearby repeater.
            if (
                contact is not None
                and getattr(contact, "out_path_len", -1) >= 0
                and (path_len_encoded & 0x3F) > (contact.out_path_len & 0x3F)
            ):
                contact = None
            if contact is not None:
                contact.out_path = list(inbound_path or b"")
                contact.out_path_len = path_len_encoded

    def set_event_notify(self, notify_fn: Callable[[], None]) -> None:
        self._event_notify = notify_fn
        self._session.set_event_notify(notify_fn)

    def _append_event(self, event: MeshEventDict) -> None:
        self._event_buffer.append(event)
        self._append_history(event)
        if self._event_notify is not None:
            try:
                self._event_notify()
            except Exception:  # noqa: BLE001
                pass

    def _append_history(self, event: MeshEventDict) -> None:
        self._event_history.append(event)
        if len(self._event_history) > 500:
            self._event_history = self._event_history[-500:]

    def _new_session(self) -> OpenHopCoreSession:
        runtime = runtime_config_from_settings(self._settings)
        session = OpenHopCoreSession(runtime)
        if self._event_notify is not None:
            session.set_event_notify(self._event_notify)
        return session
