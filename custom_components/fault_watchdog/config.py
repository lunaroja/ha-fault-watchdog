"""Validate the public rule format before starting any probes or recovery."""
import voluptuous as vol

DOMAIN = "fault_watchdog"

seconds = vol.All(int, vol.Range(min=0, max=604800))
positive = vol.All(int, vol.Range(min=1, max=604800))
identifier = vol.All(str, vol.Match(r"^[a-z][a-z0-9_]{0,63}$"))
action_name = vol.All(str, vol.Match(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$"))


def action_schema(default_timeout):
    return {
        vol.Required("action"): action_name,
        vol.Optional("data", default=dict): dict,
        vol.Optional("timeout_seconds", default=default_timeout): vol.All(
            int, vol.Range(min=1, max=300)
        ),
    }


probe = vol.Schema(action_schema(10))
recovery = vol.Schema({
    **action_schema(30),
    vol.Required("scope"): identifier,
    vol.Required("verify"): str,
    vol.Optional("enabled", default=False): bool,
    vol.Optional("when", default="{{ true }}"): str,
    vol.Optional("max_attempts", default=1): vol.All(int, vol.Range(min=1, max=10)),
    vol.Optional("retry_seconds", default=300): positive,
    vol.Optional("verify_delay_seconds", default=60): positive,
    vol.Optional("startup_window_seconds"): positive,
})

rule = vol.Schema({
    vol.Required("title"): vol.All(str, vol.Length(min=1, max=120)),
    vol.Required("fault"): str,
    vol.Optional("variables", default=dict): dict,
    vol.Optional("interval_seconds", default=30): vol.All(int, vol.Range(min=5, max=86400)),
    vol.Optional("fault_seconds", default=0): seconds,
    vol.Optional("healthy_seconds", default=0): seconds,
    vol.Optional("probe"): probe,
    vol.Optional("recovery"): recovery,
    vol.Optional("notification"): {
        vol.Required("message"): vol.All(str, vol.Length(min=1, max=500)),
        vol.Optional("recovery_message"): vol.All(str, vol.Length(min=1, max=500)),
        vol.Optional("repeat_seconds"): positive,
    },
})

job = vol.Schema({
    **action_schema(30),
    vol.Required("interval_seconds"): vol.All(int, vol.Range(min=5, max=86400)),
    vol.Optional("start_delay_seconds", default=0): seconds,
    vol.Optional("adaptive_delay", default=False): bool,
    vol.Optional("when", default="{{ true }}"): str,
})

delivery_route = vol.All(str, vol.Match(
    r"^(notify\.[a-z][a-z0-9_]*|persistent_notification\.(create|dismiss))\Z"
))

CONFIG_SCHEMA = vol.Schema({
    vol.Optional(DOMAIN): {
        vol.Optional("startup_grace_seconds", default=60): seconds,
        vol.Optional("rules", default=dict): {identifier: rule},
        vol.Optional("jobs", default=dict): {identifier: job},
        vol.Optional("routes", default=dict): {identifier: delivery_route},
        vol.Optional("restart_audit", default=False): bool,
    },
}, extra=vol.ALLOW_EXTRA)
