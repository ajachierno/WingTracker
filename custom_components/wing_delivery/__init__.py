"""The Wing Delivery integration."""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .const import (
    CONF_EMAIL_INTERVAL,
    CONF_FOLDER,
    CONF_LIVE_INTERVAL,
    CONF_MATCH_DISTANCE,
    CONF_SCAN_INTERVAL,
    CONF_SENDER,
    CONF_ZONES,
    DEFAULT_EMAIL_INTERVAL,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_MATCH_DISTANCE,
    DOMAIN,
    PLATFORMS,
    ZONES_ALL,
)
from .coordinator import (
    STORAGE_VERSION,
    WingDeliveryCoordinator,
    missing_zone_issue_id,
    storage_key,
)
from .providers.email_provider import EmailProvider
from .providers.tracking_provider import TrackingProvider


def _zone_options(entry: ConfigEntry) -> tuple[list[str], int]:
    """The chosen zones and match distance; setups without a choice track all."""
    return (
        list(entry.options.get(CONF_ZONES) or [ZONES_ALL]),
        entry.options.get(CONF_MATCH_DISTANCE, DEFAULT_MATCH_DISTANCE),
    )


def _reload_settings(entry: ConfigEntry) -> tuple[dict, dict]:
    """Everything that needs a reload when it changes (all but the zone choice)."""
    options = {
        key: value
        for key, value in entry.options.items()
        if key not in (CONF_ZONES, CONF_MATCH_DISTANCE)
    }
    return dict(entry.data), options


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Wing Delivery from a config entry."""
    email_provider = EmailProvider(
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        folder=entry.data[CONF_FOLDER],
        sender=entry.data[CONF_SENDER],
    )
    tracking_provider = TrackingProvider(async_get_clientsession(hass))
    # email interval falls back to the legacy single "scan_interval" for entries
    # created before the split; options override data.
    email_interval = entry.options.get(
        CONF_EMAIL_INTERVAL,
        entry.data.get(
            CONF_EMAIL_INTERVAL,
            entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_EMAIL_INTERVAL),
        ),
    )
    live_interval = entry.options.get(
        CONF_LIVE_INTERVAL,
        entry.data.get(CONF_LIVE_INTERVAL, DEFAULT_LIVE_INTERVAL),
    )
    zones, match_distance = _zone_options(entry)
    coordinator = WingDeliveryCoordinator(
        hass,
        entry,
        email_provider,
        tracking_provider,
        email_interval,
        live_interval,
        zones,
        match_distance,
    )
    coordinator.reload_settings = _reload_settings(entry)
    await coordinator.async_config_entry_first_refresh()
    coordinator.async_start_watching_zones()

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete what the entry left behind when it is removed."""
    ir.async_delete_issue(hass, DOMAIN, missing_zone_issue_id(entry.entry_id))
    await Store(hass, STORAGE_VERSION, storage_key(entry.entry_id)).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply a new zone choice in place; reload for any other change."""
    coordinator: WingDeliveryCoordinator | None = hass.data.get(DOMAIN, {}).get(
        entry.entry_id
    )
    if (
        coordinator is not None
        and coordinator.reload_settings == _reload_settings(entry)
    ):
        zones, match_distance = _zone_options(entry)
        if (zones, match_distance) != (coordinator.zones, coordinator.match_distance):
            coordinator.async_set_zones(zones, match_distance)
        return
    await hass.config_entries.async_reload(entry.entry_id)
