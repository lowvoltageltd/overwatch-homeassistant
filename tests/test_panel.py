"""The sidebar panel: one per entry, and its sign-in ticket over the websocket."""

from datetime import timedelta
import json
from pathlib import Path
import shutil
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from homeassistant.components.frontend import DATA_PANELS
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.overwatch.api import PANEL_TICKET_TIMEOUT, OverwatchAPI, OverwatchError
from custom_components.overwatch.const import CONF_PANEL_ACCESS, DOMAIN

from .test_overwatch import DOORBELL, INSTANCE, TOKEN, URL, answer, setup

TICKET = "owp_c2VjcmV0LXRpY2tldA"
OTHER = "http://192.168.1.11:8080"
OTHER_INSTANCE = "f" * 32


def ticket_answer(aioclient_mock: AiohttpClientMocker, status=200, body=None, at=URL):
    aioclient_mock.post(
        f"{at}/api/homeassistant/panel-ticket",
        status=status,
        json=body if body is not None else {"ticket": TICKET, "expiresIn": 60},
    )


async def ask(ws, entry_id: str, msg_id: int = 1) -> dict:
    await ws.send_json({"id": msg_id, "type": "overwatch/panel_ticket", "entry_id": entry_id})
    return await ws.receive_json()


async def test_panel_ticket_ws(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_ws_client, hass_admin_user, caplog) -> None:
    caplog.set_level("DEBUG", logger="custom_components.overwatch")
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    entry = await setup(hass)
    ticket_answer(aioclient_mock)
    ws = await hass_ws_client(hass)
    msg = await ask(ws, entry.entry_id)
    assert msg["success"], msg
    assert msg["result"] == {"ticket": TICKET, "expires_in": 60}
    method, url, body, headers = aioclient_mock.mock_calls[-1]
    assert method == "POST" and str(url) == f"{URL}/api/homeassistant/panel-ticket"
    assert body == {"haUserId": hass_admin_user.id, "label": f"Home Assistant · {hass_admin_user.name}"}
    assert headers["Authorization"] == f"Bearer {TOKEN}" and headers["Content-Type"] == "application/json"
    # Home Assistant's own websocket debug log shows results; ours never does.
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components.overwatch"))
    assert TICKET not in ours and TOKEN not in ours


async def test_panel_ticket_gating(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    hass_ws_client,
    hass_read_only_access_token,
) -> None:
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    entry = await setup(hass, options={CONF_PANEL_ACCESS: "admins"})
    ticket_answer(aioclient_mock)

    # Admins only: a non-admin is refused before Overwatch is asked.
    ws = await hass_ws_client(hass, hass_read_only_access_token)
    msg = await ask(ws, entry.entry_id)
    assert not msg["success"] and msg["error"]["code"] == "unauthorized"
    assert not [c for c in aioclient_mock.mock_calls if c[0] == "POST"]

    # Everyone: the same user gets a ticket.
    hass.config_entries.async_update_entry(entry, options={CONF_PANEL_ACCESS: "everyone"})
    await hass.async_block_till_done()  # the options listener reloads the entry
    ticket_answer(aioclient_mock)
    msg = await ask(ws, entry.entry_id, 2)
    assert msg["success"] and msg["result"]["ticket"] == TICKET

    # A system-generated user never gets one.
    system = await hass.auth.async_create_system_user("Some add-on")
    refresh = await hass.auth.async_create_refresh_token(system)
    ws_system = await hass_ws_client(hass, hass.auth.async_create_access_token(refresh))
    msg = await ask(ws_system, entry.entry_id)
    assert not msg["success"] and msg["error"]["code"] == "unauthorized"

    # Not an Overwatch entry, or no such entry.
    msg = await ask(ws, "nope", 3)
    assert msg["error"]["code"] == "not_found"

    # Overwatch has no panel account for the token (or is older): not enabled.
    answer(aioclient_mock, [DOORBELL], embed=True, panel=False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    msg = await ask(ws, entry.entry_id, 4)
    assert msg["error"]["code"] == "not_enabled"

    # Overwatch refuses (minting from outside the LAN, say): its reason comes through.
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    ticket_answer(aioclient_mock, status=403, body={"error": "only from the LAN"})
    msg = await ask(ws, entry.entry_id, 5)
    assert msg["error"] == {"code": "not_allowed", "message": "only from the LAN"}

    # Anything else is a plain failure, with nothing secret in it.
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    ticket_answer(aioclient_mock, status=500)
    msg = await ask(ws, entry.entry_id, 6)
    assert msg["error"]["code"] == "failed" and TOKEN not in json.dumps(msg)
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    ticket_answer(aioclient_mock, body={"ticket": "not-a-ticket"})
    msg = await ask(ws, entry.entry_id, 7)
    assert msg["error"]["code"] == "failed"


async def test_two_entries_two_panels(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL], embed=True, instance_id=INSTANCE)
    answer(aioclient_mock, [DOORBELL], embed=True, instance_id=OTHER_INSTANCE, at=OTHER, clear=False)
    first = await setup(hass, unique_id=INSTANCE)
    second = MockConfigEntry(
        domain=DOMAIN, unique_id=OTHER_INSTANCE, title="Farm", data={CONF_URL: OTHER, CONF_TOKEN: TOKEN}
    )
    second.add_to_hass(hass)
    assert await hass.config_entries.async_setup(second.entry_id)
    await hass.async_block_till_done()

    panels = hass.data[DATA_PANELS]
    other_path = f"overwatch-{second.entry_id[-8:].lower()}"
    assert panels["overwatch"].config["url"] == URL and panels["overwatch"].config["entry_id"] == first.entry_id
    assert panels[other_path].config["url"] == OTHER and panels[other_path].sidebar_title == "Overwatch · Farm"

    # The second stops allowing framing: only its own panel goes.
    answer(aioclient_mock, [DOORBELL], embed=True, instance_id=INSTANCE)
    answer(aioclient_mock, [DOORBELL], embed=False, instance_id=OTHER_INSTANCE, at=OTHER, clear=False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert "overwatch" in panels and other_path not in panels

    # Allowed again, then the first is unloaded: the second keeps its panel.
    answer(aioclient_mock, [DOORBELL], embed=True, instance_id=INSTANCE)
    answer(aioclient_mock, [DOORBELL], embed=True, instance_id=OTHER_INSTANCE, at=OTHER, clear=False)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=122))
    await hass.async_block_till_done()
    assert other_path in panels
    assert await hass.config_entries.async_unload(first.entry_id)
    assert "overwatch" not in panels and other_path in panels


