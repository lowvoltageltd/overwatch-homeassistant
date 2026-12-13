"""Overwatch's notifications: the stream, the phones, the pictures and the event entities."""

import asyncio
from collections.abc import Callable
from datetime import timedelta
import json
import logging

import aiohttp
import pytest
from yarl import URL as YURL

from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker, AiohttpClientMockResponse

from custom_components.overwatch import notifications
from custom_components.overwatch.api import SSEEvent, SSEParser
from custom_components.overwatch.const import CONF_NOTIFY_TARGETS, CONF_PANEL_ACCESS, CONF_STREAM, DOMAIN, EVENT_TYPES
from custom_components.overwatch.notifications import build_payload

from .test_overwatch import DOORBELL, INSTANCE, STREET, TOKEN, URL, answer, setup

STREAM = f"{URL}/api/homeassistant/notifications"
JPEG = b"\xff\xd8jpeg\xff\xd9"

DETECTION = {
    "id": "1765500000000001",
    "kind": "detection",
    "camera": "door-bell",
    "name": "Door Bell",
    "class": "person",
    "classes": ["person"],
    "label": "",
    "title": "Person · Door Bell",
    "body": "Person at 3:04:05 pm",
    "t": 1765500000000,
    "link": "https://nvr.example.com/cameras/door-bell?t=1765500000000",
    "path": "/cameras/door-bell?t=1765500000000",
    "snapshot": True,
    "critical": False,
}
DOORBELL_PRESS = {
    **DETECTION,
    "id": "1765500000000002",
    "class": "doorbell",
    "classes": ["doorbell"],
    "title": "Doorbell · Door Bell",
    "body": "Someone's at the door",
    "critical": True,
}
HEALTH = {
    **DETECTION,
    "id": "1765500000000003",
    "kind": "health",
    "class": "offline",
    "classes": [],
    "title": "Door Bell is offline",
    "body": "Since 3:04:05 pm",
    "snapshot": False,
}
NOTICE = {
    **DETECTION,
    "id": "1765500000000004",
    "kind": "notice",
    "camera": "",
    "name": "",
    "class": "",
    "classes": [],
    "title": "Sign-ins paused",
    "body": "Too many failed sign-ins from 203.0.113.9",
    "link": "https://nvr.example.com/settings",
    "path": "/settings",
    "snapshot": False,
}


def sse(*notes: dict, comment: bool = True) -> bytes:
    """A stream body as Overwatch writes it: a comment first, then each notification."""
    out = ": connected\n\n" if comment else ""
    for note in notes:
        out += f"id: {note['id']}\nevent: notification\ndata: {json.dumps(note)}\n\n"
    return out.encode()


