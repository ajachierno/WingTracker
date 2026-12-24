"""Orders that fly on more than one drone."""
from datetime import datetime, timedelta, timezone

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.wing_delivery.const import (
    DOMAIN,
    EVENT_STATUS_CHANGED,
    STATUS_DELIVERED,
    STATUS_EN_ROUTE,
    STATUS_NONE,
    STATUS_PREPARING,
)
from custom_components.wing_delivery.coordinator import (
    WingDeliveryCoordinator,
    storage_key,
)
from custom_components.wing_delivery.drones import DroneFollower
from custom_components.wing_delivery.models import (
    EmailOrder,
    LiveTracking,
    PackageTracking,
)
from custom_components.wing_delivery.providers.email_provider import parse_email
from custom_components.wing_delivery.providers.tracking_provider import parse_tracking

START = datetime(2026, 8, 4, 23, 0, tzinfo=timezone.utc)
FLYING, LANDED, WAITING = STATUS_EN_ROUTE, STATUS_DELIVERED, STATUS_PREPARING


def answer(**packages):
    """Tracking answer from name=(status, eta minutes after START)."""
    parsed = [
        PackageTracking(
            name, status, eta, START + timedelta(minutes=eta), float(eta), -95.0
        )
        for name, (status, eta) in packages.items()
    ]
    first = parsed[0]
    return LiveTracking(
        first.status, first.eta_minutes, first.latitude, first.longitude, None,
        packages=parsed,
    )


def at(seconds):
    return START + timedelta(seconds=seconds)


# --- which drone to follow -------------------------------------------------


def test_follows_first_then_second_after_30_seconds():
    f = DroneFollower()
    live = f.follow("A1", answer(b=(WAITING, 12), a=(FLYING, 3)), at(0))
    assert (live.package_id, live.drone, live.drones) == ("a", 1, 2)

    landed = answer(b=(FLYING, 12), a=(LANDED, 3))
    live = f.follow("A1", landed, at(180))
    assert (live.package_id, live.status, live.more_to_come) == ("a", LANDED, True)
    assert live.eta_minutes is None
    live = f.follow("A1", landed, at(209))
    assert (live.package_id, live.drone) == ("a", 1)
    live = f.follow("A1", landed, at(210))
    assert (live.package_id, live.status, live.drone) == ("b", FLYING, 2)
    assert live.eta_minutes == 12

    live = f.follow("A1", answer(b=(LANDED, 12), a=(LANDED, 3)), at(720))
    assert (live.package_id, live.drone, live.more_to_come) == ("b", 2, False)


def test_does_not_hop_between_two_airborne_drones():
    f = DroneFollower()
    f.follow("A1", answer(a=(FLYING, 5), b=(FLYING, 6)), at(0))
    live = f.follow("A1", answer(a=(FLYING, 7), b=(FLYING, 6)), at(20))
    assert live.package_id == "a"


def test_other_drone_landing_first_is_shown_right_away():
    f = DroneFollower()
    f.follow("A1", answer(a=(FLYING, 5), b=(FLYING, 6)), at(0))
    live = f.follow("A1", answer(a=(FLYING, 9), b=(LANDED, 6)), at(20))
    assert (live.package_id, live.drone, live.more_to_come) == ("b", 1, True)
    live = f.follow("A1", answer(a=(FLYING, 9), b=(LANDED, 6)), at(50))
    assert (live.package_id, live.drone) == ("a", 2)


def test_second_landing_during_the_hold_still_gets_its_turn():
    f = DroneFollower()
    f.follow("A1", answer(a=(FLYING, 1), b=(FLYING, 2)), at(0))
    f.follow("A1", answer(a=(LANDED, 1), b=(FLYING, 2)), at(20))
    both = answer(a=(LANDED, 1), b=(LANDED, 2))
    assert f.follow("A1", both, at(40)).package_id == "a"
    live = f.follow("A1", both, at(50))
    assert (live.package_id, live.drone, live.more_to_come) == ("b", 2, False)


def test_first_seen_partway_through_skips_the_earlier_drone():
    live = DroneFollower().follow("A1", answer(a=(LANDED, 1), b=(FLYING, 9)), at(0))
    assert (live.package_id, live.drone, live.drones) == ("b", 2, 2)


