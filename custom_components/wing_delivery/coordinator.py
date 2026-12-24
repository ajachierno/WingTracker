"""Update coordinator for the Wing Delivery integration."""
from __future__ import annotations

import imaplib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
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
from .models import EmailOrder, LiveTracking, WingDeliveryData
from .providers.email_provider import EmailProvider, InvalidAuth, order_age
from .providers.tracking_provider import TrackingProvider
from .state import MODE_GRACE, MODE_LIVE, merge as _merge, resolve
from .zones import async_watch_zones, list_zones, match_zone

_LOGGER = logging.getLogger(__name__)

# How often to re-check the delivered-order grace countdown.
_GRACE_POLL = 60  # seconds

STORAGE_VERSION = 1

# After the zone choice changes, an order this old with no tracking answer is
# assumed finished rather than shown as a fresh "ordered".
_STALE_AFTER = timedelta(hours=1)


def storage_key(entry_id: str) -> str:
    """Storage key for the per-entry record of the last delivered order."""
    return f"{DOMAIN}.{entry_id}"


def missing_zone_issue_id(entry_id: str) -> str:
    """Repair issue id for a chosen zone that no longer exists."""
    return f"zone_missing_{entry_id}"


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
        self._cached_orders: list[EmailOrder] = []
        self._last_email_fetch: datetime | None = None
        # Lifecycle state (see state.resolve): the last order we finished, and
        # when the current order first showed delivered.
        self._completed_order_id: str | None = None
        self._delivered_at: datetime | None = None
        # The last delivered order id is saved to disk so a restart doesn't
        # replay its lingering receipt as a fresh "delivered" (which would
        # re-fire status-change events and any automations watching it).
        self._store: Store[dict[str, str]] | None = (
            Store(hass, STORAGE_VERSION, storage_key(config_entry.entry_id))
            if config_entry is not None
            else None
        )
        self._saved_order_id: str | None = None
        # Entry settings this coordinator was built with (see __init__.py).
        self.reload_settings: tuple[dict, dict] | None = None
        # Zone filter.
        self.zones: list[str] = list(zones)
        self.match_distance = match_distance
        self._settling: _Settling | None = None
        # Drop-off points learned from tracking, for receipts without one, and
        # orders for which neither source has one.
        self._destinations: dict[str | None, tuple[float, float]] = {}
        self._unlocatable: set[str | None] = set()

    @property
    def tracks_all(self) -> bool:
        """True when deliveries to any address are tracked."""
        return ZONES_ALL in self.zones

    @callback
    def async_start_watching_zones(self) -> None:
        """Follow zones being added, removed or changed until the entry unloads."""
        self.config_entry.async_on_unload(
            async_watch_zones(self.hass, self._async_filter_changed)
        )
        self._async_update_issue()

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
        if stored:
            self._saved_order_id = stored.get("delivered_order_id")
            self._completed_order_id = self._saved_order_id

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
        """Where an order is going: from the receipt, else from tracking."""
        if order.latitude is not None and order.longitude is not None:
            return order.latitude, order.longitude
        if order.order_id in self._destinations:
            return self._destinations[order.order_id]
        if self.tracks_all or order.order_id in self._unlocatable:
            return None
        if order.tracking_token:
            live = await self._tracking.async_fetch(
                order.tracking_url, order.tracking_token
            )
            if live is None:
                return None  # no answer this time; ask again on the next update
            if (
                live.destination_latitude is not None
                and live.destination_longitude is not None
            ):
                location = (live.destination_latitude, live.destination_longitude)
                self._destinations[order.order_id] = location
                return location
        self._unlocatable.add(order.order_id)
        _LOGGER.warning(
            "Wing order %s has no delivery location, so it can't be matched to a"
            " zone and is ignored. Choose All addresses to track it",
            order.order_id,
        )
        return None

    async def _async_pick(
        self, orders: list[EmailOrder]
    ) -> tuple[EmailOrder | None, str | None]:
        """The newest order this setup tracks, and the name of its zone."""
        zones = list_zones(self.hass)
        if not self.tracks_all:
            zones = [zone for zone in zones if zone.entity_id in self.zones]
            if not zones:
                return None, None
        for order in orders:
            location = await self._async_location(order)
            zone = (
                match_zone(zones, *location, self.match_distance) if location else None
            )
            if zone is not None:
                return order, zone.name
            if self.tracks_all:
                return order, None
        return None, None

    async def _async_save_delivered(self, order_id: str | None) -> None:
        """Remember a finished order across restarts."""
        if self._store is None or order_id in (None, self._saved_order_id):
            return
        self._saved_order_id = order_id
        await self._store.async_save({"delivered_order_id": order_id})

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
            # keep the last state instead.
            if self.data is None:
                raise UpdateFailed(f"Error fetching Wing email: {err}") from err
            _LOGGER.debug("Wing email fetch failed; keeping last state: %s", err)
            return self.data

        settling = self._settling
        email, zone_name = await self._async_pick(orders)

        # Only hit the tracking API for a current order that isn't already
        # delivered (in its grace countdown) — a completed/delivered order is
        # never re-polled, which is what stopped the flapping.
        in_grace_same_order = (
            self._delivered_at is not None
            and self.data is not None
            and email is not None
            and self.data.order_id == email.order_id
        )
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

        if settling is not None:
            unanswered = need_live and live is None
            if email is not None and email.order_id != settling.shown_order_id:
                age = order_age(email, dt_util.utcnow())
                if live is not None and live.status == STATUS_DELIVERED:
                    # Delivered before the choice changed: old news.
                    self._completed_order_id = email.order_id
                    await self._async_save_delivered(email.order_id)
                    email = live = None
                elif unanswered and age is not None and age > _STALE_AFTER:
                    email = None
            # Finished, unless tracking hasn't answered yet or the choice changed
            # again while this update was running.
            if self._settling is settling and not unanswered:
                self._settling = None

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

        if data.status == STATUS_DELIVERED:
            await self._async_save_delivered(data.order_id)

        if data.status != self._last_status:
            self.hass.bus.async_fire(
                EVENT_STATUS_CHANGED,
                {
                    "order_id": data.order_id,
                    "old_status": self._last_status,
                    "new_status": data.status,
                    "delivery_zone": data.delivery_zone,
                },
            )
            self._last_status = data.status

        if decision.mode == MODE_LIVE:
            interval = self._live_interval
        elif decision.mode == MODE_GRACE:
            interval = _GRACE_POLL
        else:
            interval = self._email_interval
        self.update_interval = timedelta(seconds=interval)
        return data