class Waits:
    """Stands in for the listener's sleep: records each wait, and ends the listener after `limit`."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)
        if len(self.delays) >= self.limit:
            # Ends the listener's task as if the entry unloaded.
            raise asyncio.CancelledError


def streams(*responses: Callable[[], AiohttpClientMockResponse] | AiohttpClientMockResponse, gate: asyncio.Event | None = None):
    """A side effect answering each connection with the next response (the last one repeats)."""
    queue = list(responses)

    async def side_effect(method, url, data):
        if gate is not None:
            await gate.wait()
        response = queue.pop(0) if len(queue) > 1 else queue[0]
        return response() if callable(response) else response

    return side_effect


def ok(body: bytes) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse("GET", YURL(STREAM), status=200, response=body)


def status(code: int) -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse("GET", YURL(STREAM), status=code)


def old_overwatch() -> AiohttpClientMockResponse:
    """What an Overwatch from before the stream answers a token for it: 403 before routing."""
    return AiohttpClientMockResponse(
        "GET", YURL(STREAM), status=403, json={"error": "an API token can't do that"}
    )


def broken() -> AiohttpClientMockResponse:
    return AiohttpClientMockResponse("GET", YURL(STREAM), exc=aiohttp.ClientConnectionError())


def stream_calls(aioclient_mock: AiohttpClientMocker) -> list:
    return [c for c in aioclient_mock.mock_calls if str(c[1]) == STREAM]


async def finished(hass: HomeAssistant, waits: Waits) -> None:
    """Until the listener has waited `limit` times, and its deliveries are done."""
    for _ in range(500):
        if len(waits.delays) >= waits.limit:
            break
        await asyncio.sleep(0.01)
    assert len(waits.delays) >= waits.limit, waits.delays
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.fixture
def phones(hass: HomeAssistant) -> dict[str, list[ServiceCall]]:
    """Two companion-app phones and another notify service, recording their calls."""
    calls: dict[str, list[ServiceCall]] = {}
    for name in ("mobile_app_pixel", "mobile_app_iphone", "living_room_tv"):
        calls[name] = []
        hass.services.async_register("notify", name, lambda call, name=name: calls[name].append(call))
    return calls


# The SSE parser.


def test_sse_parser() -> None:
    parser = SSEParser()
    lines = [
        ": connected",
        "",
        "id: 7",
        "event: notification",
        "data: {\"a\":",
        "data:1}",
        "",
        ": ping\r\n",
        "data: carried\r\n",  # no id: carries the last one
        "\r\n",
        "id: 9",  # an id with no data isn't an event, but counts
        "",
        "event: other",
        "data",  # a field with no colon: empty data
        "",
    ]
    events = [e for line in lines if (e := parser.feed(line + "\n" if not line.endswith("\n") else line)) is not None]
    assert events == [
        SSEEvent(event="notification", data='{"a":\n1}', id="7"),
        SSEEvent(event="message", data="carried", id="7"),
        SSEEvent(event="other", data="", id="9"),
    ]
    assert parser.last_id == "9"


# The stream.


async def test_resumes_with_last_event_id(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    waits = Waits(limit=3)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(STREAM, side_effect=streams(ok(sse(DETECTION)), ok(sse(DOORBELL_PRESS)), ok(b": connected\n\n")))
    entry = await setup(hass)
    await finished(hass, waits)

    calls = stream_calls(aioclient_mock)
    assert len(calls) >= 3
    assert calls[0][3]["Authorization"] == f"Bearer {TOKEN}" and "Last-Event-ID" not in calls[0][3]
    assert calls[1][3]["Last-Event-ID"] == DETECTION["id"]
    assert calls[2][3]["Last-Event-ID"] == DOORBELL_PRESS["id"]
    # Survives a reload (an options change), so nothing sent meanwhile is lost.
    assert entry.runtime_data.notifications.last_id == DOORBELL_PRESS["id"]
    assert entry.runtime_data.notifications.delivered == 2


async def test_restart_resumes_from_the_saved_id(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage, monkeypatch
) -> None:
    """Home Assistant restarted: the stream asks for what it missed, from the id saved before."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id=URL, data={CONF_URL: URL, CONF_TOKEN: TOKEN}, entry_id="restarted")
    key = notifications.STORAGE_KEY.format(entry_id=entry.entry_id)
    hass_storage[key] = {"version": notifications.STORAGE_VERSION, "minor_version": 1, "key": key, "data": {"last_id": DETECTION["id"]}}
    waits = Waits(limit=2)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(STREAM, side_effect=streams(ok(sse(DOORBELL_PRESS)), ok(b": connected\n\n")))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await finished(hass, waits)

    calls = stream_calls(aioclient_mock)
    assert calls[0][3]["Last-Event-ID"] == DETECTION["id"]
    assert calls[1][3]["Last-Event-ID"] == DOORBELL_PRESS["id"]
    # The newer id is saved a moment later, for the next restart.
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=notifications.SAVE_DELAY + 1))
    await hass.async_block_till_done()
    assert hass_storage[key]["data"] == {"last_id": DOORBELL_PRESS["id"]}

    # Removing the entry removes what it saved.
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_unreadable_saved_id_starts_from_now(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage, monkeypatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=URL, data={CONF_URL: URL, CONF_TOKEN: TOKEN}, entry_id="damaged")
    key = notifications.STORAGE_KEY.format(entry_id=entry.entry_id)
    hass_storage[key] = {"version": notifications.STORAGE_VERSION, "minor_version": 1, "key": key, "data": {"last_id": 12}}
    waits = Waits(limit=1)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(STREAM, side_effect=streams(ok(b": connected\n\n")))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await finished(hass, waits)
    assert "Last-Event-ID" not in stream_calls(aioclient_mock)[0][3]


