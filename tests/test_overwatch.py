"""The Overwatch integration against a fake Overwatch API."""

from datetime import timedelta
import logging

import aiohttp
import pytest

from homeassistant.components.frontend import DATA_PANELS
from homeassistant.components.camera import CameraEntityFeature, async_get_image, async_get_stream_source
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.overwatch.const import CONF_LIVE_ROUTE, CONF_NOTIFY_TARGETS, CONF_PANEL_ACCESS, CONF_STREAM, DOMAIN

URL = "http://192.168.1.10:8080"
TOKEN = "owt_test"
RTSP = {"port": 8554, "username": "overwatch", "password": "p@ss/word"}
DOORBELL = {"id": "door-bell", "name": "Door Bell", "manufacturer": "Reolink", "model": "Video Doorbell WiFi", "main": "door-bell", "sub": "door-bell_sub"}
STREET = {"id": "the-street", "name": "The Street", "main": "the-street"}


INSTANCE = "0123456789abcdef0123456789abcdef"


def answer(
    aioclient_mock: AiohttpClientMocker,
    cameras,
    rtsp=RTSP,
    status=200,
    url=None,
    embed=None,
    instance_id=None,
    panel=None,
    webrtc=None,
    webrtc_remote=None,
    at=URL,
    clear=True,
    stream=False,
):
    if clear:
        aioclient_mock.clear_requests()
    if not stream:
        # An Overwatch without the notification stream: the listener waits 10 minutes.
        # Tests of the stream (test_notifications.py) register their own.
        aioclient_mock.get(f"{at}/api/homeassistant/notifications", status=404)
    body = {"rtsp": rtsp, "cameras": cameras}
    for key, value in (
        ("url", url),
        ("embed", embed),
        ("instanceId", instance_id),
        ("panel", panel),
        ("webrtc", webrtc),
        ("webrtcRemote", webrtc_remote),
    ):
        if value is not None:
            body[key] = value
    aioclient_mock.get(f"{at}/api/homeassistant/cameras", status=status, json=body)


async def setup(hass: HomeAssistant, options=None, unique_id=URL, url=URL) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=unique_id, data={CONF_URL: url, CONF_TOKEN: TOKEN}, options=options or {})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_config_flow(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: "192.168.1.10:8080/", CONF_TOKEN: f" {TOKEN} "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_URL: URL, CONF_TOKEN: TOKEN}
    assert aioclient_mock.mock_calls[-1][3]["Authorization"] == f"Bearer {TOKEN}"


async def test_config_flow_errors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    answer(aioclient_mock, [], status=401)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: "owt_wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/homeassistant/cameras", exc=TimeoutError)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["errors"] == {"base": "cannot_connect"}
    # An Overwatch from before 0.32 refuses an address with 429 after failed tokens.
    answer(aioclient_mock, [], status=429)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["errors"] == {"base": "rate_limited"}


async def test_cameras(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL, STREET])
    await setup(hass)

    state = hass.states.get("camera.door_bell")
    assert state is not None, hass.states.async_entity_ids("camera")
    assert state.attributes["supported_features"] & CameraEntityFeature.STREAM
    # The login is URL-encoded into the restream address, on Overwatch's host.
    assert await async_get_stream_source(hass, "camera.door_bell") == "rtsp://overwatch:p%40ss%2Fword@192.168.1.10:8554/door-bell"

    entity = er.async_get(hass).async_get("camera.door_bell")
    device = dr.async_get(hass).async_get(entity.device_id)
    assert device.name == "Door Bell" and device.manufacturer == "Reolink" and device.configuration_url == f"{URL}/cameras/door-bell"

    aioclient_mock.get(f"{URL}/api/cameras/door-bell/snapshot", content=b"jpeg!")
    image = await async_get_image(hass, "camera.door_bell", width=640)
    assert image.content == b"jpeg!"
    assert str(aioclient_mock.mock_calls[-1][1]).endswith("snapshot?width=640")


