import pytest

from custom_components.wing_delivery.coordinator import WingDeliveryCoordinator
from custom_components.wing_delivery.models import EmailOrder, LiveTracking
from custom_components.wing_delivery.const import (
    EVENT_STATUS_CHANGED,
    STATUS_EN_ROUTE,
    STATUS_ARRIVING,
    STATUS_DELIVERED,
    STATUS_NONE,
)


def test_merge_email_only():
    email = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
        items=["Lasagna"],
    )
    data = WingDeliveryCoordinator.merge(email, None)
    assert data.status == STATUS_EN_ROUTE
    assert data.order_id == "A1"
    assert data.eta_minutes is None
    assert data.latitude is None
    assert data.items == ["Lasagna"]


def test_merge_live_overrides_status_and_adds_position():
    email = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
    )
    live = LiveTracking(
        status=STATUS_ARRIVING, eta_minutes=6,
        latitude=32.9, longitude=-96.9, updated_at=None,
    )
    data = WingDeliveryCoordinator.merge(email, live)
    assert data.status == STATUS_ARRIVING
    assert data.eta_minutes == 6
    assert data.latitude == 32.9


def test_merge_no_order_is_empty():
    data = WingDeliveryCoordinator.merge(None, None)
    assert data.status == STATUS_NONE


class _FakeEmail:
    def __init__(self, order):
        self._order = order

    async def async_fetch_recent(self, hass):
        return [self._order]


class _FakeTracking:
    def __init__(self, live=None):
        self._live = live

    async def async_fetch(self, url, token):
        return self._live


async def test_update_fires_event_on_status_change(hass):
    order = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
    )
    coord = WingDeliveryCoordinator(
        hass, None, _FakeEmail(order), _FakeTracking(), 60, 20
    )
    events = []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: events.append(e.data))

    await coord.async_refresh()
    await hass.async_block_till_done()

    assert coord.data.status == STATUS_EN_ROUTE
    assert len(events) == 1
    assert events[0]["new_status"] == STATUS_EN_ROUTE
    assert events[0]["old_status"] == STATUS_NONE
    assert events[0]["order_id"] == "A1"


async def test_update_wraps_email_error_as_update_failed(hass):
    from homeassistant.helpers.update_coordinator import UpdateFailed

    class _BoomEmail:
        async def async_fetch_recent(self, hass):
            raise OSError("imap down")

    coord = WingDeliveryCoordinator(hass, None, _BoomEmail(), _FakeTracking(), 60, 20)
    with pytest.raises(UpdateFailed):
        await coord._async_update_data()


class _CountingEmail:
    def __init__(self, order):
        self._order = order
        self.calls = 0

    async def async_fetch_recent(self, hass):
        self.calls += 1
        return [self._order]


class _CountingTracking:
    def __init__(self, live=None):
        self._live = live
        self.calls = 0

    async def async_fetch(self, url, token):
        self.calls += 1
        return self._live


