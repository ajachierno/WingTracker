"""Match Wing drop-off points to Home Assistant zones."""
from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, State, callback
from homeassistant.util.location import distance

ZONE_DOMAIN = "zone"
HOME_ZONE = "zone.home"


@dataclass(frozen=True, slots=True)
class ZoneInfo:
    """The parts of a zone that matter for matching and labels."""

    entity_id: str
    name: str
    latitude: float
    longitude: float
    radius: float


def _zone_info(state: State | None) -> ZoneInfo | None:
    if state is None:
        return None
    try:
        return ZoneInfo(
            entity_id=state.entity_id,
            name=state.name,
            latitude=float(state.attributes["latitude"]),
            longitude=float(state.attributes["longitude"]),
            radius=float(state.attributes.get("radius", 0)),
        )
    except (KeyError, TypeError, ValueError):
        return None


def list_zones(hass: HomeAssistant) -> list[ZoneInfo]:
    """Every zone that currently exists: Home first, then by name."""
    zones = (_zone_info(state) for state in hass.states.async_all(ZONE_DOMAIN))
    return sorted(
        (zone for zone in zones if zone is not None),
        key=lambda z: (z.entity_id != HOME_ZONE, z.name.casefold(), z.entity_id),
    )


def zone_labels(
    zones: Iterable[ZoneInfo], reserved: Iterable[str] = ()
) -> dict[str, str]:
    """Map entity id -> label, adding the entity id when names collide."""
    zones = list(zones)
    names = [zone.name for zone in zones] + list(reserved)
    return {
        zone.entity_id: (
            zone.name
            if names.count(zone.name) == 1
            else f"{zone.name} ({zone.entity_id})"
        )
        for zone in zones
    }


def match_zone(
    zones: Iterable[ZoneInfo],
    latitude: float,
    longitude: float,
    match_distance: float,
) -> ZoneInfo | None:
    """Nearest zone whose radius (or the match distance, if larger) covers a point."""
    best: tuple[float, ZoneInfo] | None = None
    for zone in zones:
        metres = distance(latitude, longitude, zone.latitude, zone.longitude)
        if metres is None or metres > max(zone.radius, match_distance):
            continue
        if best is None or metres < best[0]:
            best = (metres, zone)
    return best[1] if best else None


@callback
def async_watch_zones(
    hass: HomeAssistant, action: Callable[[], None]
) -> CALLBACK_TYPE:
    """Call ``action`` when a zone is added, removed, renamed, moved or resized.

    A zone's state also changes whenever somebody enters or leaves it; those
    changes are ignored.
    """

    @callback
    def _is_zone(event_data) -> bool:
        return event_data["entity_id"].startswith(f"{ZONE_DOMAIN}.")

    @callback
    def _changed(event: Event) -> None:
        if _zone_info(event.data["old_state"]) != _zone_info(event.data["new_state"]):
            action()

    return hass.bus.async_listen(EVENT_STATE_CHANGED, _changed, event_filter=_is_zone)