def test_dropped_second_package_ends_the_order():
    f = DroneFollower()
    f.follow("A1", answer(a=(FLYING, 1), b=(WAITING, 9)), at(0))
    f.follow("A1", answer(a=(LANDED, 1), b=(WAITING, 9)), at(20))
    live = f.follow("A1", answer(a=(LANDED, 1)), at(40))
    assert (live.status, live.more_to_come) == (LANDED, False)


# --- parsing ---------------------------------------------------------------


def _payload(second_state="IN_TRANSIT"):
    return {
        "order": {
            "orderState": "PACKAGES_PENDING_LOAD",
            "packages": [
                {"packageState": "IN_TRANSIT", "packageId": "9999001"},
                {"packageState": second_state, "packageId": "9999002"},
            ],
        },
        # Metrics come in a different order than the packages.
        "packageMetrics": {
            "9999002": {
                "estimatedPackageDeliveryTime": "2026-08-04T23:14:00Z",
                "aircraftTelemetry": {
                    "aircraftLocation": {"latitude": 30.2, "longitude": -95.2}
                },
            },
            "9999001": {"estimatedPackageDeliveryTime": "2026-08-04T23:05:00Z"},
        },
    }


def test_parse_tracking_keeps_packages_apart(freezer):
    freezer.move_to(START)
    first, second = parse_tracking(_payload()).packages
    assert (first.package_id, first.eta_minutes, first.latitude) == ("9999001", 5, None)
    assert (second.package_id, second.eta_minutes, second.latitude) == (
        "9999002", 14, 30.2,
    )


def test_parse_tracking_leaves_out_a_cancelled_package():
    packages = parse_tracking(_payload("CANCELLED")).packages
    assert [p.package_id for p in packages] == ["9999001"]


def test_receipt_items_are_grouped_by_package():
    raw = (
        "Subject: Wing Order Receipt #TESTORD123ABC\r\n"
        "Content-Type: text/plain\r\n\r\n"
        "Thank you for ordering\r\n"
        "PKGID #9999001\r\n\r\nCookies\r\n\r\n$1.00\r\n"
        "PKGID #9999002\r\n\r\nLasagna\r\n\r\n$2.00\r\n"
        "PKGID #9999002\r\n\r\nMilk\r\n\r\n$3.00\r\n"
    ).encode()
    order = parse_email(raw)
    assert order.items == ["Cookies", "Lasagna", "Milk"]
    assert order.package_items == {
        "9999001": ["Cookies"],
        "9999002": ["Lasagna", "Milk"],
    }


# --- through the coordinator -----------------------------------------------


class _Email:
    async def async_fetch_recent(self, hass):
        return [
            EmailOrder(
                "A1", "ordered", "u", "t", None, ["Cookies", "Lasagna"],
                package_items={"a": ["Cookies"], "b": ["Lasagna"]},
            )
        ]


class _Tracking:
    live = None
    calls = 0

    async def async_fetch(self, url, token):
        self.calls += 1
        return self.live


def _entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_HOST: "h", CONF_PORT: 993, CONF_USERNAME: "u", CONF_PASSWORD: "p",
        },
    )
    entry.add_to_hass(hass)
    return entry


async def _tick(hass, freezer, coord, tracking, seconds, live):
    freezer.move_to(at(seconds))
    tracking.live = live
    await coord.async_refresh()
    await hass.async_block_till_done()
    return coord.data


