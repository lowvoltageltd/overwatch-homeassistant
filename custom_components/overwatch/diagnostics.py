"""Diagnostics for a bug report: the entry and Overwatch's last answer, without secrets."""

from __future__ import annotations

import dataclasses
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_TOKEN
from homeassistant.core import HomeAssistant

from .coordinator import OverwatchConfigEntry
from .panel import VERSION

# The restream login is in the camera list; the token is in the entry.
TO_REDACT_DATA = {CONF_TOKEN}
TO_REDACT_OVERWATCH = {"password", "username"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: OverwatchConfigEntry) -> dict[str, Any]:
    coordinator = entry.runtime_data
    data = coordinator.data
    return {
        "entry": {
            "unique_id": entry.unique_id,
            "version": VERSION,
            "data": async_redact_data(entry.data, TO_REDACT_DATA),
            "options": dict(entry.options),
        },
        "overwatch": async_redact_data(dataclasses.asdict(data), TO_REDACT_OVERWATCH) if data else None,
        "last_update_success": coordinator.last_update_success,
        # The notification stream: its state, never the token.
        "notifications": coordinator.notifications.diagnostics() if coordinator.notifications else None,
    }
