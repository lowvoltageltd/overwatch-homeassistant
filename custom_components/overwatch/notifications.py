"""Overwatch's notifications, on the phones picked in the options.

Overwatch decides what notifies (its rules in Settings → Notifications, the
"Home Assistant app" channel on); Home Assistant decides who hears about it
(the notify targets in this integration's options). Each entry keeps a stream
open to Overwatch (Server-Sent Events) and, for each notification:
1. fires `overwatch_notification` on the event bus, for automations;
2. triggers the camera's event entity;
3. fetches the picture once, keeps it here and hands the phones a signed link
   to it (the companion app loads it through Home Assistant, from anywhere,
   whether or not Overwatch is reachable from there);
4. calls each picked notify service, with a tap that opens the moment in the
   sidebar panel (or Overwatch's own link when there's no panel).

The stream reconnects by itself and resumes from the last notification it saw:
Overwatch replays the ones sent while it was away (up to 10 minutes). That id is
also saved to Home Assistant's storage, so a restart of Home Assistant resumes
from it too.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import timedelta
import json
import logging
import time
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.http import KEY_HASS
from homeassistant.helpers.storage import Store

from .api import (
    OverwatchAPI,
    OverwatchAuthError,
    OverwatchError,
    OverwatchForbidden,
    OverwatchNotFound,
    OverwatchRateLimited,
    SSEEvent,
)
from .const import CONF_NOTIFY_TARGETS, DOMAIN, EVENT_NOTIFICATION, signal_notification
from .coordinator import OverwatchConfigEntry
from .panel import registered_panel_path

_LOGGER = logging.getLogger(__name__)

# Reconnecting: 1 s, doubling to a minute; back to 1 s once a stream has stayed
# up a minute (so one blip after hours connected doesn't wait long).
BACKOFF_MIN = 1.0
BACKOFF_MAX = 60.0
STABLE_AFTER = 60.0
# An Overwatch without the stream (older than this integration, which answers a
# token 403 for it, or 404): look again now and then, so updating Overwatch is
# enough to start notifications.
RETRY_NOT_FOUND = 600.0
# The token already holds as many streams as Overwatch allows (another Home
# Assistant, a restore running beside this one).
RETRY_RATE_LIMITED = 60.0

# Pictures kept for the phones: a phone may open a notification hours later.
IMAGE_CACHE_SIZE = 100
IMAGE_TTL = 24 * 3600.0
IMAGE_URL = "/api/overwatch/notification/{entry_id}/{notification_id}.jpg"

# The last notification's id, in .storage, so a restart resumes the stream.
# Written a moment after it changes, and at shutdown whatever is pending.
STORAGE_VERSION = 1
STORAGE_KEY = f"{DOMAIN}.notifications.{{entry_id}}"
SAVE_DELAY = 2.0


async def _wait(seconds: float) -> None:
    """Sleep between attempts (a separate function so tests can skip the wait)."""
    await asyncio.sleep(seconds)


def _now() -> float:
    return time.monotonic()


@dataclass
class _Memory:
    store: Store[dict[str, Any]]
    last_id: str | None = None
    loaded: bool = False
    images: OrderedDict[str, tuple[bytes, float]] = field(default_factory=OrderedDict)


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, STORAGE_KEY.format(entry_id=entry_id))


def memory(hass: HomeAssistant, entry_id: str) -> _Memory:
    """What an entry's listener keeps between reloads; its last id also outlives a restart."""
    kept = hass.data.setdefault(DOMAIN, {}).setdefault("notification_memory", {})
    if entry_id not in kept:
        kept[entry_id] = _Memory(store=_store(hass, entry_id))
    return kept[entry_id]


async def async_forget(hass: HomeAssistant, entry_id: str) -> None:
    """Drop a removed entry's memory and its saved id."""
    kept = hass.data.get(DOMAIN, {}).get("notification_memory", {}).pop(entry_id, None)
    await (kept.store if kept is not None else _store(hass, entry_id)).async_remove()