async def test_links_use_overwatchs_address(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL], url="https://nvr.example.com/")
    await setup(hass)
    assert hass.states.get("camera.door_bell").attributes["url"] == "https://nvr.example.com/cameras/door-bell"
    entity = er.async_get(hass).async_get("camera.door_bell")
    assert dr.async_get(hass).async_get(entity.device_id).configuration_url == "https://nvr.example.com/cameras/door-bell"

    # Changed in Overwatch: the Visit link follows on the next refresh.
    answer(aioclient_mock, [DOORBELL], url="https://other.example.com")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert dr.async_get(hass).async_get(entity.device_id).configuration_url == "https://other.example.com/cameras/door-bell"
    assert hass.states.get("camera.door_bell").attributes["url"] == "https://other.example.com/cameras/door-bell"


async def test_sub_stream_option(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL, STREET])
    await setup(hass, options={CONF_STREAM: "sub"})
    assert (await async_get_stream_source(hass, "camera.door_bell")).endswith("/door-bell_sub")
    # A camera without a sub stream plays its main one.
    assert (await async_get_stream_source(hass, "camera.the_street")).endswith("/the-street")


async def test_no_lan_restream(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL], rtsp=None)
    await setup(hass)
    state = hass.states.get("camera.door_bell")
    assert not state.attributes["supported_features"] & CameraEntityFeature.STREAM


async def test_cameras_follow_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL])
    await setup(hass)
    assert hass.states.async_entity_ids("camera") == ["camera.door_bell"]

    # Added and renamed in Overwatch, then picked up on the next refresh.
    answer(aioclient_mock, [{**DOORBELL, "name": "Front Door"}, STREET])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert sorted(hass.states.async_entity_ids("camera")) == ["camera.door_bell", "camera.the_street"]
    device = dr.async_get(hass).async_get(er.async_get(hass).async_get("camera.door_bell").device_id)
    assert device.name == "Front Door"

    # Deleted in Overwatch: its entity and device go.
    device_id = device.id
    answer(aioclient_mock, [STREET])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get_entity_id("camera", DOMAIN, f"{URL}/door-bell") is None
    assert dr.async_get(hass).async_get(device_id) is None


async def test_revoked_token_asks_again(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass)
    answer(aioclient_mock, [], status=401)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" and f["context"]["entry_id"] == entry.entry_id for f in flows)


async def test_revoked_token_stops_all_calls(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """After a 401 the token is never sent again: snapshots stop, the camera goes unavailable."""
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/homeassistant/cameras", status=401)
    aioclient_mock.get(f"{URL}/api/cameras/door-bell/snapshot", status=401)
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, "camera.door_bell")
    assert aioclient_mock.call_count == 1
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, "camera.door_bell")
    assert aioclient_mock.call_count == 1  # latched: nothing sent
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1  # the coordinator's refresh didn't go out either
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" and f["context"]["entry_id"] == entry.entry_id for f in flows)
    assert hass.states.get("camera.door_bell").state == "unavailable"


async def test_rate_limited_and_forbidden_are_not_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """A 429 (older Overwatch) or a 403 (a proxy in front) isn't a bad token: no reauth, and it recovers."""
    answer(aioclient_mock, [DOORBELL])
    await setup(hass)
    for status in (429, 403):
        answer(aioclient_mock, [], status=status)
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done()
        assert not [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]
        assert hass.states.get("camera.door_bell").state == "unavailable"
        answer(aioclient_mock, [DOORBELL])
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
        await hass.async_block_till_done()
        assert hass.states.get("camera.door_bell").state != "unavailable"


async def test_webrtc_from_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/homeassistant/notifications", status=404)
    aioclient_mock.get(f"{URL}/api/homeassistant/cameras", json={"rtsp": RTSP, "cameras": [DOORBELL], "webrtc": True})
    aioclient_mock.post(f"{URL}/api/cameras/door-bell/webrtc", text="v=0\r\nanswer")
    await setup(hass, options={CONF_STREAM: "sub"})
    ws = await hass_ws_client(hass)

    # Native WebRTC only: no HLS fallback (that was the choppy path on 4G).
    await ws.send_json({"id": 1, "type": "camera/capabilities", "entity_id": "camera.door_bell"})
    msg = await ws.receive_json()
    assert msg["result"]["frontend_stream_types"] == ["web_rtc"]

    await ws.send_json({"id": 2, "type": "camera/webrtc/offer", "entity_id": "camera.door_bell", "offer": "v=0\r\noffer"})
    assert (await ws.receive_json())["success"]
    assert (await ws.receive_json())["event"]["type"] == "session"
    msg = await ws.receive_json()
    assert msg["event"] == {"type": "answer", "answer": "v=0\r\nanswer"}
    call = aioclient_mock.mock_calls[-1]
    assert call[2] == "v=0\r\noffer" and str(call[1]).endswith("webrtc?stream=sub")
    assert call[3]["Authorization"] == f"Bearer {TOKEN}"


