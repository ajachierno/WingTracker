"""Delivery zone filtering: matching, choosing, and reacting to zone changes."""
from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_PORT, CONF_USERNAME
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.wing_delivery.const import (
    CONF_EMAIL_INTERVAL,
    CONF_FOLDER,
    CONF_LIVE_INTERVAL,
    CONF_MATCH_DISTANCE,
    CONF_SENDER,
    CONF_ZONES,
    DOMAIN,
    EVENT_STATUS_CHANGED,
    STATUS_DELIVERED,
    STATUS_EN_ROUTE,
    STATUS_NONE,
    STATUS_ORDERED,
)
from custom_components.wing_delivery.models import EmailOrder, LiveTracking
from custom_components.wing_delivery.zones import ZoneInfo, match_zone, zone_labels

EMAIL = "custom_components.wing_delivery.EmailProvider.async_fetch_recent"
TRACK = "custom_components.wing_delivery.TrackingProvider.async_fetch"
VERIFY = "custom_components.wing_delivery.config_flow.EmailProvider.verify_login"
SELECT = "select.wing_delivery_zone"
STATUS = "sensor.wing_delivery_status"

ENTRY_DATA = {
    CONF_HOST: "imap.example.com",
    CONF_PORT: 993,
    CONF_USERNAME: "me@example.com",
    CONF_PASSWORD: "pw",
    CONF_FOLDER: "INBOX",
    CONF_SENDER: "wing.com",
    CONF_EMAIL_INTERVAL: 120,
    CONF_LIVE_INTERVAL: 20,
}
HOME = (30.0, -95.0)
CABIN = (31.0, -96.0)


def add_zone(hass, entity_id, name, point, radius=100, state="0", **extra):
    hass.states.async_set(
        entity_id,
        state,
        {
            "friendly_name": name,
            "latitude": point[0],
            "longitude": point[1],
            "radius": radius,
            **extra,
        },
    )


def make_order(order_id, point=None, token="t", age=timedelta(minutes=5)):
    return EmailOrder(
        order_id=order_id,
        status=STATUS_ORDERED,
        tracking_url=f"https://myorder.wing.com/?trackingId={order_id}",
        tracking_token=order_id if token else None,
        last_update=dt_util.utcnow() - age,
        latitude=point[0] if point else None,
        longitude=point[1] if point else None,
    )


def live(status, destination=(None, None)):
    return LiveTracking(
        status=status, eta_minutes=5, latitude=1.0, longitude=2.0, updated_at=None,
        destination_latitude=destination[0], destination_longitude=destination[1],
    )


@pytest.fixture
async def wing(hass):
    """Set up the integration against a fake mailbox and tracking service."""
    assert await async_setup_component(hass, "zone", {})
    add_zone(hass, "zone.home", "Home", HOME)
    add_zone(hass, "zone.cabin", "Cabin", CABIN)

    class Wing:
        orders: list = []
        tracking: dict = {}
        mailbox_down = False
        events: list = []
        entry = None

        async def setup(self, zones=None, **options):
            if zones is not None:
                options[CONF_ZONES] = zones
            self.entry = MockConfigEntry(
                domain=DOMAIN, data=ENTRY_DATA, options=options
            )
            self.entry.add_to_hass(hass)
            assert await hass.config_entries.async_setup(self.entry.entry_id)
            await hass.async_block_till_done()

        @property
        def coordinator(self):
            return hass.data[DOMAIN][self.entry.entry_id]

        async def refresh(self):
            self.coordinator._last_email_fetch = None
            await self.coordinator.async_refresh()
            await hass.async_block_till_done()

        async def choose(self, option):
            await hass.services.async_call(
                "select", "select_option",
                {"entity_id": SELECT, "option": option}, blocking=True,
            )
            await self.settle()

        async def settle(self):
            await hass.async_block_till_done()
            # Let the pause after a zone change pass.
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
            await hass.async_block_till_done()
            # Don't wait out the refresh debouncer's cooldown.
            await self.coordinator.async_refresh()
            await hass.async_block_till_done()

        def shown(self):
            state = hass.states.get(STATUS)
            return (
                state.state,
                state.attributes["order_id"],
                state.attributes["delivery_zone"],
            )

    fake = Wing()
    fake.orders, fake.tracking, fake.events = [], {}, []
    hass.bus.async_listen(EVENT_STATUS_CHANGED, lambda e: fake.events.append(e.data))

    async def _orders(self, hass):
        if fake.mailbox_down:
            raise OSError("mailbox down")
        return list(fake.orders)

    async def _track(self, url, token):
        return fake.tracking.get(token)

    with patch(EMAIL, _orders), patch(TRACK, _track):
        yield fake
        if fake.entry and fake.entry.state.recoverable:
            await hass.config_entries.async_unload(fake.entry.entry_id)


