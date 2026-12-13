"""Set up Overwatch: its address and an API token made in Overwatch's settings.

An entry is keyed by Overwatch's own id (0.32 and later), so its address can
change (Reconfigure) without losing entities; older Overwatch keys it by the
address it was added at.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import SelectOptionDict, SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import Cameras, OverwatchAPI, OverwatchAuthError, OverwatchError, OverwatchNotOverwatch, OverwatchRateLimited
from .const import (
    ACCESS_ADMINS,
    ACCESS_EVERYONE,
    CONF_LIVE_ROUTE,
    CONF_NOTIFY_TARGETS,
    CONF_PANEL_ACCESS,
    CONF_STREAM,
    DOMAIN,
    ROUTE_AUTO,
    ROUTE_HA,
    ROUTE_OVERWATCH,
    STREAM_MAIN,
    STREAM_SUB,
)


# The "moved" step's field, and its answer for "a different Overwatch".
CONF_ENTRY = "entry"
NEW_ENTRY = "new"


def _normalise(url: str) -> str:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    return url


class OverwatchConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1
    _new: dict[str, str]
    # 2: entries follow Overwatch's own id when it sends one (0.32). Existing
    # entries move over at setup, which has the camera list in hand: no network
    # call in a migration step.
    MINOR_VERSION = 2

    async def _check(self, url: str, token: str) -> tuple[str | None, Cameras | None]:
        """The error key for these details, or the camera list if they work."""
        try:
            cameras = await OverwatchAPI(async_get_clientsession(self.hass), url, token).cameras()
        except OverwatchAuthError:
            return "invalid_auth", None
        except OverwatchRateLimited:  # subclasses of OverwatchError: before it
            return "rate_limited", None
        except OverwatchNotOverwatch:
            return "not_overwatch", None
        except OverwatchError:
            return "cannot_connect", None
        return None, cameras

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            url = _normalise(user_input[CONF_URL])
            token = user_input[CONF_TOKEN].strip()
            if not urlsplit(url).hostname:
                errors[CONF_URL] = "invalid_url"
            else:
                error, cameras = await self._check(url, token)
                if error is not None or cameras is None:
                    errors["base"] = error or "cannot_connect"
                else:
                    await self.async_set_unique_id(cameras.instance_id or url.lower())
                    # The same Overwatch added at a new address: the entry follows it.
                    self._abort_if_unique_id_configured(updates={CONF_URL: url})
                    self._new = {CONF_URL: url, CONF_TOKEN: token}
                    # An entry from before 0.6 is still keyed by its old address
                    # until it sets up once. If that address no longer answers, it
                    # may well be this Overwatch, moved: ask, rather than add a
                    # second entry beside it with "_2" entity ids.
                    if cameras.instance_id and self._unmigrated():
                        return await self.async_step_moved()
                    return self._create()
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_URL): str, vol.Required(CONF_TOKEN): str}),
                user_input or {},
            ),
            errors=errors,
        )

    def _unmigrated(self) -> list[ConfigEntry]:
        """Entries still keyed by an address that aren't running."""
        return [
            e
            for e in self.hass.config_entries.async_entries(DOMAIN)
            if e.unique_id and "://" in e.unique_id and e.state is not ConfigEntryState.LOADED
        ]

    def _create(self) -> ConfigFlowResult:
        url = self._new[CONF_URL]
        return self.async_create_entry(title=urlsplit(url).hostname or url, data=self._new)

    async def async_step_moved(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Is the Overwatch just added one of the entries that can't reach theirs?"""
        candidates = self._unmigrated()
        if user_input is not None:
            entry = next((e for e in candidates if e.entry_id == user_input[CONF_ENTRY]), None)
            if entry is None:  # "new", or the entry has gone meanwhile
                return self._create()
            # Setup then moves it onto Overwatch's id, keeping its entities.
            return self.async_update_reload_and_abort(entry, data_updates=self._new, reason="moved")
        if not candidates:
            return self._create()
        options = [SelectOptionDict(value=e.entry_id, label=f"{e.title} ({e.data.get(CONF_URL, '')})") for e in candidates]
        options.append(SelectOptionDict(value=NEW_ENTRY, label="A different Overwatch: add it"))
        return self.async_show_form(
            step_id="moved",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ENTRY, default=candidates[0].entry_id): SelectSelector(
                        SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST, translation_key=CONF_ENTRY)
                    )
                }
            ),
            description_placeholders={"url": self._new[CONF_URL]},
        )

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Overwatch moved (a new address, or https): keep the entry and its entities."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            url = _normalise(user_input[CONF_URL])
            token = (user_input.get(CONF_TOKEN) or "").strip() or entry.data[CONF_TOKEN]
            if not urlsplit(url).hostname:
                errors[CONF_URL] = "invalid_url"
            else:
                error, cameras = await self._check(url, token)
                if error is not None or cameras is None:
                    errors["base"] = error or "cannot_connect"
                else:
                    instance = cameras.instance_id
                    # An entry keyed by Overwatch's id must stay on that Overwatch.
                    if instance and entry.unique_id and "://" not in entry.unique_id and entry.unique_id != instance:
                        return self.async_abort(reason="wrong_server")
                    if instance and any(
                        e.unique_id == instance and e.entry_id != entry.entry_id
                        for e in self.hass.config_entries.async_entries(DOMAIN)
                    ):
                        return self.async_abort(reason="already_configured")
                    return self.async_update_reload_and_abort(entry, data_updates={CONF_URL: url, CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required(CONF_URL): str, vol.Optional(CONF_TOKEN): str}),
                {CONF_URL: user_input[CONF_URL] if user_input else entry.data[CONF_URL]},
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A revoked token: ask for a new one."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            token = user_input[CONF_TOKEN].strip()
            error, _ = await self._check(entry.data[CONF_URL], token)
            if error is not None:
                errors["base"] = error
            else:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_TOKEN: token})
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_TOKEN): str}),
            description_placeholders={"url": entry.data[CONF_URL]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return OverwatchOptionsFlow()


class OverwatchOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        options = self.config_entry.options
        targets = self._notify_targets()
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_STREAM, default=options.get(CONF_STREAM, STREAM_MAIN)): _select(
                        CONF_STREAM, [STREAM_MAIN, STREAM_SUB]
                    ),
                    vol.Required(CONF_LIVE_ROUTE, default=options.get(CONF_LIVE_ROUTE, ROUTE_AUTO)): _select(
                        CONF_LIVE_ROUTE, [ROUTE_AUTO, ROUTE_OVERWATCH, ROUTE_HA]
                    ),
                    vol.Required(CONF_PANEL_ACCESS, default=options.get(CONF_PANEL_ACCESS, ACCESS_EVERYONE)): _select(
                        CONF_PANEL_ACCESS, [ACCESS_EVERYONE, ACCESS_ADMINS]
                    ),
                    # Only targets that exist now: a phone removed from Home
                    # Assistant drops out when the options are saved.
                    vol.Optional(
                        CONF_NOTIFY_TARGETS,
                        default=[t for t in options.get(CONF_NOTIFY_TARGETS) or [] if t in targets],
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=targets,
                            multiple=True,
                            custom_value=False,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
        )

    def _notify_targets(self) -> list[str]:
        """The notify services there are now, the companion app's phones first."""
        services = self.hass.services.async_services().get("notify", {})
        # send_message is the notify entities' service: it needs an entity, not a title and message.
        names = sorted(name for name in services if name != "send_message")
        return [n for n in names if n.startswith("mobile_app_")] + [n for n in names if not n.startswith("mobile_app_")]


def _select(key: str, options: list[str]) -> SelectSelector:
    return SelectSelector(SelectSelectorConfig(options=options, mode=SelectSelectorMode.LIST, translation_key=key))