class NotificationListener:
    """One entry's stream of notifications, and what it delivered."""

    def __init__(self, hass: HomeAssistant, entry: OverwatchConfigEntry, api: OverwatchAPI) -> None:
        self.hass = hass
        self.entry = entry
        self.api = api
        # For diagnostics: never the token.
        self.connected = False
        self.last_error: str | None = None
        self.delivered = 0
        self._missing_targets: set[str] = set()
        # Kept across reloads (an options change reloads the entry): the stream
        # resumes where it was, and pictures already sent to phones still load.
        self._memory = memory(hass, entry.entry_id)
        self._images = self._memory.images

    @property
    def last_id(self) -> str | None:
        return self._memory.last_id

    @last_id.setter
    def last_id(self, value: str | None) -> None:
        if value == self._memory.last_id:
            return
        self._memory.last_id = value
        kept = self._memory
        kept.store.async_delay_save(lambda: {"last_id": kept.last_id}, SAVE_DELAY)

    async def _load(self) -> None:
        """The id saved before Home Assistant restarted, once per entry."""
        if self._memory.loaded:
            return
        self._memory.loaded = True
        try:
            saved = await self._memory.store.async_load()
        except Exception:  # noqa: BLE001 - a damaged file mustn't stop notifications
            _LOGGER.warning("Couldn't read the last Overwatch notification's id: starting from now")
            return
        last_id = saved.get("last_id") if isinstance(saved, dict) else None
        # A notification seen since (a reload while this was loading) is newer.
        if isinstance(last_id, str) and last_id and self._memory.last_id is None:
            self._memory.last_id = last_id

    # The stream.

    async def run(self) -> None:
        """Keep the stream open until the entry unloads (which cancels this) or the token is refused."""
        await self._load()
        backoff = BACKOFF_MIN
        told_not_found = False
        while True:
            opened: float | None = None

            def on_open() -> None:
                nonlocal opened
                opened = _now()
                self.connected = True
                self.last_error = None

            try:
                async for event in self.api.notifications(self.last_id, on_open):
                    self._handle(event)
                self.last_error = "Overwatch closed the stream"
                delay = None
            except asyncio.CancelledError:
                self.connected = False
                raise
            except OverwatchAuthError:
                # A revoked token: ask for a new one; the new entry starts a new listener.
                self.connected = False
                self.last_error = "Overwatch refused the token"
                self.entry.async_start_reauth(self.hass)
                return
            except (OverwatchNotFound, OverwatchForbidden) as err:
                # An Overwatch from before the stream refuses a token any route
                # it doesn't know with 403 ("an API token can't do that"),
                # before it gets as far as a 404. A proxy refusing is just as
                # unlikely to change within the hour, so both wait the same.
                if not told_not_found:
                    _LOGGER.info(
                        "Overwatch at %s has no notification stream yet (%s): update Overwatch for notifications in Home Assistant",
                        self.api.host,
                        err,
                    )
                    told_not_found = True
                self.last_error = f"this Overwatch has no notification stream (update Overwatch): {err}"
                delay = RETRY_NOT_FOUND
            except OverwatchRateLimited:
                self.last_error = "this token already holds as many streams as Overwatch allows"
                delay = RETRY_RATE_LIMITED
            except OverwatchError as err:
                self.last_error = str(err)
                delay = None
            except Exception as err:  # noqa: BLE001 - a bug here mustn't end notifications for good
                _LOGGER.exception("Overwatch's notification stream failed")
                self.last_error = f"unexpected error: {type(err).__name__}"
                delay = None
            self.connected = False
            if opened is not None and _now() - opened >= STABLE_AFTER:
                backoff = BACKOFF_MIN
            if delay is None:
                delay = backoff
                backoff = min(backoff * 2, BACKOFF_MAX)
            _LOGGER.debug("notification stream: %s; again in %.0f s", self.last_error, delay)
            await _wait(delay)

    @callback
    def _handle(self, event: SSEEvent) -> None:
        if event.id:
            self.last_id = event.id
        if event.event != "notification":
            return
        try:
            note = json.loads(event.data)
        except ValueError:
            _LOGGER.debug("notification %s: not JSON", event.id)
            return
        if not isinstance(note, dict) or not isinstance(note.get("id"), str) or not note["id"]:
            _LOGGER.debug("notification %s: unexpected shape", event.id)
            return
        self.delivered += 1
        self.hass.bus.async_fire(EVENT_NOTIFICATION, {**note, "entry_id": self.entry.entry_id})
        async_dispatcher_send(self.hass, signal_notification(self.entry.entry_id), note)
        # The picture and the phones off the stream's loop, so a slow fetch or
        # push service doesn't hold up the notifications behind it.
        self.entry.async_create_background_task(
            self.hass, self._deliver(note), f"overwatch notification {note['id']}"
        )

    # The phones.

    async def _deliver(self, note: dict[str, Any]) -> None:
        targets = self._targets()
        if not targets:  # nobody to tell: the picture isn't needed either
            return
        image = None
        if note.get("snapshot") is True:
            image = await self._fetch_image(note["id"])
        payload = build_payload(note, image, self.open_path(note))
        await asyncio.gather(*(self._notify(target, payload) for target in targets))

    def _targets(self) -> list[str]:
        """The picked notify services that exist now; a removed one is skipped, with a warning once."""
        targets = []
        for target in self.entry.options.get(CONF_NOTIFY_TARGETS) or []:
            if self.hass.services.has_service("notify", target):
                self._missing_targets.discard(target)
                targets.append(target)
            elif target not in self._missing_targets:
                self._missing_targets.add(target)
                _LOGGER.warning(
                    "notify.%s no longer exists: Overwatch's notifications skip it (pick phones again in the integration's options)",
                    target,
                )
        return targets

    async def _notify(self, target: str, payload: dict[str, Any]) -> None:
        try:
            await self.hass.services.async_call("notify", target, payload, blocking=True)
        except (HomeAssistantError, vol.Invalid, ValueError) as err:
            _LOGGER.warning("notify.%s failed for an Overwatch notification: %s", target, err)

    def open_path(self, note: dict[str, Any]) -> str:
        """Where a tap goes: the moment in the sidebar panel, else Overwatch's own link ("" for none)."""
        if (panel := registered_panel_path(self.hass, self.entry)) is not None:
            path = note.get("path") or ""
            return f"/{panel}{path}" if path.startswith("/") else f"/{panel}"
        link = note.get("link")
        return link if isinstance(link, str) else ""

    # Pictures.

    async def _fetch_image(self, notification_id: str) -> str | None:
        """Fetch the picture once and keep it; the signed path phones load it from."""
        if self.image(notification_id) is None:
            try:
                data = await self.api.notification_snapshot(notification_id)
            except OverwatchError as err:
                _LOGGER.debug("notification %s: picture failed: %s", notification_id, err)
                return None
            if not data:
                return None
            self._images[notification_id] = (data, _now())
            while len(self._images) > IMAGE_CACHE_SIZE:
                self._images.popitem(last=False)
        path = IMAGE_URL.format(entry_id=self.entry.entry_id, notification_id=notification_id)
        # Signed as Home Assistant's read-only content user, not whoever happens
        # to be on the websocket: the link has to work for every phone.
        return async_sign_path(self.hass, path, timedelta(seconds=IMAGE_TTL), use_content_user=True)

    def image(self, notification_id: str) -> bytes | None:
        """A kept picture, while it's within its day."""
        kept = self._images.get(notification_id)
        if kept is None:
            return None
        if _now() - kept[1] > IMAGE_TTL:
            del self._images[notification_id]
            return None
        self._images.move_to_end(notification_id)
        return kept[0]

    def diagnostics(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "last_id": self.last_id,
            "last_error": self.last_error,
            "delivered": self.delivered,
            "pictures_kept": len(self._images),
        }


