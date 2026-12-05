"""Extract only restart evidence from Supervisor's operational logs."""

from datetime import datetime, timedelta, timezone
import re

WINDOW = timedelta(minutes=20)
ANSI_COLOR = re.compile(r"\x1b\[[0-9;]*m")
LOG_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?(?:[+-]\d\d:\d\d|Z))"
    r"\s+\w+ \([^)]*\) \[([a-z_.]+)\] (.*)$"
)
CORE = "supervisor.homeassistant.core"
DOCKER = "supervisor.docker.manager"
SECURITY = "supervisor.api.middleware.security"
VERSION = r"[0-9]{4}\.[0-9]{1,2}\.[0-9]{1,2}"
UPDATE = re.compile(rf"Updating Home Assistant to version ({VERSION})")
WATCHDOG_EXIT = re.compile(r"Watchdog found Home Assistant exited with code -?\d+, restarting\.\.\.")


def iso_time(value):
    """Read an ISO timestamp with an explicit timezone."""
    try:
        time = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return time if time.tzinfo is not None else None


def classify(log, started, host_boot, version, request, previous_start=None, ready_at=None, shutdown_at=None):
    """Correlate the current boot with the immediately preceding lifecycle."""
    earliest = max(started - WINDOW, previous_start or started - WINDOW)
    entries = []
    for line in ANSI_COLOR.sub("", log).splitlines():
        match = LOG_LINE.fullmatch(line)
        if not match:
            continue
        time = iso_time(match[1])
        if time is not None and earliest < time <= started:
            entries.append((time, match[2], match[3]))
    entries.sort()
    for time, logger, message in entries:
        if logger == CORE and message == "Detect a running Home Assistant instance":
            earliest = time
    entries = [row for row in entries if row[0] > earliest]

    if shutdown_at and not earliest < shutdown_at <= started:
        shutdown_at = None

    def report(cause, detail, time=None):
        restart_at = shutdown_at or time
        return {
            "started_at": started.isoformat(),
            "ready_at": (ready_at or started).isoformat(),
            "restart_at": restart_at.isoformat() if restart_at else None,
            "cause": cause,
            "reason": detail,
        }

    if host_boot and earliest < host_boot <= started:
        recent_os_update = any(
            logger == "supervisor.os.manager" and message == "Rebooting into new boot slot now"
            and time <= host_boot for time, logger, message in entries
        )
        if recent_os_update:
            return report("os_update", "Home Assistant OS rebooted into a new update slot.", host_boot)
        return report("host_boot", "The Home Assistant host booted. The reason for the host boot is unknown.", host_boot)

    requested_at = iso_time(request.get("requested_at")) if request else None

    def matches_request(time):
        return requested_at and earliest < requested_at <= time <= requested_at + timedelta(minutes=3)

    for time, logger, message in reversed(entries):
        if logger == CORE and (
            WATCHDOG_EXIT.fullmatch(message)
            or message == "Watchdog found Home Assistant unhealthy, restarting..."
        ):
            return report("watchdog", "Supervisor's watchdog restarted Core after it stopped or became unhealthy.", time)
        if logger == CORE and (update := UPDATE.fullmatch(message)) and update[1] == version:
            return report("core_update", f"Home Assistant Core updated to {version}.", time)
        if logger == SECURITY and message.startswith(("/core/restart access from ", "/homeassistant/restart access from ")):
            if request and request.get("supervisor_caller") == message.rsplit(" access from ", 1)[-1] and matches_request(time):
                return report("planned", request["reason"], time)
            return report("requested", "A restart command was issued. No reason was recorded.", time)
        if logger == DOCKER and message == "Restarting homeassistant":
            if request and not request.get("supervisor_caller") and matches_request(time):
                other_command = any(
                    entry_logger == SECURITY and "restart access from " in entry_message
                    and requested_at <= entry_time <= time
                    for entry_time, entry_logger, entry_message in entries
                )
                if not other_command:
                    return report("planned", request["reason"], time)
            # The Docker restart can follow an API, update or watchdog message.
            # Inspect earlier evidence before using this timestamp alone.

    for time, logger, message in reversed(entries):
        if logger == DOCKER and message == "Restarting homeassistant":
            return report("unknown", "Cause unknown.", time)
    return report("unknown", "Cause unknown.")


def host_boot_time(microseconds):
    """Convert Supervisor's host boot timestamp, when available."""
    try:
        return datetime.fromtimestamp(microseconds / 1_000_000, timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