# --- matching ---------------------------------------------------------------


def _zone(entity_id, name, point, radius=100):
    return ZoneInfo(entity_id, name, point[0], point[1], radius)


def test_match_uses_larger_of_radius_and_distance():
    # 0.002 degrees of latitude is about 222 m.
    point = (HOME[0] + 0.002, HOME[1])
    assert match_zone([_zone("zone.home", "Home", HOME)], *point, 150) is None
    assert match_zone([_zone("zone.home", "Home", HOME)], *point, 250) is not None
    assert match_zone([_zone("zone.home", "Home", HOME, 300)], *point, 150) is not None


def test_match_picks_nearest():
    near = _zone("zone.b", "B", (HOME[0] + 0.0005, HOME[1]))
    far = _zone("zone.a", "A", (HOME[0] + 0.001, HOME[1]))
    assert match_zone([far, near], *HOME, 500) is near


def test_labels_tell_same_names_apart():
    zones = [
        _zone("zone.a", "Mom", HOME), _zone("zone.b", "Mom", CABIN),
        _zone("zone.c", "All addresses", CABIN), _zone("zone.home", "Home", HOME),
    ]
    assert zone_labels(zones, ("All addresses",)) == {
        "zone.a": "Mom (zone.a)", "zone.b": "Mom (zone.b)",
        "zone.c": "All addresses (zone.c)", "zone.home": "Home",
    }


# --- which order is tracked -------------------------------------------------


async def test_existing_setup_still_tracks_everything(hass, wing):
    wing.orders = [make_order("A1", (10.0, 10.0))]
    wing.tracking = {"A1": live(STATUS_EN_ROUTE)}
    await wing.setup()
    assert wing.shown() == (STATUS_EN_ROUTE, "A1", None)
    assert hass.states.get(SELECT).state == "All addresses"


async def test_all_reports_which_zone(hass, wing):
    wing.orders = [make_order("A1", CABIN)]
    wing.tracking = {"A1": live(STATUS_EN_ROUTE)}
    await wing.setup(["all"])
    assert wing.shown() == (STATUS_EN_ROUTE, "A1", "Cabin")
    assert wing.events[-1]["delivery_zone"] == "Cabin"


async def test_newer_order_elsewhere_does_not_hide_ours(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN), make_order("HOME1", HOME)]
    wing.tracking = {
        "CABIN1": live(STATUS_EN_ROUTE), "HOME1": live(STATUS_EN_ROUTE),
    }
    await wing.setup(["zone.home"])
    assert wing.shown() == (STATUS_EN_ROUTE, "HOME1", "Home")


async def test_other_address_is_ignored(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN)]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    assert wing.shown() == (STATUS_NONE, None, None)
    assert wing.events == []


async def test_several_zones(hass, wing):
    wing.orders = [make_order("FAR", (10.0, 10.0)), make_order("CABIN1", CABIN)]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home", "zone.cabin"])
    assert wing.shown() == (STATUS_EN_ROUTE, "CABIN1", "Cabin")
    state = hass.states.get(SELECT)
    assert state.state == "Several zones"
    assert "Several zones" in state.attributes["options"]


async def test_location_falls_back_to_tracking(hass, wing):
    wing.orders = [make_order("CABIN1"), make_order("HOME1")]
    wing.tracking = {
        "CABIN1": live(STATUS_EN_ROUTE, CABIN), "HOME1": live(STATUS_EN_ROUTE, HOME),
    }
    await wing.setup(["zone.home"])
    assert wing.shown() == (STATUS_EN_ROUTE, "HOME1", "Home")


async def test_order_without_any_location_is_ignored_with_one_warning(
    hass, wing, caplog
):
    wing.orders = [make_order("LOST1")]
    wing.tracking = {"LOST1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    assert caplog.text.count("has no delivery location") == 1


async def test_coordinates_are_never_exposed(hass, wing, caplog):
    point = (30.000123, -95.000456)
    wing.orders = [make_order("HOME1", point)]
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE, point)}
    await wing.setup(["zone.home"])
    assert wing.shown()[2] == "Home"
    exposed = " ".join(
        str(state.as_dict()) for state in hass.states.async_all()
        if "wing" in state.entity_id
    )
    for text in (exposed, str(wing.events), caplog.text):
        assert "30.000123" not in text
        assert "95.000456" not in text


