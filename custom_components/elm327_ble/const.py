"""Constants for OBD-II over Bluetooth LE."""

DOMAIN = "elm327_ble"
CONF_PROFILE = "profile"

# Parked: how often to check the dongle (connect, read voltage, hang up)
CHECK_MINUTES = 2
# Engine running: seconds between readings (each its own short connection)
QUERY_EVERY = 60
# Hang up whatever happens after this long (seconds)
SESSION_TIMEOUT = 60
# hass.data key: set of dongle addresses that want the Bluetooth radio first
# (a session running or a retry pending); leagend_ble waits while it's set
PRIORITY_KEY = "ble_priority_devices"
# Don't start a check on an advertisement more often than this (seconds)
ADVERT_DEBOUNCE = 30
# A check started by an advertisement that fails (first faint packets as the
# car arrives, proxy busy connecting to something else) is retried this many
# times, this many seconds apart. Home Assistant only passes on advertisements
# whose content changed, so the dongle's repeats don't trigger another check.
ADVERT_RETRIES = 8
ADVERT_RETRY_SECONDS = 10