async def test_backoff(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    waits = Waits(limit=10)
    monkeypatch.setattr(notifications, "_wait", waits)
    # Each open stream looks like it stayed up a minute.
    clock = iter(range(0, 10_000, 61))
    monkeypatch.setattr(notifications, "_now", lambda: float(next(clock)))
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(
        STREAM,
        side_effect=streams(*[broken] * 8, ok(b": connected\n\n"), broken),
    )
    entry = await setup(hass)
    await finished(hass, waits)
    # Doubling to a minute; back to 1 s after a stream that stayed up a minute.
    assert waits.delays == [1, 2, 4, 8, 16, 32, 60, 60, 1, 2]
    assert entry.runtime_data.notifications.connected is False
    assert entry.runtime_data.notifications.last_error.startswith("can't reach Overwatch")


async def test_older_overwatch_and_too_many_streams(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch, caplog
) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.overwatch")
    waits = Waits(limit=4)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(STREAM, side_effect=streams(old_overwatch, status(404), status(429), status(500)))
    entry = await setup(hass)
    await finished(hass, waits)
    # No stream (an older Overwatch: 403 for the token, or 404): every 10
    # minutes, said once. Too many streams: a minute.
    assert waits.delays == [600, 600, 60, 1]
    assert caplog.text.count("has no notification stream") == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("custom_components")]
    assert entry.runtime_data.notifications.last_error == "Overwatch answered HTTP 500"