# --- changing the choice ----------------------------------------------------


async def test_dropdown_changes_what_is_tracked_without_reload(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN)]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    before = wing.coordinator

    await wing.choose("Cabin")
    assert wing.entry.options[CONF_ZONES] == ["zone.cabin"]
    assert wing.coordinator is before
    assert hass.states.get(SELECT).state == "Cabin"
    assert wing.shown() == (STATUS_EN_ROUTE, "CABIN1", "Cabin")

    await wing.choose("Home")
    assert wing.shown() == (STATUS_NONE, None, None)

    await wing.choose("All addresses")
    assert wing.entry.options[CONF_ZONES] == ["all"]
    assert wing.shown() == (STATUS_EN_ROUTE, "CABIN1", "Cabin")


async def test_switching_does_not_replay_a_finished_delivery(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN, age=timedelta(hours=3))]
    wing.tracking = {"CABIN1": live(STATUS_DELIVERED)}
    await wing.setup(["zone.home"])
    await wing.choose("Cabin")
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    await wing.choose("Home")
    await wing.choose("All addresses")
    assert wing.events == []


async def test_switching_ignores_old_order_tracking_no_longer_knows(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN, age=timedelta(hours=3))]
    await wing.setup(["zone.home"])
    await wing.choose("Cabin")
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    assert wing.events == []


async def test_delivery_after_switching_is_still_announced(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN)]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    await wing.choose("Cabin")
    wing.tracking = {"CABIN1": live(STATUS_DELIVERED)}
    await wing.refresh()
    assert wing.shown() == (STATUS_DELIVERED, "CABIN1", "Cabin")
    assert [e["new_status"] for e in wing.events] == [
        STATUS_EN_ROUTE, STATUS_DELIVERED,
    ]


async def test_zone_edit_does_not_swallow_the_delivery_in_progress(hass, wing):
    wing.orders = [make_order("HOME1", HOME)]
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    wing.tracking = {"HOME1": live(STATUS_DELIVERED)}
    add_zone(hass, "zone.cabin", "Lake cabin", CABIN)
    await wing.settle()
    assert wing.shown() == (STATUS_DELIVERED, "HOME1", "Home")


# --- the zone list ----------------------------------------------------------


async def test_every_zone_is_offered_and_list_follows_zones(hass, wing):
    add_zone(hass, "zone.secret", "Quiet zone", CABIN, passive=True)
    await wing.setup()

    def options():
        return hass.states.get(SELECT).attributes["options"]

    assert options() == ["All addresses", "Home", "Cabin", "Quiet zone"]
    add_zone(hass, "zone.office", "Office", (32.0, -97.0))
    await hass.async_block_till_done()
    assert options() == ["All addresses", "Home", "Cabin", "Office", "Quiet zone"]
    add_zone(hass, "zone.office", "Work", (32.0, -97.0))
    await hass.async_block_till_done()
    assert options() == ["All addresses", "Home", "Cabin", "Quiet zone", "Work"]
    hass.states.async_remove("zone.office")
    await hass.async_block_till_done()
    assert options() == ["All addresses", "Home", "Cabin", "Quiet zone"]


async def test_people_moving_between_zones_changes_nothing(hass, wing):
    await wing.setup(["zone.home"])
    add_zone(hass, "zone.home", "Home", HOME, state="2", persons=["person.a"])
    await hass.async_block_till_done()
    assert wing.coordinator._settling is None
    assert wing.coordinator._cancel_zone_timer is None


async def test_removed_zone_never_becomes_all_and_raises_repair(hass, wing):
    issues = ir.async_get(hass)
    await wing.setup(["zone.cabin"])
    issue_id = f"zone_missing_{wing.entry.entry_id}"
    assert issues.async_get_issue(DOMAIN, issue_id) is None

    hass.states.async_remove("zone.cabin")
    wing.orders = [make_order("HOME1", HOME)]
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE)}
    await wing.settle()
    await wing.refresh()
    assert issues.async_get_issue(DOMAIN, issue_id) is not None
    assert hass.states.get(SELECT).state == "unknown"
    assert wing.shown() == (STATUS_NONE, None, None)

    await wing.choose("Home")
    assert issues.async_get_issue(DOMAIN, issue_id) is None
    assert wing.shown() == (STATUS_EN_ROUTE, "HOME1", "Home")


async def test_entities_share_one_device(hass, wing):
    await wing.setup()
    device = dr.async_get(hass).async_get_device(
        identifiers={(DOMAIN, wing.entry.entry_id)}
    )
    assert device is not None
    # Entity ids and names must not change because of the device.
    assert {
        s.entity_id: s.name for s in hass.states.async_all() if "wing" in s.entity_id
    } == {
        "sensor.wing_delivery_status": "Wing Delivery Status",
        "sensor.wing_delivery_eta": "Wing Delivery ETA",
        "binary_sensor.wing_delivery_active": "Wing Delivery Active",
        "device_tracker.wing_drone": "Wing Drone",
        "select.wing_delivery_zone": "Wing Delivery Zone",
    }


# --- forms ------------------------------------------------------------------


def _offered(result):
    selector = next(
        value for key, value in result["data_schema"].schema.items()
        if key == CONF_ZONES
    )
    return [option["value"] for option in selector.config["options"]]


async def test_setup_form_offers_zones(hass, wing):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    assert _offered(result) == ["all", "zone.home", "zone.cabin"]
    with patch(VERIFY, return_value=None):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**ENTRY_DATA, CONF_ZONES: []}
        )
        assert result["errors"] == {CONF_ZONES: "no_zone"}
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {**ENTRY_DATA, CONF_ZONES: ["zone.home"]}
        )
    assert result["type"] == "create_entry"
    assert result["options"] == {CONF_ZONES: ["zone.home"]}
    assert CONF_ZONES not in result["data"]
    await hass.async_block_till_done()
    wing.entry = result["result"]


async def test_configure_form_saves_zones_and_distance(hass, wing):
    await wing.setup(["zone.home"])
    before = wing.coordinator
    hass.states.async_remove("zone.cabin")
    add_zone(hass, "zone.office", "Office", (32.0, -97.0))
    await hass.async_block_till_done()

    result = await hass.config_entries.options.async_init(wing.entry.entry_id)
    assert _offered(result) == ["all", "zone.home", "zone.office"]
    form = {
        CONF_MATCH_DISTANCE: 300, CONF_EMAIL_INTERVAL: 120, CONF_LIVE_INTERVAL: 20,
    }
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form, CONF_ZONES: []}
    )
    assert result["errors"] == {CONF_ZONES: "no_zone"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {**form, CONF_ZONES: ["all", "zone.home"]}
    )
    assert result["type"] == "create_entry"
    assert wing.entry.options[CONF_ZONES] == ["all"]
    await hass.async_block_till_done()
    assert wing.coordinator.match_distance == 300
    assert wing.coordinator is before  # same intervals: applied without a reload


async def test_other_option_and_password_changes_still_reload(hass, wing):
    await wing.setup(["zone.home"])
    before = wing.coordinator
    hass.config_entries.async_update_entry(
        wing.entry, options={**wing.entry.options, CONF_EMAIL_INTERVAL: 300}
    )
    await hass.async_block_till_done()
    assert wing.coordinator is not before

    before = wing.coordinator
    hass.config_entries.async_update_entry(
        wing.entry, data={**wing.entry.data, CONF_PASSWORD: "new"}
    )
    await hass.async_block_till_done()
    assert wing.coordinator is not before


# --- never replaying, never losing a delivery -------------------------------


async def _configure(hass, wing, zones, email_interval=120):
    result = await hass.config_entries.options.async_init(wing.entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_ZONES: zones, CONF_MATCH_DISTANCE: 150,
            CONF_EMAIL_INTERVAL: email_interval, CONF_LIVE_INTERVAL: 20,
        },
    )
    await wing.settle()


@pytest.mark.parametrize("email_interval", [120, 300])
async def test_configure_does_not_replay(hass, wing, email_interval):
    """300 changes an interval too, which reloads the integration."""
    wing.orders = [make_order("CABIN1", CABIN, age=timedelta(hours=3))]
    wing.tracking = {"CABIN1": live(STATUS_DELIVERED)}
    await wing.setup(["zone.home"])
    await _configure(hass, wing, ["zone.cabin"], email_interval)
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    assert wing.events == []


async def test_earlier_finished_order_stays_finished(hass, wing):
    """Finish one order at each address, then switch with tracking down."""
    wing.orders = [make_order("HOME1", HOME)]
    wing.tracking = {"HOME1": live(STATUS_DELIVERED)}
    await wing.setup()
    wing.orders.insert(0, make_order("CABIN1", CABIN))
    wing.tracking["CABIN1"] = live(STATUS_DELIVERED)
    await wing.refresh()
    assert wing.shown()[:2] == (STATUS_DELIVERED, "CABIN1")
    wing.events.clear()

    wing.tracking = {}
    await wing.choose("Home")
    assert await hass.config_entries.async_reload(wing.entry.entry_id)
    await hass.async_block_till_done()
    wing.tracking = {"HOME1": live(STATUS_DELIVERED), "CABIN1": live(STATUS_DELIVERED)}
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    assert STATUS_DELIVERED not in [e["new_status"] for e in wing.events]


async def test_upgrade_from_older_version_keeps_finished_order(
    hass, wing, hass_storage
):
    wing.orders = [make_order("HOME1", HOME)]
    wing.tracking = {"HOME1": live(STATUS_DELIVERED)}
    entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, entry_id="old")
    hass_storage["wing_delivery.old"] = {
        "version": 1, "minor_version": 1, "key": "wing_delivery.old",
        "data": {"delivered_order_id": "HOME1"},
    }
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup("old")
    await hass.async_block_till_done()
    wing.entry = entry
    assert wing.shown() == (STATUS_NONE, None, None)
    assert wing.events == []


async def test_yaml_zone_reload_during_delivery_is_invisible(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN)]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.cabin"])
    wing.events.clear()

    hass.states.async_remove("zone.cabin")
    await hass.async_block_till_done()
    await wing.refresh()  # a regular update lands while the zone is missing
    add_zone(hass, "zone.cabin", "Cabin", CABIN)
    await wing.settle()
    assert wing.shown() == (STATUS_EN_ROUTE, "CABIN1", "Cabin")
    assert wing.events == []

    wing.tracking = {"CABIN1": live(STATUS_DELIVERED)}
    await wing.refresh()
    assert [e["new_status"] for e in wing.events] == [STATUS_DELIVERED]


async def test_missed_location_answer_after_switch_does_not_replay(hass, wing):
    wing.orders = [make_order("CABIN1", age=timedelta(hours=3))]
    await wing.setup(["zone.home"])
    await wing.choose("Cabin")  # tracking isn't answering
    wing.tracking = {"CABIN1": live(STATUS_DELIVERED, CABIN)}
    await wing.refresh()
    assert wing.shown() == (STATUS_NONE, None, None)
    assert wing.events == []


async def test_delivery_counts_when_tracking_was_down_after_switch(hass, wing):
    wing.orders = [make_order("CABIN1", CABIN)]
    await wing.setup(["zone.home"])
    await wing.choose("Cabin")
    assert wing.shown() == (STATUS_ORDERED, "CABIN1", "Cabin")
    wing.tracking = {"CABIN1": live(STATUS_DELIVERED)}
    await wing.refresh()
    assert wing.shown() == (STATUS_DELIVERED, "CABIN1", "Cabin")


async def test_switch_applies_while_mailbox_is_down(hass, wing):
    wing.orders = [make_order("HOME1", HOME)]
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    wing.mailbox_down = True
    wing.coordinator._last_email_fetch = None
    await wing.choose("Cabin")
    assert wing.shown() == (STATUS_NONE, None, None)


async def test_location_that_arrives_late_is_used(hass, wing):
    wing.orders = [make_order("HOME1")]
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE)}
    await wing.setup(["zone.home"])
    assert wing.shown() == (STATUS_NONE, None, None)
    wing.tracking = {"HOME1": live(STATUS_EN_ROUTE, HOME)}
    await wing.refresh()
    assert wing.shown() == (STATUS_EN_ROUTE, "HOME1", "Home")


async def test_all_names_the_zone_from_tracking(hass, wing):
    wing.orders = [make_order("CABIN1")]
    wing.tracking = {"CABIN1": live(STATUS_EN_ROUTE, CABIN)}
    await wing.setup()
    assert wing.shown() == (STATUS_EN_ROUTE, "CABIN1", "Cabin")
    assert wing.events[0]["delivery_zone"] == "Cabin"
