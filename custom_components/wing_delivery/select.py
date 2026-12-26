"""Select platform: quick choice of which address to track."""
from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import ALL_LABEL, CONF_ZONES, DOMAIN, SEVERAL_LABEL, ZONES_ALL
from .coordinator import WingDeliveryCoordinator
from .entity import service_device
from .zones import list_zones, zone_labels


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: WingDeliveryCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([WingZoneSelect(coordinator, entry)])


class WingZoneSelect(CoordinatorEntity[WingDeliveryCoordinator], SelectEntity):
    """Pick one zone, or all addresses.

    The list is read from the current zones, and the coordinator refreshes this
    entity when zones change. Several zones at once are chosen in the options.
    """

    _attr_name = "Wing Delivery Zone"
    _attr_icon = "mdi:map-marker-radius"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, coordinator: WingDeliveryCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_zone"
        self._attr_device_info = service_device(entry.entry_id)

    @property
    def available(self) -> bool:
        """The setting stays usable even when the mailbox can't be reached."""
        return True

    def _labels(self) -> dict[str, str]:
        return zone_labels(list_zones(self.hass), (ALL_LABEL, SEVERAL_LABEL))

    @property
    def options(self) -> list[str]:
        options = [ALL_LABEL, *self._labels().values()]
        if len(self.coordinator.zones) > 1:
            options.append(SEVERAL_LABEL)
        return options

    @property
    def current_option(self) -> str | None:
        """The current choice; None when the chosen zone no longer exists."""
        if self.coordinator.tracks_all:
            return ALL_LABEL
        if len(self.coordinator.zones) > 1:
            return SEVERAL_LABEL
        return self._labels().get(self.coordinator.zones[0])

    async def async_select_option(self, option: str) -> None:
        """Save the choice; the entry's update listener applies it."""
        if option == SEVERAL_LABEL:
            return
        if option == ALL_LABEL:
            chosen = ZONES_ALL
        else:
            chosen = next(
                zone_id for zone_id, label in self._labels().items() if label == option
            )
        self.hass.config_entries.async_update_entry(
            self._entry, options={**self._entry.options, CONF_ZONES: [chosen]}
        )
