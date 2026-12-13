"""Each camera's notifications as an event entity, for automations and the history.

Triggered by the entry's notification stream (notifications.py): a detection
reports its class (person, vehicle, doorbell...), a health change "offline",
"online" or "fault". Only what Overwatch notifies arrives here, so its rules
(classes, cameras, cooldown) decide what shows. It sits on the camera's device,
beside the camera entity.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .camera import camera_device_info
from .const import DOMAIN, EVENT_TYPES, signal_notification
from .coordinator import OverwatchConfigEntry, OverwatchCoordinator

# The notification fields an event carries as its attributes.
_ATTRIBUTES = ("id", "kind", "classes", "label", "title", "body", "link")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: OverwatchConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def sync() -> None:
        current = set(coordinator.data.cameras)
        if new := current - known:
            known.update(new)
            async_add_entities(OverwatchEventEntity(coordinator, cam_id) for cam_id in sorted(new))
        if gone := known - current:
            known.difference_update(gone)
            # camera.py removes the device; the entity goes here too, whichever runs first.
            ent_reg = er.async_get(hass)
            for cam_id in gone:
                if entity_id := ent_reg.async_get_entity_id("event", DOMAIN, _unique_id(entry, cam_id)):
                    ent_reg.async_remove(entity_id)

    sync()
    entry.async_on_unload(coordinator.async_add_listener(sync))


def _unique_id(entry: OverwatchConfigEntry, cam_id: str) -> str:
    # The camera's own unique id (camera.py) plus what this entity is.
    return f"{entry.unique_id}/{cam_id}/detection"


class OverwatchEventEntity(CoordinatorEntity[OverwatchCoordinator], EventEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "detection"
    _attr_event_types = EVENT_TYPES

    def __init__(self, coordinator: OverwatchCoordinator, cam_id: str) -> None:
        super().__init__(coordinator)
        self._cam_id = cam_id
        self._attr_unique_id = _unique_id(coordinator.config_entry, cam_id)
        self._attr_device_info = camera_device_info(coordinator, cam_id)

    @property
    def available(self) -> bool:
        return super().available and self._cam_id in self.coordinator.data.cameras

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_notification(self.coordinator.config_entry.entry_id), self._notification
            )
        )

    @callback
    def _notification(self, note: dict[str, Any]) -> None:
        if note.get("camera") != self._cam_id or note.get("kind") not in ("detection", "health"):
            return
        event_type = note.get("class")
        # A class this entity doesn't list (one Overwatch adds later) waits for an update here.
        if event_type not in EVENT_TYPES:
            return
        self._trigger_event(event_type, {key: note[key] for key in _ATTRIBUTES if key in note})
        self.async_write_ha_state()
