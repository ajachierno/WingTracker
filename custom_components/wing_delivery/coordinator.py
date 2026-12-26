"""Update coordinator for the Wing Delivery integration."""
from __future__ import annotations

import imaplib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    DEFAULT_MATCH_DISTANCE,
    DOMAIN,
    EVENT_STATUS_CHANGED,
    STATUS_DELIVERED,
    STATUS_NONE,
    ZONES_ALL,
)
from .drones import DroneFollower
from .models import EmailOrder, LiveTracking, WingDeliveryData
from .providers.email_provider import EmailProvider, InvalidAuth, order_age
from .providers.tracking_provider import TrackingProvider
from .state import MODE_GRACE, MODE_HANDOFF, MODE_LIVE, merge as _merge, resolve
from .zones import ZoneInfo, async_watch_zones, list_zones, match_zone

_LOGGER = logging.getLogger(__name__)

# How often to re-check the delivered-order grace countdown.
_GRACE_POLL = 60  # seconds

STORAGE_VERSION = 1

# After the zone choice changes, an order this old with no tracking answer is
# assumed finished rather than shown as a fresh "ordered".
_STALE_AFTER = timedelta(hours=1)

# Zones defined in YAML are removed and re-added on a reload. Wait this long after
# a zone change before matching orders against the new zones.
_ZONE_SETTLE = 5  # seconds

# How many finished order ids to remember.
_MAX_FINISHED = 20


def storage_key(entry_id: str) -> str:
    """Storage key for the per-entry record of the last delivered order."""
    return f"{DOMAIN}.{entry_id}"


def missing_zone_issue_id(entry_id: str) -> str:
    """Repair issue id for a chosen zone that no longer exists."""
    return f"zone_missing_{entry_id}"


class _Unanswered(Exception):
    """Tracking was asked where an order is going and didn't answer."""


@dataclass(slots=True)
class _Settling:
    """The zone choice just changed; don't replay already-delivered orders."""

    shown_order_id: str | None  # order on display when the choice changed


