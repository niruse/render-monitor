"""Render Monitor: read-only summary and advice for Render.com services."""
from __future__ import annotations

import json
import logging
import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api import RenderClient
from .const import CONF_API_KEY, DOMAIN
from .coordinator import RenderCoordinator

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

WWW = os.path.join(os.path.dirname(__file__), "www")
STATIC_URL = "/render_monitor_static"
CARD_FILE = "render-monitor-card.js"
TEXTS_FILE = "advice_texts.json"

RenderConfigEntry = ConfigEntry[RenderCoordinator]


def _read_texts() -> dict[str, str]:
    with open(os.path.join(WWW, TEXTS_FILE), encoding="utf-8") as handle:
        return json.load(handle)


def _card_version() -> int | None:
    path = os.path.join(WWW, CARD_FILE)
    return int(os.path.getmtime(path)) if os.path.isfile(path) else None


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Advice texts, and the bundled dashboard card (served from www/, cache-busted by mtime)."""
    hass.data.setdefault(DOMAIN, {})["texts"] = await hass.async_add_executor_job(_read_texts)
    if hass.http is None:  # no web server (tests, safe mode): nothing to serve
        return True
    from homeassistant.components.frontend import add_extra_js_url
    from homeassistant.components.http import StaticPathConfig

    await hass.http.async_register_static_paths([StaticPathConfig(STATIC_URL, WWW, False)])
    version = await hass.async_add_executor_job(_card_version)
    if version is not None:
        add_extra_js_url(hass, f"{STATIC_URL}/{CARD_FILE}?v={version}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RenderConfigEntry) -> bool:
    client = RenderClient(async_get_clientsession(hass), entry.data[CONF_API_KEY])
    coordinator = RenderCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    _remove_stale_devices(hass, entry, coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    # The first refresh above is the fast part only, so start-up never waits for metrics and logs.
    entry.async_create_background_task(
        hass, coordinator.async_refresh(), f"{DOMAIN} first metrics and logs", eager_start=False
    )
    return True


def _monitored(coordinator: RenderCoordinator | None) -> set[str]:
    return set((getattr(coordinator, "data", None) or {}).get("services") or {})


def _remove_stale_devices(hass: HomeAssistant, entry: RenderConfigEntry, coordinator: RenderCoordinator) -> None:
    """Drop the devices of services that are no longer monitored (unticked in the options, or deleted at Render).

    Only here, right after set-up read the services list successfully, never on a later cycle. An empty
    list removes nothing: a leftover can then be deleted by hand (async_remove_config_entry_device).
    """
    monitored = _monitored(coordinator)
    if not monitored:
        return
    registry = dr.async_get(hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        ours = {ident[1] for ident in device.identifiers if ident[0] == DOMAIN}
        if ours and not ours & monitored:
            registry.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: RenderConfigEntry, device: dr.DeviceEntry
) -> bool:
    """The Delete button of a device: allowed only for a service that is not monitored now.

    An entry that is not loaded monitors nothing; a device deleted then comes back at set-up if its
    service is still monitored.
    """
    monitored = _monitored(getattr(entry, "runtime_data", None))
    return not any(ident[0] == DOMAIN and ident[1] in monitored for ident in device.identifiers)


async def async_unload_entry(hass: HomeAssistant, entry: RenderConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: RenderConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