async def test_revoked_token_asks_again(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    waits = Waits(limit=1)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    gate = asyncio.Event()
    aioclient_mock.get(STREAM, side_effect=streams(status(401), gate=gate))
    entry = await setup(hass)
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" and f["context"]["entry_id"] == entry.entry_id for f in flows)
    # It stopped: no waiting, no second attempt.
    assert waits.delays == [] and len(stream_calls(aioclient_mock)) == 1


# The phones.


def test_payload_detection() -> None:
    payload = build_payload(DETECTION, "/api/overwatch/notification/e/1.jpg?authSig=x", "/overwatch/cameras/door-bell?t=1")
    assert payload == {
        "title": "Person · Door Bell",
        "message": "Person at 3:04:05 pm",
        "data": {
            "image": "/api/overwatch/notification/e/1.jpg?authSig=x",
            "url": "/overwatch/cameras/door-bell?t=1",
            "clickAction": "/overwatch/cameras/door-bell?t=1",
            "tag": "overwatch-door-bell-detection",
            "group": "overwatch-door-bell",
            "push": {"thread-id": "overwatch-door-bell"},
            "channel": "Overwatch",
        },
    }


def test_payload_doorbell_is_time_sensitive() -> None:
    data = build_payload(DOORBELL_PRESS, None, "/overwatch/cameras/door-bell")["data"]
    assert data["push"] == {"thread-id": "overwatch-door-bell", "interruption-level": "time-sensitive"}
    assert data["priority"] == "high" and data["ttl"] == 0 and data["channel"] == "Overwatch doorbell"
    assert "image" not in data


def test_payload_health_and_notice() -> None:
    data = build_payload(HEALTH, None, HEALTH["link"])["data"]
    assert data["tag"] == "overwatch-door-bell-health" and data["url"] == HEALTH["link"] and "image" not in data
    assert data["channel"] == "Overwatch" and "interruption-level" not in data["push"]

    payload = build_payload(NOTICE, None, "")
    assert payload["title"] == "Sign-ins paused" and payload["message"] == NOTICE["body"]
    data = payload["data"]
    assert data["tag"] == "overwatch-notice-notice" and data["group"] == "overwatch-notice"
    assert data["push"] == {"thread-id": "overwatch-notice"}
    # No link: nothing to open on a tap.
    assert "url" not in data and "clickAction" not in data


async def test_open_path(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    monkeypatch.setattr(notifications, "_wait", Waits(limit=1))
    answer(aioclient_mock, [DOORBELL])  # no panel
    entry = await setup(hass)
    listener = entry.runtime_data.notifications
    assert listener.open_path(DETECTION) == DETECTION["link"]
    assert listener.open_path({**NOTICE, "link": ""}) == ""

    # With the sidebar panel, a tap opens the moment inside Home Assistant.
    answer(aioclient_mock, [DOORBELL], embed=True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert listener.open_path(DETECTION) == "/overwatch/cameras/door-bell?t=1765500000000"
    assert listener.open_path({**NOTICE, "path": ""}) == "/overwatch"


async def test_notifications_reach_the_phones(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_client,
    hass_client_no_auth,
    phones,
    monkeypatch,
    caplog,
) -> None:
    # Diagnostics' view is registered before the test clients start the server.
    assert await async_setup_component(hass, "diagnostics", {})
    waits = Waits(limit=1)
    monkeypatch.setattr(notifications, "_wait", waits)
    events = async_capture_events(hass, "overwatch_notification")
    answer(aioclient_mock, [DOORBELL, STREET], embed=True, stream=True)
    aioclient_mock.get(f"{STREAM}/{DETECTION['id']}/snapshot", content=JPEG)
    aioclient_mock.get(f"{STREAM}/{DOORBELL_PRESS['id']}/snapshot", status=404)  # gone already
    gate = asyncio.Event()
    aioclient_mock.get(STREAM, side_effect=streams(ok(sse(DETECTION, DOORBELL_PRESS, HEALTH, NOTICE)), gate=gate))
    entry = await setup(
        hass, options={CONF_NOTIFY_TARGETS: ["mobile_app_pixel", "mobile_app_iphone", "mobile_app_gone"]}
    )
    gate.set()
    await finished(hass, waits)

    # Every notification on the bus, with the entry it came from.
    assert [e.data["id"] for e in events] == [DETECTION["id"], DOORBELL_PRESS["id"], HEALTH["id"], NOTICE["id"]]
    assert events[0].data == {**DETECTION, "entry_id": entry.entry_id}

    # Each picked phone gets each one; the other notify service doesn't.
    assert phones["living_room_tv"] == []
    for name in ("mobile_app_pixel", "mobile_app_iphone"):
        by_title = {c.data["title"]: c.data for c in phones[name]}
        assert set(by_title) == {DETECTION["title"], DOORBELL_PRESS["title"], HEALTH["title"], NOTICE["title"]}
    by_title = {c.data["title"]: c.data for c in phones["mobile_app_pixel"]}
    detection = by_title[DETECTION["title"]]["data"]
    assert detection["url"] == "/overwatch/cameras/door-bell?t=1765500000000" == detection["clickAction"]
    image = detection["image"]
    assert image.startswith(f"/api/overwatch/notification/{entry.entry_id}/{DETECTION['id']}.jpg?authSig=")
    assert "image" not in by_title[DOORBELL_PRESS["title"]]["data"]  # its picture was gone
    assert by_title[DOORBELL_PRESS["title"]]["data"]["push"]["interruption-level"] == "time-sensitive"
    assert by_title[NOTICE["title"]]["data"]["url"] == "/overwatch/settings"
    # A phone removed from Home Assistant: skipped, said once.
    assert caplog.text.count("notify.mobile_app_gone no longer exists") == 1
    # The picture was fetched once, for every phone.
    assert len([c for c in aioclient_mock.mock_calls if str(c[1]).endswith(f"{DETECTION['id']}/snapshot")]) == 1

    # The signed link loads the picture without signing in (the companion app, from anywhere).
    client = await hass_client_no_auth()
    res = await client.get(image)
    assert res.status == 200 and await res.read() == JPEG
    assert res.headers["Content-Type"] == "image/jpeg" and res.headers["Cache-Control"] == "private, max-age=86400"
    # Unsigned it needs Home Assistant's sign-in.
    res = await client.get(image.split("?")[0])
    assert res.status == 401
    signed_in = await hass_client()
    res = await signed_in.get(image.split("?")[0])
    assert res.status == 200 and await res.read() == JPEG
    # A picture it doesn't have, or another entry: 404.
    for path in (
        f"/api/overwatch/notification/{entry.entry_id}/{DOORBELL_PRESS['id']}.jpg",
        f"/api/overwatch/notification/{entry.entry_id}/1.jpg",
        f"/api/overwatch/notification/not-an-entry/{DETECTION['id']}.jpg",
    ):
        assert (await signed_in.get(path)).status == 404, path

    # The events on the camera's event entity: the doorbell press last, then health.
    state = hass.states.get("event.door_bell_detection")
    assert state is not None, hass.states.async_entity_ids("event")
    assert state.attributes["event_type"] == "offline"
    assert state.attributes["title"] == HEALTH["title"]
    assert hass.states.get("event.the_street_detection").attributes["event_type"] is None

    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert diag["notifications"]["delivered"] == 4 and diag["notifications"]["last_id"] == NOTICE["id"]
    assert TOKEN not in str(diag)


async def test_event_entity(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    waits = Waits(limit=1)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE, stream=True)
    gate = asyncio.Event()
    aioclient_mock.get(STREAM, side_effect=streams(ok(sse(DETECTION, {**DETECTION, "id": "1765500000000009", "class": "bicycle"})), gate=gate))
    await setup(hass, unique_id=INSTANCE)
    entity = er.async_get(hass).async_get("event.door_bell_detection")
    # On the camera's device, keyed like the camera.
    assert entity.unique_id == f"{INSTANCE}/door-bell/detection"
    assert entity.device_id == er.async_get(hass).async_get("camera.door_bell").device_id
    assert hass.states.get("event.door_bell_detection").attributes["event_types"] == EVENT_TYPES

    gate.set()
    await finished(hass, waits)
    state = hass.states.get("event.door_bell_detection")
    # A class the entity doesn't list is left out; the person stays.
    assert state.attributes["event_type"] == "person"
    assert state.attributes["classes"] == ["person"] and state.attributes["id"] == DETECTION["id"]


async def test_event_entity_follows_cameras(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch) -> None:
    monkeypatch.setattr(notifications, "_wait", Waits(limit=1))
    answer(aioclient_mock, [DOORBELL, STREET])
    entry = await setup(hass)
    assert sorted(hass.states.async_entity_ids("event")) == ["event.door_bell_detection", "event.the_street_detection"]
    answer(aioclient_mock, [STREET])
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get_entity_id("event", DOMAIN, f"{URL}/door-bell/detection") is None


# Options.


async def test_options_flow_lists_notify_services(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, phones, monkeypatch) -> None:
    monkeypatch.setattr(notifications, "_wait", Waits(limit=1))
    hass.services.async_register("notify", "send_message", lambda call: None)
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass, options={CONF_NOTIFY_TARGETS: ["mobile_app_iphone", "mobile_app_gone"]})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    schema = result["data_schema"].schema
    key = next(k for k in schema if k == CONF_NOTIFY_TARGETS)
    selector = schema[key].config
    # The phones first; the notify entities' own service isn't a target.
    assert [o if isinstance(o, str) else o["value"] for o in selector["options"]] == [
        "mobile_app_iphone",
        "mobile_app_pixel",
        "living_room_tv",
    ]
    assert selector["multiple"] is True and selector["custom_value"] is False
    # A phone that's gone isn't kept as the default.
    assert key.default() == ["mobile_app_iphone"]

    with pytest.raises(InvalidData):  # a name that isn't a notify service now
        await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_STREAM: "main", CONF_PANEL_ACCESS: "everyone", CONF_NOTIFY_TARGETS: ["mobile_app_nope"]}
        )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_NOTIFY_TARGETS: ["mobile_app_pixel", "living_room_tv"]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_NOTIFY_TARGETS] == ["mobile_app_pixel", "living_room_tv"]


async def test_older_overwatch_says_403(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, monkeypatch, caplog) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.overwatch")
    waits = Waits(limit=3)
    monkeypatch.setattr(notifications, "_wait", waits)
    answer(aioclient_mock, [DOORBELL], stream=True)
    aioclient_mock.get(STREAM, side_effect=streams(old_overwatch))
    entry = await setup(hass)
    await finished(hass, waits)
    # Every 10 minutes, not every minute on the error backoff; said once, with the reason.
    assert waits.delays == [600, 600, 600]
    assert caplog.text.count("has no notification stream yet (an API token can't do that)") == 1
    assert entry.runtime_data.notifications.last_error.endswith("an API token can't do that")
    # Not a revoked token: no reauth.
    assert not [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]