async def test_webrtc_older_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    answer(aioclient_mock, [DOORBELL])  # no "webrtc": Home Assistant plays the restream
    await setup(hass)
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "camera/capabilities", "entity_id": "camera.door_bell"})
    msg = await ws.receive_json()
    assert "hls" in msg["result"]["frontend_stream_types"]


async def test_sidebar_panel_follows_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    # Overwatch doesn't allow framing (or is older): no panel to show a refusal.
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass)
    assert "overwatch" not in hass.data.get(DATA_PANELS, {})

    # Allowed: the panel opens the address links use, not the LAN one.
    answer(aioclient_mock, [DOORBELL], url="https://nvr.example.com/", embed=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    panel = hass.data[DATA_PANELS]["overwatch"]
    assert panel.component_name == "custom" and panel.sidebar_title == "Overwatch"
    assert panel.config["url"] == "https://nvr.example.com" and panel.config["_panel_custom"]["module_url"].startswith("/overwatch_panel/overwatch-panel.js?v=")
    assert panel.config["entry_id"] == entry.entry_id and panel.config["panel_auth"] is False
    assert not panel.require_admin

    # An account picked for the token in Overwatch: the panel signs in by itself.
    answer(aioclient_mock, [DOORBELL], url="https://nvr.example.com/", embed=True, panel=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=92))
    await hass.async_block_till_done()
    assert hass.data[DATA_PANELS]["overwatch"].config["panel_auth"] is True

    # Withdrawn in Overwatch's Settings: the item goes on the next refresh.
    answer(aioclient_mock, [DOORBELL], url="https://nvr.example.com/", embed=False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert "overwatch" not in hass.data[DATA_PANELS]

    # Allowed again, without an address for links: the one Home Assistant uses.
    answer(aioclient_mock, [DOORBELL], embed=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=183))
    await hass.async_block_till_done()
    assert hass.data[DATA_PANELS]["overwatch"].config["url"] == URL
    assert hass.data[DATA_PANELS]["overwatch"].config["panel_auth"] is False

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert "overwatch" not in hass.data[DATA_PANELS]


async def _capabilities(hass: HomeAssistant, hass_ws_client) -> list[str]:
    ws = await hass_ws_client(hass)
    await ws.send_json({"id": 1, "type": "camera/capabilities", "entity_id": "camera.door_bell"})
    return sorted((await ws.receive_json())["result"]["frontend_stream_types"])


