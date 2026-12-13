"""Overwatch's HTTP API, as far as Home Assistant needs it.

Overwatch hands an API token the camera list (with the login for its go2rtc
RTSP restream on the LAN), each camera's snapshot, WebRTC live view (it answers
the Home Assistant app's offer), from Overwatch 0.32 one-time tickets the
sidebar panel swaps for a view-only session and, later, a stream of its
notifications (Server-Sent Events) with the picture each one was sent with.

Once Overwatch refuses the token (401), every later call fails at once without
reaching Overwatch, so a revoked token stops all traffic (camera cards polling
snapshots included) until the entry reloads with a new one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
import logging
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

# Never log the token, a ticket or the RTSP login: only the method, path and status.
_LOGGER = logging.getLogger(__name__)

# Seconds a panel ticket may take: less than the frame waits for it.
PANEL_TICKET_TIMEOUT = 8

# The notification stream has no end, so no total timeout. Overwatch sends a
# ping every 25 s: a connection silent for 75 s (three missed pings) is dead.
STREAM_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=75)


class OverwatchError(Exception):
    """Overwatch couldn't be reached, or answered with an error."""


class OverwatchAuthError(OverwatchError):
    """The token was refused."""


class OverwatchNotOverwatch(OverwatchError):
    """The address answered, but not as Overwatch (a sign-in page in front of it, another service)."""

    def __init__(self, message: str = "the address answered, but not as Overwatch") -> None:
        super().__init__(message)


class OverwatchForbidden(OverwatchError):
    """Overwatch (or a proxy in front of it) refused this call: 403.

    The message is Overwatch's own reason when it gave one.
    """


class OverwatchRateLimited(OverwatchError):
    """Overwatch is refusing attempts from this address for a few minutes.

    Only Overwatch before 0.32 says this to a token: it counted refused tokens
    against the address's sign-in limit. The notification stream says it too,
    when the token already holds as many streams as Overwatch allows.
    """


class OverwatchNotFound(OverwatchError):
    """Overwatch has no such route (an older version) or no such thing (a picture that's gone)."""


@dataclass(frozen=True)
class RTSP:
    port: int
    username: str
    password: str


@dataclass(frozen=True)
class OverwatchCamera:
    id: str
    name: str
    manufacturer: str | None
    model: str | None
    main: str
    sub: str | None


@dataclass(frozen=True)
class Cameras:
    rtsp: RTSP | None  # None: the restream isn't reachable from the LAN
    cameras: dict[str, OverwatchCamera]
    webrtc: bool = False  # Overwatch answers WebRTC offers (0.13 and later)
    url: str | None = None  # where links into the web app point from anywhere (0.15 and later)
    embed: bool = False  # Overwatch lets this Home Assistant frame it (0.18 and later)
    instance_id: str | None = None  # Overwatch's own id, stable across addresses (0.32 and later)
    panel: bool = False  # the token has a view-only account the panel signs in as (0.32 and later)
    webrtc_remote: bool | None = None  # Overwatch has a WebRTC router port; None: it didn't say (before 0.32)