class WingDeliveryCoordinator(DataUpdateCoordinator[WingDeliveryData]):
    """Poll email (for orders) and live tracking (for an active delivery).

    Two independent cadences:
    - the mailbox is checked every ``email_interval`` seconds;
    - while a delivery is active the coordinator ticks every ``live_interval``
      seconds to refresh the ETA and drone position.

    On the fast (live) ticks the email check is still throttled to
    ``email_interval``, so Gmail isn't hit on every fast tick.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry | None,
        email_provider: EmailProvider,
        tracking_provider: TrackingProvider,
        email_interval: int,
        live_interval: int,
        zones: Sequence[str] = (ZONES_ALL,),
        match_distance: int = DEFAULT_MATCH_DISTANCE,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=email_interval),
        )
        self._email = email_provider
        self._tracking = tracking_provider
        self._email_interval = email_interval
        self._live_interval = live_interval
        self._last_status = STATUS_NONE
        self._last_drone: int | None = None
        # Which drone of the current order is on display.
        self._drones = DroneFollower()
        self._cached_orders: list[EmailOrder] = []
        self._last_email_fetch: datetime | None = None
        # Lifecycle state (see state.resolve): the last order we finished, and
        # when the current order first showed delivered.
        self._completed_order_id: str | None = None
        self._delivered_at: datetime | None = None
        # The last delivered order id is saved to disk so a restart doesn't
        # replay its lingering receipt as a fresh "delivered" (which would
        # re-fire status-change events and any automations watching it).
        self._store: Store[dict[str, Any]] | None = (
            Store(hass, STORAGE_VERSION, storage_key(config_entry.entry_id))
            if config_entry is not None
            else None
        )
        # Recently delivered order ids, oldest first. More than one, because
        # switching zones can bring an earlier finished order back into view.
        self._finished: list[str] = []
        # Entry settings this coordinator was built with (see __init__.py).
        self.reload_settings: tuple[dict, tuple[int, int]] | None = None
        # Zone filter.
        self.zones: list[str] = list(zones)
        self.match_distance = match_distance
        self._settling: _Settling | None = None
        # The zones orders are matched against; refreshed shortly after a change.
        self._zone_infos: list[ZoneInfo] = list_zones(hass)
        self._cancel_zone_timer: CALLBACK_TYPE | None = None
        # Drop-off points learned from tracking, for receipts without one.
        self._destinations: dict[str | None, tuple[float, float]] = {}
        self._warned: set[str | None] = set()

    @property
    def tracks_all(self) -> bool:
        """True when deliveries to any address are tracked."""
        return ZONES_ALL in self.zones

    @callback
    def async_start_watching_zones(self) -> None:
        """Follow zones being added, removed or changed until the entry unloads."""
        self.config_entry.async_on_unload(
            async_watch_zones(self.hass, self._async_zones_changed)
        )
        self.config_entry.async_on_unload(self._async_cancel_zone_timer)
        self._async_update_issue()

    @callback
    def _async_cancel_zone_timer(self) -> None:
        if self._cancel_zone_timer is not None:
            self._cancel_zone_timer()
            self._cancel_zone_timer = None

    @callback
    def _async_zones_changed(self) -> None:
        """Update the zone list now, and match orders again once zones settle."""
        self._async_update_issue()
        self.async_update_listeners()

        @callback
        def _settled(_now: datetime) -> None:
            self._cancel_zone_timer = None
            self._async_filter_changed()

        self._async_cancel_zone_timer()
        self._cancel_zone_timer = async_call_later(self.hass, _ZONE_SETTLE, _settled)

    @callback
    def async_set_zones(self, zones: Sequence[str], match_distance: int) -> None:
        """Apply a new zone choice without reloading the integration."""
        self.zones = list(zones)
        self.match_distance = match_distance
        self._async_filter_changed()

    @callback
    def _async_filter_changed(self) -> None:
        """Re-evaluate the current orders against the zones."""
        # Keep the earliest snapshot if several changes land before a refresh.
        if self._settling is not None:
            shown = self._settling.shown_order_id
        else:
            shown = self.data.order_id if self.data else None
        self._settling = _Settling(shown)
        self._zone_infos = list_zones(self.hass)
        self._async_update_issue()
        self.async_update_listeners()
        self.config_entry.async_create_task(
            self.hass, self.async_request_refresh(), "wing_delivery zone change"
        )

    @callback
    def _async_update_issue(self) -> None:
        """Raise or clear the repair notice for a chosen zone that is gone."""
        issue_id = missing_zone_issue_id(self.config_entry.entry_id)
        existing = {zone.entity_id for zone in list_zones(self.hass)}
        missing = (
            [] if self.tracks_all else [z for z in self.zones if z not in existing]
        )
        if not missing:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="zone_missing",
            translation_placeholders={"zones": ", ".join(missing)},
        )

    async def _async_setup(self) -> None:
        """Restore the last delivered order before the first refresh."""
        if self._store is None:
            return
        stored = await self._store.async_load()
        if stored is None:
            await self._async_save()
            return
        self._completed_order_id = stored.get("delivered_order_id")
        self._finished = list(stored.get("finished_order_ids", []))
        if self._completed_order_id and self._completed_order_id not in self._finished:
            self._finished.append(self._completed_order_id)
        # Drones that already delivered, if we stopped partway through an order.
        if partial := stored.get("partial_order"):
            self._drones = DroneFollower(partial["order_id"], partial["delivered"])
        # Versions before 0.9.0 saved no choice and tracked everything.
        previous = (
            stored.get("zones", [ZONES_ALL]),
            stored.get("match_distance", DEFAULT_MATCH_DISTANCE),
        )
        if previous != (self.zones, self.match_distance):
            self._settling = _Settling(None)
        elif "zones" not in stored:
            await self._async_save()

    async def _async_save(self) -> None:
        """Save finished orders and the zone choice they were seen with."""
        if self._store is None:
            return
        record: dict[str, Any] = {
            "delivered_order_id": self._finished[-1] if self._finished else None,
            "finished_order_ids": self._finished,
            "zones": self.zones,
            "match_distance": self.match_distance,
        }
        if self._drones.delivered and self._drones.order_id not in self._finished:
            record["partial_order"] = {
                "order_id": self._drones.order_id,
                "delivered": list(self._drones.delivered),
            }
        await self._store.async_save(record)

    @staticmethod
    def merge(
        email: EmailOrder | None, live: LiveTracking | None
    ) -> WingDeliveryData:
        """Combine email and live data; live fields win when present."""
        if email is None:
            return WingDeliveryData.empty()
        return _merge(email, live)

    async def _async_fetch_orders(self) -> list[EmailOrder]:
        """Return recent orders (newest first), re-fetching at most every email interval.

        Between fetches the previous result is reused, so fast live-tracking ticks
        don't hit the mailbox. Raises on IMAP/OS errors; the caller decides how to
        handle them.
        """
        now = dt_util.utcnow()
        due = (
            self._last_email_fetch is None
            or (now - self._last_email_fetch).total_seconds()
            >= self._email_interval
        )
        if due:
            self._cached_orders = await self._email.async_fetch_recent(self.hass)
            self._last_email_fetch = now
        return self._cached_orders

    async def _async_location(self, order: EmailOrder) -> tuple[float, float] | None:
        """Where an order is going: from the receipt, else from tracking.

        Raises _Unanswered when tracking had to be asked and didn't answer.
        """
        if order.latitude is not None and order.longitude is not None:
            return order.latitude, order.longitude
        if order.order_id in self._destinations:
            return self._destinations[order.order_id]
        if self.tracks_all:
            return None
        if order.tracking_token:
            live = await self._tracking.async_fetch(
                order.tracking_url, order.tracking_token
            )
            if live is None:
                raise _Unanswered
            if (
                live.destination_latitude is not None
                and live.destination_longitude is not None
            ):
                location = (live.destination_latitude, live.destination_longitude)
                self._destinations[order.order_id] = location
                return location
        if order.order_id not in self._warned:
            self._warned.add(order.order_id)
            _LOGGER.warning(
                "Wing order %s has no delivery location, so it can't be matched to"
                " a zone and is ignored. Choose All addresses to track it",
                order.order_id,
            )
        return None

    async def _async_pick(
        self, orders: list[EmailOrder]
    ) -> tuple[EmailOrder | None, str | None, bool]:
        """The newest order this setup tracks and the name of its zone.

        The last value is True when an order couldn't be placed because tracking
        didn't answer.
        """
        zones = self._zone_infos
        if not self.tracks_all:
            zones = [zone for zone in zones if zone.entity_id in self.zones]
            if not zones:
                return None, None, False
        unanswered = False
        for order in orders:
            try:
                location = await self._async_location(order)
            except _Unanswered:
                unanswered = True
                continue
            zone = (
                match_zone(zones, *location, self.match_distance) if location else None
            )
            if zone is not None:
                return order, zone.name, unanswered
            if self.tracks_all:
                return order, None, unanswered
        return None, None, unanswered

    async def _async_mark_finished(self, order_id: str | None) -> None:
        """Remember a delivered order, also across restarts."""
        if order_id is None or order_id in self._finished:
            return
        self._finished = [*self._finished, order_id][-_MAX_FINISHED:]
        await self._async_save()

    async def _async_update_data(self) -> WingDeliveryData:
        try:
            orders = await self._async_fetch_orders()
        except InvalidAuth as err:
            # A rejected password won't fix itself. Fail loudly so HA starts
            # the reauth flow instead of silently keeping stale state.
            raise ConfigEntryAuthFailed(
                f"Mailbox login rejected: {err}"
            ) from err
        except (imaplib.IMAP4.error, OSError) as err:
            # First-ever fetch failing means setup can't validate -> surface it.
            # A later transient hiccup must NOT flap entities to "unavailable":
            # carry on with the orders already known.
            if self.data is None:
                raise UpdateFailed(f"Error fetching Wing email: {err}") from err
            _LOGGER.debug("Wing email fetch failed; using the last orders: %s", err)
            orders = self._cached_orders

        settling = self._settling
        email, zone_name, unplaced = await self._async_pick(orders)

        # Only hit the tracking API for a current order that isn't already
        # delivered (in its grace countdown) — a completed/delivered order is
        # never re-polled, which is what stopped the flapping.
        in_grace_same_order = (
            self._delivered_at is not None
            and self.data is not None
            and email is not None
            and self.data.order_id == email.order_id
        )
        if (
            email is not None
            and email.order_id in self._finished
            and not in_grace_same_order
        ):
            self._completed_order_id = email.order_id
        need_live = (
            email is not None
            and email.order_id != self._completed_order_id
            and bool(email.tracking_token)
            and not in_grace_same_order
        )
        live = (
            await self._tracking.async_fetch(email.tracking_url, email.tracking_token)
            if need_live
            else None
        )

        if live is not None:
            if settling is not None and email.order_id != settling.shown_order_id:
                self._drones.end_hold()  # that delivery isn't on display
            live = self._drones.follow(email.order_id, live, dt_util.utcnow())

        if (
            live is not None
            and live.destination_latitude is not None
            and live.destination_longitude is not None
            and zone_name is None
        ):
            destination = (live.destination_latitude, live.destination_longitude)
            self._destinations[email.order_id] = destination
            if zone := match_zone(self._zone_infos, *destination, self.match_distance):
                zone_name = zone.name

        if settling is not None:
            unanswered = unplaced or (need_live and live is None)
            if email is not None and email.order_id != settling.shown_order_id:
                age = order_age(email, dt_util.utcnow())
                if live is not None and live.all_delivered:
                    # Delivered before the choice changed: old news.
                    self._completed_order_id = email.order_id
                    await self._async_mark_finished(email.order_id)
                    email = live = None
                elif unanswered and age is not None and age > _STALE_AFTER:
                    email = None
                else:
                    # On display from here on, so its delivery is news.
                    settling.shown_order_id = email.order_id
            # Done, unless tracking hasn't answered yet or the choice changed
            # again while this update was running.
            if self._settling is settling and not unanswered:
                self._settling = None
                await self._async_save()

        previous = self.data
        decision = resolve(
            self.data,
            self._completed_order_id,
            self._delivered_at,
            email,
            live,
            dt_util.utcnow(),
        )
        self._completed_order_id = decision.completed_order_id
        self._delivered_at = decision.delivered_at
        data = decision.data
        data.delivery_zone = zone_name if data.order_id is not None else None

        if decision.mode == MODE_GRACE:
            await self._async_mark_finished(data.order_id)
        elif decision.mode == MODE_HANDOFF and data is not previous:
            await self._async_save()

        # Two drones can land close together: the second is still a new delivery.
        next_drone_delivered = (
            data.status == STATUS_DELIVERED
            and self._last_drone is not None
            and data.drone != self._last_drone
        )
        if data.status != self._last_status or next_drone_delivered:
            self.hass.bus.async_fire(
                EVENT_STATUS_CHANGED,
                {
                    "order_id": data.order_id,
                    "old_status": self._last_status,
                    "new_status": data.status,
                    "delivery_zone": data.delivery_zone,
                    "drone": data.drone,
                    "drones": data.drones,
                },
            )
            self._last_status = data.status
        self._last_drone = data.drone

        if decision.mode == MODE_LIVE:
            interval = self._live_interval
        elif decision.mode == MODE_HANDOFF:
            interval = self._live_interval
            if (until := self._drones.hold_until) is not None:
                left = (until - dt_util.utcnow()).total_seconds()
                if left > 0:
                    interval = max(1, left)
        elif decision.mode == MODE_GRACE:
            interval = _GRACE_POLL
        else:
            interval = self._email_interval
        self.update_interval = timedelta(seconds=interval)
        return data
