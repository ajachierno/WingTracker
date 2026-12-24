"""Normalized data models for the Wing Delivery integration."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .const import STATUS_DELIVERED, STATUS_NONE


@dataclass(slots=True)
class EmailOrder:
    """Order details parsed from a Wing order email."""

    order_id: str | None
    status: str
    tracking_url: str | None
    tracking_token: str | None
    last_update: datetime | None
    items: list[str] = field(default_factory=list)
    # Drop-off point. Private: used for zone matching only, never exposed.
    latitude: float | None = None
    longitude: float | None = None
    # Item names per Wing package id. Each package flies on its own drone.
    package_items: dict[str, list[str]] = field(default_factory=dict)


@dataclass(slots=True)
class PackageTracking:
    """One package of an order, and the drone carrying it."""

    package_id: str
    status: str | None
    eta_minutes: int | None = None
    eta_at: datetime | None = None
    latitude: float | None = None
    longitude: float | None = None


@dataclass(slots=True)
class LiveTracking:
    """Live delivery details from Wing's tracking endpoint."""

    status: str | None
    eta_minutes: int | None
    latitude: float | None
    longitude: float | None
    updated_at: datetime | None
    # Drop-off point. Private: used for zone matching only, never exposed.
    destination_latitude: float | None = None
    destination_longitude: float | None = None
    packages: list[PackageTracking] = field(default_factory=list)
    # Which drone the fields above describe (see drones.py).
    package_id: str | None = None
    drone: int | None = None
    drones: int | None = None
    more_to_come: bool = False  # delivered, but another drone is still due

    @property
    def all_delivered(self) -> bool:
        """True when nothing in the order is still on its way."""
        if self.packages:
            return all(p.status == STATUS_DELIVERED for p in self.packages)
        return self.status == STATUS_DELIVERED


@dataclass(slots=True)
class WingDeliveryData:
    """Merged delivery state consumed by entities."""

    status: str
    order_id: str | None
    eta_minutes: int | None
    latitude: float | None
    longitude: float | None
    tracking_url: str | None
    last_update: datetime | None
    items: list[str] = field(default_factory=list)
    delivery_zone: str | None = None  # name of the zone the order is going to
    drone: int | None = None  # which drone this is, counting from 1
    drones: int | None = None  # how many drones the order takes
    more_to_come: bool = False  # delivered, but another drone is still due

    @classmethod
    def empty(cls) -> "WingDeliveryData":
        """Return an inactive state."""
        return cls(
            status=STATUS_NONE,
            order_id=None,
            eta_minutes=None,
            latitude=None,
            longitude=None,
            tracking_url=None,
            last_update=None,
        )