async def test_non_json_is_not_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog) -> None:
    """A sign-in page in front of Overwatch (or another service) says so, without a traceback."""
    aioclient_mock.get(f"{URL}/api/homeassistant/cameras", text="<html>Sign in</html>")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["errors"] == {"base": "not_overwatch"}

    entry = MockConfigEntry(domain=DOMAIN, unique_id=URL, data={CONF_URL: URL, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY
    # Not "unexpected": no error, only Home Assistant's usual retry note.
    assert "Unexpected error" not in caplog.text
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_missing_keys_is_not_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog) -> None:
    answer(aioclient_mock, [DOORBELL])
    await setup(hass)
    assert hass.states.get("camera.door_bell").state != "unavailable"
    answer(aioclient_mock, [{"name": "x"}])
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert hass.states.get("camera.door_bell").state == "unavailable"
    assert "Unexpected error" not in caplog.text

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    for body in ([1, 2], {"rtsp": {"port": "8554"}, "cameras": []}, {"rtsp": None, "cameras": "x"}):
        aioclient_mock.clear_requests()
        aioclient_mock.get(f"{URL}/api/homeassistant/cameras", json=body)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
        assert result["errors"] == {"base": "not_overwatch"}, body


async def test_unique_id_is_instance_id(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == INSTANCE
    await hass.async_block_till_done()
    entity = er.async_get(hass).async_get("camera.door_bell")
    assert entity.unique_id == f"{INSTANCE}/door-bell"


async def test_same_server_new_address_updates_url(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    old = "http://192.168.1.11:8080"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=INSTANCE, data={CONF_URL: old, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE, at=old, clear=False)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data[CONF_URL] == URL


def _old_camera(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[er.RegistryEntry, dr.DeviceEntry]:
    """A camera as integration 0.5 left it: keyed by the address."""
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{URL}/door-bell")}, name="Door Bell"
    )
    entity = er.async_get(hass).async_get_or_create(
        "camera", DOMAIN, f"{URL}/door-bell", config_entry=entry, device_id=device.id, suggested_object_id="front_door"
    )
    er.async_get(hass).async_update_entity(entity.entity_id, name="My doorbell")
    return entity, device


async def test_migrates_url_unique_ids(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=URL, data={CONF_URL: URL, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    old_entity, old_device = _old_camera(hass, entry)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.unique_id == INSTANCE
    entity = er.async_get(hass).async_get(old_entity.entity_id)
    assert entity.unique_id == f"{INSTANCE}/door-bell" and entity.entity_id == "camera.front_door" and entity.name == "My doorbell"
    device = dr.async_get(hass).async_get(old_device.id)
    assert device.identifiers == {(DOMAIN, f"{INSTANCE}/door-bell")}
    assert entity.device_id == device.id
    # No second entity or device for the same camera.
    assert hass.states.async_entity_ids("camera") == ["camera.front_door"]
    assert len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)) == 1


async def test_migration_skips_duplicate(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=INSTANCE, data={CONF_URL: "http://192.168.1.11:8080", CONF_TOKEN: TOKEN}).add_to_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, unique_id=URL, data={CONF_URL: URL, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    old_entity, _ = _old_camera(hass, entry)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == URL
    assert er.async_get(hass).async_get(old_entity.entity_id).unique_id == f"{URL}/door-bell"
    assert "another Overwatch entry already points at this server" in caplog.text


async def test_reconfigure(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    old = "http://192.168.1.11:8080"
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE, at=old)
    entry = await setup(hass, unique_id=INSTANCE, url=old)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE, at=URL, clear=False)
    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: "192.168.1.10:8080", CONF_TOKEN: ""})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    assert entry.data == {CONF_URL: URL, CONF_TOKEN: TOKEN}  # blank keeps the token
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert er.async_get(hass).async_get("camera.door_bell").unique_id == f"{INSTANCE}/door-bell"

    # A new token too.
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: " owt_new "})
    assert result["reason"] == "reconfigure_successful" and entry.data[CONF_TOKEN] == "owt_new"


async def test_reconfigure_wrong_server(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    old = "http://192.168.1.11:8080"
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE, at=old)
    entry = await setup(hass, unique_id=INSTANCE, url=old)
    answer(aioclient_mock, [DOORBELL], instance_id="f" * 32, at=URL, clear=False)
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "wrong_server"
    assert entry.data[CONF_URL] == old

    # Errors keep the form up.
    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/homeassistant/cameras", text="<html>")
    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL})
    assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": "not_overwatch"}


async def test_reauth_confirm_success(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    answer(aioclient_mock, [], status=401)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TOKEN: "owt_wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    answer(aioclient_mock, [DOORBELL])
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_TOKEN: " owt_new "})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == "owt_new"


async def test_options_flow(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL])
    entry = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    options = {CONF_STREAM: "sub", CONF_LIVE_ROUTE: "home_assistant", CONF_PANEL_ACCESS: "admins"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], options)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert dict(entry.options) == {**options, CONF_NOTIFY_TARGETS: []}