async def test_adaptive_polling_speeds_up_and_throttles_email(hass, freezer):
    from datetime import timedelta

    freezer.move_to("2026-08-04T12:00:00+00:00")
    order = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
    )
    email = _CountingEmail(order)
    tracking = _CountingTracking()
    coord = WingDeliveryCoordinator(
        hass, None, email, tracking, email_interval=120, live_interval=20
    )

    # First cycle: email + tracking both fetched; active status -> fast interval.
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert email.calls == 1
    assert tracking.calls == 1
    assert coord.update_interval == timedelta(seconds=20)

    # 20s later (< email interval): tracking refreshes, email is throttled.
    freezer.move_to("2026-08-04T12:00:20+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert email.calls == 1  # not re-fetched
    assert tracking.calls == 2

    # Past the email interval: email is re-fetched.
    freezer.move_to("2026-08-04T12:02:05+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert email.calls == 2
    assert tracking.calls == 3


async def test_delivered_clears_after_grace_then_dormant(hass, freezer):
    from datetime import timedelta

    freezer.move_to("2026-08-21T12:00:00+00:00")
    order = EmailOrder(
        order_id="A1", status="ordered",
        tracking_url="u", tracking_token="t", last_update=None,
    )
    email = _CountingEmail(order)
    tracking = _CountingTracking(LiveTracking(
        status=STATUS_DELIVERED, eta_minutes=0, latitude=1.0, longitude=2.0,
        updated_at=None,
    ))
    coord = WingDeliveryCoordinator(
        hass, None, email, tracking, email_interval=120, live_interval=20
    )

    # First cycle: tracking says delivered -> show it, grace poll cadence.
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data.status == STATUS_DELIVERED
    assert tracking.calls == 1
    assert coord.update_interval == timedelta(seconds=60)

    # Within grace: still delivered, and tracking is NOT polled again.
    freezer.move_to("2026-08-21T12:02:00+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data.status == STATUS_DELIVERED
    assert tracking.calls == 1

    # After the 5-minute grace: entities clear.
    freezer.move_to("2026-08-21T12:06:00+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data.status == STATUS_NONE
    assert coord.data.order_id is None

    # Dormant: the lingering receipt neither re-polls tracking nor re-activates.
    calls_after_clear = tracking.calls
    freezer.move_to("2026-08-21T12:10:00+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data.status == STATUS_NONE
    assert tracking.calls == calls_after_clear


async def test_transient_email_error_keeps_last_state(hass, freezer):
    freezer.move_to("2026-08-21T12:00:00+00:00")
    order = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
    )

    class _FlakyEmail:
        def __init__(self):
            self.fail = False

        async def async_fetch_recent(self, hass):
            if self.fail:
                raise OSError("imap blip")
            return [order]

    email = _FlakyEmail()
    live = LiveTracking(
        status=STATUS_EN_ROUTE, eta_minutes=5, latitude=1.0, longitude=2.0,
        updated_at=None,
    )
    coord = WingDeliveryCoordinator(
        hass, None, email, _FakeTracking(live), email_interval=60, live_interval=20
    )

    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.data.status == STATUS_EN_ROUTE
    assert coord.last_update_success is True

    # A later email hiccup must keep the last state, not flap to unavailable.
    email.fail = True
    freezer.move_to("2026-08-21T12:01:00+00:00")
    await coord.async_refresh()
    await hass.async_block_till_done()
    assert coord.last_update_success is True
    assert coord.data.status == STATUS_EN_ROUTE


async def test_rejected_password_raises_auth_failed_even_with_state(hass, freezer):
    """A bad password must surface as reauth, not be hidden as a transient error."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.wing_delivery.providers.email_provider import InvalidAuth

    freezer.move_to("2026-08-21T12:00:00+00:00")
    order = EmailOrder(
        order_id="A1", status=STATUS_EN_ROUTE,
        tracking_url="u", tracking_token="t", last_update=None,
    )

    class _RevokedEmail:
        def __init__(self):
            self.revoked = False

        async def async_fetch_recent(self, hass):
            if self.revoked:
                raise InvalidAuth("AUTHENTICATIONFAILED")
            return [order]

    email = _RevokedEmail()
    coord = WingDeliveryCoordinator(
        hass, None, email, _FakeTracking(), email_interval=60, live_interval=20
    )
    await coord.async_refresh()
    assert coord.data.status == STATUS_EN_ROUTE

    email.revoked = True
    freezer.move_to("2026-08-21T12:01:00+00:00")
    with pytest.raises(ConfigEntryAuthFailed):
        await coord._async_update_data()


async def test_restart_does_not_replay_delivered_order(hass, freezer, hass_storage):
    """After a restart, the finished order's lingering receipt stays cleared."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.wing_delivery.const import DOMAIN
    from custom_components.wing_delivery.coordinator import storage_key

    freezer.move_to("2026-10-21T18:00:00+00:00")
    entry = MockConfigEntry(domain=DOMAIN, entry_id="wing1")
    entry.add_to_hass(hass)
    order = EmailOrder(
        order_id="A1", status="ordered",
        tracking_url="u", tracking_token="t", last_update=None,
    )
    delivered = LiveTracking(
        status=STATUS_DELIVERED, eta_minutes=0, latitude=1.0, longitude=2.0,
        updated_at=None,
    )

    first = WingDeliveryCoordinator(
        hass, entry, _CountingEmail(order), _CountingTracking(delivered), 120, 20
    )
    await first._async_setup()
    await first.async_refresh()
    await hass.async_block_till_done()
    assert first.data.status == STATUS_DELIVERED
    assert hass_storage[storage_key("wing1")]["data"] == {
        "delivered_order_id": "A1",
        "finished_order_ids": ["A1"],
        "zones": ["all"],
        "match_distance": 150,
    }

    # "Restart": a fresh coordinator sees the same receipt and live feed.
    events = []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: events.append(e.data))
    tracking = _CountingTracking(delivered)
    second = WingDeliveryCoordinator(
        hass, entry, _CountingEmail(order), tracking, 120, 20
    )
    await second._async_setup()
    await second.async_refresh()
    await hass.async_block_till_done()
    assert second.data.status == STATUS_NONE
    assert tracking.calls == 0
    assert events == []