async def test_two_drone_delivery_end_to_end(hass, freezer, hass_storage):
    entry = _entry(hass)
    tracking = _Tracking()
    coord = WingDeliveryCoordinator(hass, entry, _Email(), tracking, 120, 20)
    await coord._async_setup()
    events = []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: events.append(e.data))
    first = answer(a=(LANDED, 3), b=(FLYING, 12))

    data = await _tick(hass, freezer, coord, tracking, 0, answer(a=(FLYING, 3), b=(WAITING, 12)))
    assert (data.status, data.items, data.drone, data.drones) == (FLYING, ["Cookies"], 1, 2)

    data = await _tick(hass, freezer, coord, tracking, 180, first)
    assert (data.status, data.items, data.more_to_come) == (LANDED, ["Cookies"], True)
    # Checks again exactly when the 30 seconds are up.
    assert coord.update_interval == timedelta(seconds=30)
    stored = hass_storage[storage_key(entry.entry_id)]["data"]
    assert stored["finished_order_ids"] == []
    assert stored["partial_order"] == {"order_id": "A1", "delivered": ["a"]}

    # A missed tracking answer neither ends the order nor starts the clear timer.
    data = await _tick(hass, freezer, coord, tracking, 200, None)
    assert (data.status, data.more_to_come) == (LANDED, True)

    data = await _tick(hass, freezer, coord, tracking, 210, first)
    assert (data.status, data.items, data.drone) == (FLYING, ["Lasagna"], 2)
    assert data.eta_minutes == 12
    assert coord.update_interval == timedelta(seconds=20)

    done = answer(a=(LANDED, 3), b=(LANDED, 12))
    data = await _tick(hass, freezer, coord, tracking, 720, done)
    assert (data.status, data.drone, data.more_to_come) == (LANDED, 2, False)
    stored = hass_storage[storage_key(entry.entry_id)]["data"]
    assert stored["finished_order_ids"] == ["A1"]
    assert "partial_order" not in stored

    data = await _tick(hass, freezer, coord, tracking, 720 + 301, done)
    assert data.status == STATUS_NONE
    assert [(e["new_status"], e["drone"]) for e in events] == [
        (FLYING, 1), (LANDED, 1), (FLYING, 2), (LANDED, 2), (STATUS_NONE, None),
    ]


async def test_drones_landing_together_are_both_announced(hass, freezer):
    tracking = _Tracking()
    coord = WingDeliveryCoordinator(hass, None, _Email(), tracking, 120, 20)
    events = []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: events.append(e.data))
    await _tick(hass, freezer, coord, tracking, 0, answer(a=(FLYING, 1), b=(FLYING, 1)))
    both = answer(a=(LANDED, 1), b=(LANDED, 1))
    await _tick(hass, freezer, coord, tracking, 60, both)
    data = await _tick(hass, freezer, coord, tracking, 90, both)
    assert (data.drone, data.items) == (2, ["Lasagna"])
    assert [(e["new_status"], e["drone"]) for e in events] == [
        (FLYING, 1), (LANDED, 1), (LANDED, 2),
    ]


async def test_restart_between_drones_does_not_replay_the_first(hass, freezer):
    entry = _entry(hass)
    tracking = _Tracking()
    coord = WingDeliveryCoordinator(hass, entry, _Email(), tracking, 120, 20)
    await coord._async_setup()
    await _tick(hass, freezer, coord, tracking, 0, answer(a=(FLYING, 3), b=(WAITING, 12)))
    await _tick(hass, freezer, coord, tracking, 180, answer(a=(LANDED, 3), b=(FLYING, 12)))

    events = []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: events.append(e.data))
    again = WingDeliveryCoordinator(hass, entry, _Email(), tracking, 120, 20)
    await again._async_setup()
    # The second drone landed while Home Assistant was down.
    data = await _tick(hass, freezer, again, tracking, 720, answer(a=(LANDED, 3), b=(LANDED, 12)))
    assert (data.status, data.drone, data.items) == (LANDED, 2, ["Lasagna"])
    assert len(events) == 1


async def test_changing_zones_mid_order_keeps_the_second_drone(hass, freezer):
    entry = _entry(hass)
    tracking = _Tracking()
    coord = WingDeliveryCoordinator(hass, entry, _Email(), tracking, 120, 20)
    await coord._async_setup()
    await _tick(hass, freezer, coord, tracking, 0, answer(a=(FLYING, 3), b=(WAITING, 12)))
    first = answer(a=(LANDED, 3), b=(FLYING, 12))
    await _tick(hass, freezer, coord, tracking, 180, first)

    coord.zones = ["zone.nowhere"]
    coord._async_filter_changed()
    data = await _tick(hass, freezer, coord, tracking, 185, first)
    assert data.status == STATUS_NONE
    coord.zones = ["all"]
    coord._async_filter_changed()
    data = await _tick(hass, freezer, coord, tracking, 190, first)
    assert (data.status, data.drone) == (FLYING, 2)