async def test_live_route_auto_without_port_forward_keeps_hls(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    """Overwatch has no WebRTC router port: Home Assistant's route, which falls back to HLS."""
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=False)
    aioclient_mock.post(f"{URL}/api/cameras/door-bell/webrtc", text="v=0\r\nanswer")
    await setup(hass)
    assert "hls" in await _capabilities(hass, hass_ws_client)
    # An offer goes to Home Assistant's provider (none here), never to Overwatch.
    entity = hass.data["camera"].get_entity("camera.door_bell")
    with pytest.raises(HomeAssistantError):
        await entity.async_handle_async_webrtc_offer("v=0\r\noffer", "s1", lambda msg: None)
    assert not [c for c in aioclient_mock.mock_calls if c[0] == "POST"]


async def test_live_route_follows_overwatch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=False)
    await setup(hass)
    assert await _capabilities(hass, hass_ws_client) == ["hls"]
    # A router port added in Overwatch: its route on the next refresh, no reload.
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert await _capabilities(hass, hass_ws_client) == ["web_rtc"]
    # And back.
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert await _capabilities(hass, hass_ws_client) == ["hls"]


async def test_live_route_overwatch_option(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=False)
    await setup(hass, options={CONF_LIVE_ROUTE: "overwatch"})
    assert await _capabilities(hass, hass_ws_client) == ["web_rtc"]


async def test_live_route_home_assistant_option(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    answer(aioclient_mock, [DOORBELL], webrtc=True, webrtc_remote=True)
    await setup(hass, options={CONF_LIVE_ROUTE: "home_assistant"})
    assert await _capabilities(hass, hass_ws_client) == ["hls"]


async def test_no_restream_stays_native(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client) -> None:
    """Without a restream Home Assistant has nothing to play: Overwatch's route whatever the port."""
    answer(aioclient_mock, [DOORBELL], rtsp=None, webrtc=True, webrtc_remote=False)
    await setup(hass, options={CONF_LIVE_ROUTE: "home_assistant"})
    assert await _capabilities(hass, hass_ws_client) == ["web_rtc"]


async def test_diagnostics_redacts(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_client) -> None:
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    entry = await setup(hass, unique_id=INSTANCE)
    diag = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    text = str(diag)
    assert TOKEN not in text and RTSP["password"] not in text
    assert diag["entry"]["unique_id"] == INSTANCE and diag["entry"]["data"][CONF_URL] == URL
    assert diag["overwatch"]["instance_id"] == INSTANCE and diag["overwatch"]["rtsp"]["port"] == 8554
    assert diag["last_update_success"] is True


async def test_add_moved_server_offers_unmigrated_entry(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """An entry from before 0.6 whose old address no longer answers never migrated:
    adding the same Overwatch at its new address offers to move that entry."""
    old = "http://192.168.1.11:8080"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=old, title="192.168.1.11", data={CONF_URL: old, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, f"{old}/door-bell")}, name="Door Bell"
    )
    entity = er.async_get(hass).async_get_or_create(
        "camera", DOMAIN, f"{old}/door-bell", config_entry=entry, device_id=device.id, suggested_object_id="front_door"
    )
    aioclient_mock.get(f"{old}/api/homeassistant/cameras", exc=aiohttp.ClientConnectionError())
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY and entry.unique_id == old

    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: "owt_new"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "moved"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"entry": entry.entry_id})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "moved"
    await hass.async_block_till_done()
    assert entry.data == {CONF_URL: URL, CONF_TOKEN: "owt_new"}
    assert entry.state is ConfigEntryState.LOADED and entry.unique_id == INSTANCE
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
    moved = er.async_get(hass).async_get(entity.entity_id)
    assert moved.entity_id == "camera.front_door" and moved.unique_id == f"{INSTANCE}/door-bell"


async def test_add_moved_server_can_still_add_another(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    old = "http://192.168.1.11:8080"
    entry = MockConfigEntry(domain=DOMAIN, unique_id=old, data={CONF_URL: old, CONF_TOKEN: TOKEN})
    entry.add_to_hass(hass)
    answer(aioclient_mock, [DOORBELL], instance_id=INSTANCE)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["step_id"] == "moved"
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"entry": "new"})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["result"].unique_id == INSTANCE
    assert entry.data[CONF_URL] == old

    # A running entry, or an Overwatch older than 0.32 (no id), isn't asked about.
    await hass.config_entries.async_remove(result["result"].entry_id)
    answer(aioclient_mock, [DOORBELL])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_URL: URL, CONF_TOKEN: TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
