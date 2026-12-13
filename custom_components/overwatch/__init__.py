"""Overwatch NVR: every Overwatch camera as a Home Assistant camera, with live video,
and Overwatch's notifications on the phones picked in the options."""

from __future__ import annotations

import logging

from homeassistant.const import CONF_TOKEN, CONF_URL, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from . import websocket
from .api import Cameras, OverwatchAPI
from .const import DOMAIN
from .coordinator import OverwatchConfigEntry, OverwatchCoordinator
from .notifications import NotificationImageView, NotificationListener, async_forget
from .panel import async_register_module, async_remove_panel, async_sync_panel

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CAMERA, Platform.EVENT]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    # The sidebar panel's sign-in ticket: once, for every entry.
    websocket.async_register(hass)
    # Notification pictures for the phones (signed links), for every entry.
    hass.http.register_view(NotificationImageView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: OverwatchConfigEntry) -> bool:
    api = OverwatchAPI(async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_TOKEN])
    coordinator = OverwatchCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    # Before the cameras are set up, so their entities come up under the new ids.
    await _async_migrate_unique_id(hass, entry, coordinator.data)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_changed))
    # The sidebar panel follows what Overwatch says on each refresh: it's there
    # while Overwatch allows this Home Assistant to frame it.
    await async_register_module(hass)
    async_sync_panel(hass, entry, coordinator)
    entry.async_on_unload(coordinator.async_add_listener(lambda: async_sync_panel(hass, entry, coordinator)))
    # Overwatch's notifications, after the panel so the first taps can open it.
    # A background task of the entry: unloading cancels it.
    coordinator.notifications = NotificationListener(hass, entry, api)
    entry.async_create_background_task(hass, coordinator.notifications.run(), f"Overwatch notifications {entry.title}")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OverwatchConfigEntry) -> bool:
    async_remove_panel(hass, entry)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: OverwatchConfigEntry) -> None:
    await async_forget(hass, entry.entry_id)


async def _options_changed(hass: HomeAssistant, entry: OverwatchConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_migrate_unique_id(hass: HomeAssistant, entry: OverwatchConfigEntry, data: Cameras | None) -> None:
    """Move an entry keyed by its address onto Overwatch's own id (0.32 and later).

    Its cameras' entity unique ids and device identifiers move with it, so entity
    ids, names and areas stay; from then on the address can change (Reconfigure).
    """
    old = entry.unique_id
    if not old or "://" not in old or data is None or not (new := data.instance_id):
        return
    if any(e.unique_id == new for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id):
        _LOGGER.warning("another Overwatch entry already points at this server: remove one")
        return
    prefix = f"{old}/"

    @callback
    def move(ent: er.RegistryEntry) -> dict[str, str] | None:
        if ent.unique_id.startswith(prefix):
            return {"new_unique_id": f"{new}/{ent.unique_id[len(prefix):]}"}
        return None

    await er.async_migrate_entries(hass, entry.entry_id, move)
    dev_reg = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        ours = {i for i in device.identifiers if i[0] == DOMAIN and i[1].startswith(prefix)}
        if not ours:
            continue
        moved = {(DOMAIN, f"{new}/{ident[len(prefix):]}") for _, ident in ours}
        dev_reg.async_update_device(device.id, new_identifiers=(device.identifiers - ours) | moved)
    hass.config_entries.async_update_entry(entry, unique_id=new)
