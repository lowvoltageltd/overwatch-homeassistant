"""Constants for the Overwatch NVR integration."""

DOMAIN = "overwatch"

CONF_STREAM = "stream"
STREAM_MAIN = "main"
STREAM_SUB = "sub"

# Which route live video takes: Overwatch's own WebRTC (it answers the app's
# offer: no HLS fallback), or Home Assistant's (HLS plus its go2rtc WebRTC over
# Overwatch's RTSP restream). Automatic picks Overwatch's only when it can work
# away from home (Overwatch has a WebRTC router port).
CONF_LIVE_ROUTE = "live_route"
ROUTE_AUTO = "auto"
ROUTE_OVERWATCH = "overwatch"
ROUTE_HA = "home_assistant"

# Who may open Overwatch in the sidebar (the panel signs in as the account
# picked in Overwatch's Settings → Home Assistant).
CONF_PANEL_ACCESS = "panel_access"
ACCESS_EVERYONE = "everyone"
ACCESS_ADMINS = "admins"

# The websocket command the panel calls for a one-time sign-in ticket.
PANEL_TICKET_WS = "overwatch/panel_ticket"

# How often the camera list is refreshed (new, renamed and removed cameras).
SCAN_INTERVAL_SECONDS = 60

# Who gets Overwatch's notifications: notify services (mobile_app_pixel).
# Overwatch decides what notifies; Home Assistant decides who hears about it.
CONF_NOTIFY_TARGETS = "notify_targets"

# Fired on Home Assistant's event bus for every notification, for automations.
EVENT_NOTIFICATION = "overwatch_notification"

# What a camera's event entity can report: a detection's class, or a health change.
EVENT_TYPES = ["person", "vehicle", "animal", "doorbell", "package", "face", "motion", "offline", "online", "fault"]


def signal_notification(entry_id: str) -> str:
    """The dispatcher signal an entry's notifications go out on (to its event entities)."""
    return f"{DOMAIN}_notification_{entry_id}"
