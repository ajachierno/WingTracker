"""Shared entity helpers for Wing Delivery."""
from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN


def service_device(entry_id: str) -> DeviceInfo:
    """The device that groups one mailbox's entities.

    Named "Wing" on purpose: Home Assistant prefixes the device name to entity
    names that don't already start with it, and "Wing Delivery" would turn
    device_tracker.wing_drone into device_tracker.wing_delivery_wing_drone.
    """
    return DeviceInfo(
        identifiers={(DOMAIN, entry_id)},
        name="Wing",
        manufacturer="Wing Aviation",
        entry_type=DeviceEntryType.SERVICE,
    )
