"""Eaton local BMS constants."""
DOMAIN = "eaton_bms"
CONF_PIN = "bms_pin"
CONF_FINGERPRINT = "certificate_sha256"
CONF_HOME_MODE = "home_mode"
CONF_NIGHT_MODE = "night_mode"
CONF_CUSTOM_MODE = "custom_mode"
CONF_PARTITION_POLL_INTERVAL = "partition_poll_interval"
DEFAULT_PARTITION_POLL_INTERVAL = 0
MIN_PARTITION_POLL_INTERVAL = 3
MAX_PARTITION_POLL_INTERVAL = 300
DEFAULT_PORT = 4433
CONF_ZONE_TYPES = "zone_types"
ZONE_TYPES = ("fire", "motion", "door", "window", "opening", "perimeter", "technical", "hua")
PART_MODES = ("partset-b", "partset-c", "partset-d", "partset")


def custom_mode(options):
    """Keep legacy Home/Night mappings and choose an unused Custom default."""
    if CONF_CUSTOM_MODE in options:
        return options[CONF_CUSTOM_MODE]
    used = {options.get(CONF_HOME_MODE, "partset-b"), options.get(CONF_NIGHT_MODE, "partset-c")}
    return next(mode for mode in ("partset-d", *PART_MODES) if mode not in used)
