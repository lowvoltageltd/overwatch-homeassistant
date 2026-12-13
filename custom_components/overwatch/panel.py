"""Overwatch in Home Assistant's sidebar: its web app in a panel of its own.

The panel (www/overwatch-panel.js) is an iframe that follows the address:
/overwatch/cameras/driveway in Home Assistant opens that page in Overwatch,
and moving around in Overwatch updates Home Assistant's address bar.

Overwatch refuses to be framed unless Settings → Remote access names this Home
Assistant's address, and says so in its camera list (`embed`); until then there
is no panel to show a "refused to connect" page in.

The panel signs in by itself (Overwatch 0.32, once an account is picked for the
token in its Settings → Home Assistant, which the camera list says as `panel`):
the frame says hello, the panel asks Home Assistant for a one-time ticket over
its websocket (websocket.py) and posts it to the frame. `require_admin` only
hides the sidebar item from non-admins; the websocket command is what enforces
the "admins only" option.

Each config entry has its own panel: the first keeps /overwatch, others get
/overwatch-<end of the entry id>, so two Overwatch servers don't remove or
overwrite each other's.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.core import HomeAssistant

from .const import ACCESS_ADMINS, CONF_PANEL_ACCESS, DOMAIN
from .coordinator import OverwatchConfigEntry, OverwatchCoordinator

PANEL = "overwatch"
MODULE_URL = "/overwatch_panel/overwatch-panel.js"
MODULE_PATH = Path(__file__).parent / "www" / "overwatch-panel.js"
# The browser keeps a panel's script until its address changes: the version
# in the query makes an update take effect without a hard refresh.
# A hash of the script too, so a fix to it reaches browsers even when the
# version doesn't change (read once, at import, like the manifest).
VERSION = (
    json.loads((Path(__file__).parent / "manifest.json").read_text())["version"]
    + "-"
    + hashlib.sha256(MODULE_PATH.read_bytes()).hexdigest()[:8]
)


async def async_register_module(hass: HomeAssistant) -> None:
    """Serve the panel's script, once."""
    if hass.data.get(f"{PANEL}_module"):
        return
    await hass.http.async_register_static_paths([StaticPathConfig(MODULE_URL, str(MODULE_PATH), False)])
    hass.data[f"{PANEL}_module"] = True


def _owned(hass: HomeAssistant) -> dict[str, str]:
    """The panel path each entry registered, by entry id."""
    return hass.data.setdefault(DOMAIN, {}).setdefault("panels", {})


def registered_panel_path(hass: HomeAssistant, entry: OverwatchConfigEntry) -> str | None:
    """The sidebar path this entry's panel is at now, or None when it has none."""
    return _owned(hass).get(entry.entry_id)


def _panel_path(hass: HomeAssistant, entry: OverwatchConfigEntry) -> str:
    entries = hass.config_entries.async_entries(DOMAIN)
    if entries and entries[0] is entry:
        return PANEL
    return f"{PANEL}-{entry.entry_id[-8:].lower()}"


def async_sync_panel(hass: HomeAssistant, entry: OverwatchConfigEntry, coordinator: OverwatchCoordinator) -> None:
    """Add, repoint or remove this entry's panel to match what Overwatch allows now."""
    cameras = coordinator.data
    if cameras is None or not cameras.embed:
        async_remove_panel(hass, entry)
        return
    path = _panel_path(hass, entry)
    owned = _owned(hass)
    if (old := owned.get(entry.entry_id)) is not None and old != path:
        async_remove_panel(hass, entry)
    # The address the browser opens, which may differ from the one Home
    # Assistant itself uses (the LAN address): Overwatch's address for links first.
    url = cameras.url or coordinator.api.url
    config = {
        "url": url,
        "entry_id": entry.entry_id,
        "panel_auth": cameras.panel,
        "_panel_custom": {
            "name": "overwatch-panel",
            "embed_iframe": False,
            "trust_external": False,
            "module_url": f"{MODULE_URL}?v={VERSION}",
        },
    }
    require_admin = entry.options.get(CONF_PANEL_ACCESS) == ACCESS_ADMINS
    panels = hass.data.get(frontend.DATA_PANELS, {})
    if (
        (existing := panels.get(path)) is not None
        and owned.get(entry.entry_id) == path
        and existing.config == config
        and existing.require_admin == require_admin
    ):
        return
    frontend.async_register_built_in_panel(
        hass,
        "custom",
        sidebar_title="Overwatch" if path == PANEL else f"Overwatch · {entry.title}",
        sidebar_icon="mdi:cctv",
        frontend_url_path=path,
        config=config,
        require_admin=require_admin,
        update=True,
    )
    owned[entry.entry_id] = path


def async_remove_panel(hass: HomeAssistant, entry: OverwatchConfigEntry) -> None:
    """Remove only the panel this entry registered."""
    path = _owned(hass).pop(entry.entry_id, None)
    if path is not None and path in hass.data.get(frontend.DATA_PANELS, {}):
        frontend.async_remove_panel(hass, path)