async def test_panel_admins_only_hides_item(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    answer(aioclient_mock, [DOORBELL], embed=True, panel=True)
    await setup(hass, options={CONF_PANEL_ACCESS: "admins"})
    panel = hass.data[DATA_PANELS]["overwatch"]
    assert panel.require_admin and panel.config["panel_auth"] is True


async def test_panel_ticket_gives_up_before_the_frame() -> None:
    """The frame waits 10 s for a ticket: Home Assistant must give up first, so
    the frame hears "couldn't reach Overwatch" rather than nothing."""
    session = MagicMock()
    session.request = AsyncMock(side_effect=TimeoutError)
    api = OverwatchAPI(session, URL, TOKEN)
    with pytest.raises(OverwatchError):
        await api.panel_ticket("abc", "Home Assistant")
    assert session.request.call_args.kwargs["timeout"].total == PANEL_TICKET_TIMEOUT < 10
    # Everything else keeps the longer wait.
    session.request.reset_mock()
    with pytest.raises(OverwatchError):
        await api.cameras()
    assert session.request.call_args.kwargs["timeout"].total == 15


# The panel's script, run under Node with just enough of a page to load the
# frame: what Home Assistant's address puts in the frame's.
PANEL_HARNESS = r"""
const fs = require('fs'), vm = require('vm')
const el = () => ({ style: {}, appendChild() {}, addEventListener() {} })
class HTMLElement { constructor() { this.style = {} } appendChild() {} getBoundingClientRect() { return { top: 0 } } }
const defined = {}
const ctx = {
  HTMLElement, URL, URLSearchParams,
  customElements: { get: n => defined[n], define: (n, c) => { defined[n] = c } },
  document: { createElement: el },
  requestAnimationFrame: () => 0, cancelAnimationFrame() {},
  location: { search: '' }, history: { replaceState() {} },
}
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), ctx)
const out = []
for (const [path, search] of JSON.parse(process.argv[3])) {
  ctx.location.search = search
  const p = new defined['overwatch-panel']()
  p.panel = { config: { url: 'https://nvr.example/' } }
  p.route = { prefix: '/overwatch', path }
  out.push(p._frame.src)
}
console.log(JSON.stringify(out))
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node to run the panel's script")
def test_panel_frame_keeps_a_notifications_moment(tmp_path) -> None:
    harness = tmp_path / "harness.js"
    harness.write_text(PANEL_HARNESS)
    script = Path(__file__).parents[1] / "custom_components/overwatch/www/overwatch-panel.js"
    cases = [
        ["/cameras/door", "?t=1765500000000"],  # a notification's tap
        ["/cameras/door", ""],
        ["", "?t=1765500000000&edit=1"],  # only t passes
        ["/cameras/door", "?t=soon"],  # not a moment
        ["/cameras/door", "?other=1"],
    ]
    out = subprocess.run(
        ["node", str(harness), str(script), json.dumps(cases)], capture_output=True, text=True, check=True, timeout=30
    )
    assert json.loads(out.stdout) == [
        "https://nvr.example/cameras/door?t=1765500000000",
        "https://nvr.example/cameras/door",
        "https://nvr.example/?t=1765500000000",
        "https://nvr.example/cameras/door",
        "https://nvr.example/cameras/door",
    ]