def build_payload(note: dict[str, Any], image: str | None, open_path: str) -> dict[str, Any]:
    """The notify service call for one notification, for both companion apps."""
    camera = note.get("camera") or ""
    kind = note.get("kind") or ""
    group = f"overwatch-{camera or 'notice'}"
    data: dict[str, Any] = {
        # Android replaces an older notification with the same tag: one per camera and kind.
        "tag": f"{group}-{kind}",
        "group": group,
        "push": {"thread-id": group},
    }
    if image:
        data["image"] = image
    if open_path:
        data["url"] = open_path  # iOS
        data["clickAction"] = open_path  # Android
    if note.get("critical") is True:
        # A doorbell: through Focus on iOS, at once and on its own channel on Android.
        data["push"]["interruption-level"] = "time-sensitive"
        data["priority"] = "high"
        data["ttl"] = 0
        data["channel"] = "Overwatch doorbell"
    else:
        data["channel"] = "Overwatch"
    return {"title": note.get("title") or "Overwatch", "message": note.get("body") or "", "data": data}


class NotificationImageView(HomeAssistantView):
    """A notification's picture, kept by the integration; phones get a signed link to it."""

    url = "/api/overwatch/notification/{entry_id}/{notification_id:[0-9A-Za-z_-]+}.jpg"
    name = "api:overwatch:notification"
    requires_auth = True

    async def get(self, request: web.Request, entry_id: str, notification_id: str) -> web.Response:
        hass = request.app[KEY_HASS]
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            return web.Response(status=404)
        listener = entry.runtime_data.notifications
        data = listener.image(notification_id) if listener is not None else None
        if data is None:
            return web.Response(status=404)
        return web.Response(
            body=data,
            content_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )
