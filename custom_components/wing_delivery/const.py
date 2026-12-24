"""Constants for the Wing Delivery integration."""
from homeassistant.const import Platform

DOMAIN = "wing_delivery"

# Config keys (host/port/username/password reuse homeassistant.const in config_flow)
CONF_FOLDER = "folder"
CONF_SENDER = "sender"
CONF_SCAN_INTERVAL = "scan_interval"  # legacy single interval (read for back-compat)
CONF_EMAIL_INTERVAL = "email_scan_interval"
CONF_LIVE_INTERVAL = "live_scan_interval"

# Which deliveries to track: zone entity ids, or [ZONES_ALL].
CONF_ZONES = "delivery_zones"
CONF_MATCH_DISTANCE = "match_distance"
ZONES_ALL = "all"
ALL_LABEL = "All addresses"
SEVERAL_LABEL = "Several zones"
# How far (metres) a drop-off point may be from a zone's center and still count
# as that zone. A zone with a larger radius uses its own radius.
DEFAULT_MATCH_DISTANCE = 150

DEFAULT_PORT = 993
DEFAULT_FOLDER = "INBOX"
# Substring matched against the From header. Wing order receipts are sent from
# noreply@wing.google.com (marketing mail comes from wing-noreply@google.com and
# is excluded by this filter). Editable in the UI.
DEFAULT_SENDER = "wing.google.com"
# How often to check the mailbox for new/updated orders.
DEFAULT_EMAIL_INTERVAL = 120  # seconds
# How often to refresh live tracking (ETA + drone position) while a delivery is
# active. Lower = smoother map, but the tracking endpoint is hit more often.
DEFAULT_LIVE_INTERVAL = 20  # seconds

STATUS_NONE = "none"
STATUS_ORDERED = "ordered"
STATUS_PREPARING = "preparing"
STATUS_EN_ROUTE = "en_route"
STATUS_ARRIVING = "arriving"
STATUS_DELIVERED = "delivered"

ACTIVE_STATUSES = frozenset(
    {STATUS_ORDERED, STATUS_PREPARING, STATUS_EN_ROUTE, STATUS_ARRIVING}
)

EVENT_STATUS_CHANGED = "wing_delivery_status_changed"

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.DEVICE_TRACKER,
    Platform.SELECT,
]