class OverwatchAPI:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self._session = session
        self.url = url.rstrip("/")
        self._token = token
        self._refused = False  # the token got a 401: don't send it again

    @property
    def host(self) -> str:
        return urlsplit(self.url).hostname or ""

    async def _get(self, path: str, params: dict | None = None) -> aiohttp.ClientResponse:
        return await self._request("GET", path, params)

    async def _request(
        self,
        method: str,
        path: str,
        params: dict | None = None,
        data: str | None = None,
        json_body: Any = None,
        timeout: float | aiohttp.ClientTimeout = 15,
        extra_headers: dict[str, str] | None = None,
    ) -> aiohttp.ClientResponse:
        if self._refused:
            raise OverwatchAuthError("Overwatch refused the token")
        headers = {"Authorization": f"Bearer {self._token}", **(extra_headers or {})}
        if data is not None:
            headers["Content-Type"] = "application/sdp"
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            res = await self._session.request(
                method,
                self.url + path,
                params=params,
                data=data,
                json=json_body,
                headers=headers,
                timeout=timeout if isinstance(timeout, aiohttp.ClientTimeout) else aiohttp.ClientTimeout(total=timeout),
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("%s %s: %s", method, path, type(err).__name__)
            raise OverwatchError(f"can't reach Overwatch: {err}") from err
        if res.status != 200:
            _LOGGER.debug("%s %s: HTTP %s", method, path, res.status)
        if res.status == 401:
            res.release()
            self._refused = True
            raise OverwatchAuthError("Overwatch refused the token")
        if res.status == 429:
            res.release()
            raise OverwatchRateLimited("Overwatch is refusing attempts from this address for a few minutes")
        # A 403 is a valid token on a route it may not use (a panel ticket with no
        # account picked, say), or a proxy in front of Overwatch refusing: a new
        # token wouldn't help, so no reauth. Overwatch says why in {"error"}.
        if res.status == 403:
            message = "Overwatch refused this request"
            try:
                body = await res.json(content_type=None)
                if isinstance(body, dict) and isinstance(body.get("error"), str) and body["error"]:
                    message = body["error"]
            except (aiohttp.ClientError, ValueError):
                pass
            finally:
                res.release()
            raise OverwatchForbidden(message)
        if res.status == 404:
            res.release()
            raise OverwatchNotFound("Overwatch answered HTTP 404")
        if res.status != 200:
            res.release()
            raise OverwatchError(f"Overwatch answered HTTP {res.status}")
        return res

    @staticmethod
    async def _json(res: aiohttp.ClientResponse) -> Any:
        """The body as JSON; a web page or anything else isn't Overwatch."""
        try:
            return await res.json()
        except (aiohttp.ContentTypeError, ValueError) as err:
            raise OverwatchNotOverwatch() from err

    async def cameras(self) -> Cameras:
        res = await self._get("/api/homeassistant/cameras")
        data = await self._json(res)
        try:
            return _parse_cameras(data)
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            _LOGGER.debug("GET /api/homeassistant/cameras: unexpected answer (%s)", type(err).__name__)
            raise OverwatchNotOverwatch() from err

    async def snapshot(self, camera_id: str, width: int | None = None) -> bytes:
        params = {"width": str(width)} if width else None
        res = await self._get(f"/api/cameras/{quote(camera_id, safe='')}/snapshot", params)
        return await res.read()

    async def webrtc_offer(self, camera_id: str, offer: str, sub: bool = False) -> str:
        """Overwatch's go2rtc answers the app's SDP offer (its candidates included)."""
        params = {"stream": "sub"} if sub else None
        res = await self._request("POST", f"/api/cameras/{quote(camera_id, safe='')}/webrtc", params, offer)
        return await res.text()

    async def panel_ticket(self, ha_user_id: str, label: str) -> tuple[str, int]:
        """A one-time ticket (60 s) the panel's frame swaps for a view-only session.

        Overwatch 0.32 and later, once an account is picked for the token in its
        Settings → Home Assistant. Never log the ticket.
        """
        res = await self._request(
            "POST",
            "/api/homeassistant/panel-ticket",
            json_body={"haUserId": ha_user_id, "label": label},
            # Inside the frame's wait (10 s, web/src/lib/embed.ts), so a slow
            # Overwatch ends as "couldn't reach" there, not as a ticket nobody gets.
            timeout=PANEL_TICKET_TIMEOUT,
        )
        data = await self._json(res)
        ticket = data.get("ticket") if isinstance(data, dict) else None
        if not isinstance(ticket, str) or not ticket.startswith("owp_"):
            raise OverwatchNotOverwatch("Overwatch's answer had no ticket")
        expires = data.get("expiresIn")
        return ticket, expires if isinstance(expires, int) and not isinstance(expires, bool) else 60

    async def notifications(
        self, last_id: str | None, on_open: Callable[[], None] | None = None
    ) -> AsyncIterator[SSEEvent]:
        """Overwatch's notifications as they're sent, until the stream ends.

        With `last_id` Overwatch first replays what was sent after it (up to
        10 minutes back), so a reconnect doesn't lose any. `on_open` is called
        once Overwatch has accepted the stream, before any event: a quiet
        stream is still a connected one. Raises OverwatchAuthError (401),
        OverwatchNotFound (an Overwatch without the stream), OverwatchRateLimited
        (429: the token holds too many streams) or OverwatchError.
        """
        headers = {"Accept": "text/event-stream", "Cache-Control": "no-cache"}
        if last_id:
            headers["Last-Event-ID"] = last_id
        res = await self._request(
            "GET", "/api/homeassistant/notifications", timeout=STREAM_TIMEOUT, extra_headers=headers
        )
        try:
            if on_open is not None:
                on_open()
            parser = SSEParser()
            stream = res.content
            while True:
                try:
                    line = await stream.readline()
                except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                    _LOGGER.debug("GET /api/homeassistant/notifications: %s", type(err).__name__)
                    raise OverwatchError(f"the notification stream broke: {type(err).__name__}") from err
                if not line:  # Overwatch closed it (a restart, the token's streams ended)
                    return
                if (event := parser.feed(line.decode("utf-8", "replace"))) is not None:
                    yield event
        finally:
            # Not release(): the rest of an endless body must not be read.
            res.close()

    async def notification_snapshot(self, notification_id: str) -> bytes | None:
        """The picture a notification was sent with; None once Overwatch no longer has it."""
        try:
            res = await self._get(f"/api/homeassistant/notifications/{quote(notification_id, safe='')}/snapshot")
        except OverwatchNotFound:
            return None
        try:
            return await res.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            raise OverwatchError(f"can't fetch the picture: {type(err).__name__}") from err

    def camera_page(self, camera_id: str, base: str | None) -> str:
        """The camera's page in the web app (live view and its timeline)."""
        return f"{base or self.url}/cameras/{quote(camera_id, safe='')}"

    def stream_url(self, rtsp: RTSP, path: str) -> str:
        """The restream URL for a go2rtc stream, with the login in it."""
        login = f"{quote(rtsp.username, safe='')}:{quote(rtsp.password, safe='')}@"
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"rtsp://{login}{host}:{rtsp.port}/{quote(path, safe='')}"


@dataclass(frozen=True)
class SSEEvent:
    event: str  # "message" when the stream didn't name one
    data: str
    id: str  # the stream's last event id so far (it carries over to events without one)


class SSEParser:
    """Server-Sent Events, a line at a time (as the HTML standard reads them).

    `id:` sets the last event id, which every later event carries until another
    `id:` changes it; `data:` lines join with newlines; lines starting with `:`
    are comments (Overwatch's pings); a blank line ends the event. An event with
    no data isn't dispatched, but its id still counts.
    """

    def __init__(self) -> None:
        self.last_id = ""
        self._event = ""
        self._data: list[str] = []

    def feed(self, line: str) -> SSEEvent | None:
        line = line.rstrip("\r\n")
        if not line:
            return self._dispatch()
        if line.startswith(":"):
            return None
        field, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if field == "event":
            self._event = value
        elif field == "data":
            self._data.append(value)
        elif field == "id" and "\0" not in value:
            self.last_id = value
        # "retry" and unknown fields: nothing to do (the listener has its own backoff).
        return None

    def _dispatch(self) -> SSEEvent | None:
        event, data = self._event or "message", self._data
        self._event, self._data = "", []
        if not data:
            return None
        return SSEEvent(event=event, data="\n".join(data), id=self.last_id)


def _str(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("not a string")
    return value


def _parse_cameras(data: Any) -> Cameras:
    """Overwatch's camera list, checked: a field of the wrong kind raises."""
    if not isinstance(data, dict):
        raise TypeError("not an object")
    rtsp = data.get("rtsp")
    if rtsp is not None:
        port = rtsp["port"]
        if not isinstance(port, int) or isinstance(port, bool):
            raise TypeError("rtsp port")
        rtsp = RTSP(port, _str(rtsp["username"]), _str(rtsp["password"]))
    cameras = data.get("cameras", [])
    if not isinstance(cameras, list):
        raise TypeError("cameras")
    parsed: dict[str, OverwatchCamera] = {}
    for c in cameras:
        if not isinstance(c, dict):
            raise TypeError("camera")
        parsed[_str(c["id"])] = OverwatchCamera(
            id=c["id"],
            name=_str(c["name"]),
            manufacturer=c.get("manufacturer") or None,
            model=c.get("model") or None,
            main=_str(c["main"]),
            sub=c.get("sub") or None,
        )
    instance_id = data.get("instanceId")
    webrtc_remote = data.get("webrtcRemote")
    return Cameras(
        rtsp=rtsp,
        cameras=parsed,
        webrtc=bool(data.get("webrtc")),
        url=(data.get("url") or "").rstrip("/") or None,
        embed=bool(data.get("embed")),
        instance_id=instance_id if isinstance(instance_id, str) and instance_id else None,
        panel=data.get("panel") is True,
        webrtc_remote=webrtc_remote if isinstance(webrtc_remote, bool) else None,
    )
