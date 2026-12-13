"""The sidebar panel's sign-in: a one-time ticket for whoever opens it.

The panel's frame (Overwatch's web app) says hello; the panel asks Home
Assistant here, over its already signed-in websocket, so the Home Assistant
user is known. Home Assistant asks Overwatch with the entry's API token, and
the panel posts the ticket to the frame, which swaps it for a view-only
session. Overwatch decides the account (picked for the token in its
Settings → Home Assistant) and refuses minting from outside the LAN unless
allowed. The ticket lives 60 s, works once, and is never logged.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .api import OverwatchError, OverwatchForbidden
from .const import ACCESS_ADMINS, CONF_PANEL_ACCESS, DOMAIN, PANEL_TICKET_WS

_LOGGER = logging.getLogger(__name__)


@callback
def async_register(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_panel_ticket)


@websocket_api.websocket_command({vol.Required("type"): PANEL_TICKET_WS, vol.Required("entry_id"): str})
@websocket_api.async_response
async def ws_panel_ticket(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    entry = hass.config_entries.async_get_entry(msg["entry_id"])
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        connection.send_error(msg["id"], "not_found", "No such Overwatch")
        return
    user = connection.user
    # The panel's require_admin only hides the sidebar item: this is the check.
    if (
        not user.is_active
        or user.system_generated
        or (entry.options.get(CONF_PANEL_ACCESS) == ACCESS_ADMINS and not user.is_admin)
    ):
        connection.send_error(msg["id"], "unauthorized", "Not allowed to open Overwatch here")
        return
    coordinator = entry.runtime_data
    if coordinator.data is None or not coordinator.data.panel:
        connection.send_error(
            msg["id"], "not_enabled", "Pick an account for this token in Overwatch's Settings → Home Assistant"
        )
        return
    try:
        ticket, expires_in = await coordinator.api.panel_ticket(user.id, f"Home Assistant · {user.name or 'Home Assistant'}")
    except OverwatchForbidden as err:
        connection.send_error(msg["id"], "not_allowed", str(err))
        return
    except OverwatchError as err:
        _LOGGER.debug("panel ticket failed: %s", type(err).__name__)
        connection.send_error(msg["id"], "failed", "Overwatch couldn't sign the panel in")
        return
    connection.send_result(msg["id"], {"ticket": ticket, "expires_in": expires_in})
