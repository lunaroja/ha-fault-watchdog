"""Watch configured fault evidence and expose durable notification work."""
import asyncio
from dataclasses import asdict, replace
from datetime import timedelta
import logging
from pathlib import Path
from time import monotonic, time

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.template import Template
import voluptuous as vol

from . import storage
from .config import CONFIG_SCHEMA, DOMAIN, identifier
from .model import Incident, Observation, notice_kind, transition
from .restart_audit import async_setup_restart_audit

_LOGGER = logging.getLogger(__name__)


class Watcher:
    def __init__(self, hass, config, path, incidents):
        self.hass = hass
        self.rules = config["rules"]
        self.grace = config["startup_grace_seconds"]
        self.jobs = config.get("jobs", {})
        self.routes = config.get("routes", {})
        self.job_status = {key: {"outcome": "waiting"} for key in self.jobs}
        self.job_due = {}
        self.job_running = {}
        self.job_guards = {key: Template(job["when"], hass) for key, job in self.jobs.items()}
        for guard in self.job_guards.values():
            guard.ensure_valid()
        self.path = path
        self.incidents = incidents
        self.started_at = None
        self.boot_attempts = set()
        self.observations = {key: Observation() for key in self.rules}
        self.due = dict.fromkeys(self.rules, 0)
        self.templates = {}
        self.running = {}
        self.scopes = set()
        self.write_lock = asyncio.Lock()
        self.writing_failed = False
        for key, rule in self.rules.items():
            self.templates[key] = {"fault": Template(rule["fault"], hass)}
            if recovery := rule.get("recovery"):
                self.templates[key].update(
                    when=Template(recovery["when"], hass),
                    verify=Template(recovery["verify"], hass),
                )
            for template in self.templates[key].values():
                template.ensure_valid()

    async def record(self, key, incident):
        async with self.write_lock:
            current = self.incidents.get(key)
            if current is not None and current.id == incident.id:
                incident = replace(
                    incident, last_notice=current.last_notice,
                    recovery_notice_sent=current.recovery_notice_sent,
                )
            await self._record_locked(key, incident)

    async def _record_locked(self, key, incident):
        if self.writing_failed:
            raise HomeAssistantError("Watcher journal is unavailable")
        updated = {**self.incidents, key: incident}
        try:
            await self.hass.async_add_executor_job(
                storage.save, self.path,
                {"version": 1, "incidents": {k: asdict(v) for k, v in updated.items()}},
            )
        except Exception:
            self.writing_failed = True
            raise HomeAssistantError("Watcher journal write failed") from None
        self.incidents = updated

    async def call(self, config, *, response=False):
        domain, service = config["action"].split(".")
        if domain == DOMAIN:
            raise HomeAssistantError("Watcher actions cannot call the watcher")
        service_call = self.hass.services.async_call(
            domain, service, config["data"], blocking=True, return_response=response
        )
        return await asyncio.wait_for(service_call, config["timeout_seconds"])

    def render(self, key, name, values):
        answer = self.templates[key][name].async_render(values)
        return answer if isinstance(answer, bool) else None

    @callback
    def tick(self, _now=None):
        if self.started_at is None:
            return
        now = monotonic()
        for key in self.jobs:
            if now >= self.job_due[key] and key not in self.job_running:
                self.job_running[key] = self.hass.async_create_background_task(
                    self.run_job(key), f"Watcher job: {key}", eager_start=False
                )
        if now - self.started_at < self.grace:
            return
        for key, rule in self.rules.items():
            now = monotonic()
            if now >= self.due[key] and key not in self.running:
                self.due[key] = now + rule["interval_seconds"]
                self.running[key] = self.hass.async_create_background_task(
                    self.evaluate(key), f"Watcher: {key}", eager_start=False
                )

    async def run_job(self, key):
        """Run a configured lifecycle callback without overlapping the same job."""
        config = self.jobs[key]
        delay = config["interval_seconds"]
        outcome = "ok"
        started_at = monotonic()
        try:
            if self.job_guards[key].async_render() is not True:
                outcome = "skipped"
                return
            reply = await self.call(config, response=config["adaptive_delay"])
            if config["adaptive_delay"]:
                seconds = reply.get("next_check_seconds") if isinstance(reply, dict) else None
                if type(seconds) is not int or not 5 <= seconds <= 86400:
                    raise HomeAssistantError("Invalid next check delay")
                delay = seconds
        except Exception:
            outcome = "error"
            _LOGGER.warning("Watcher job %s could not complete its check", key)
        finally:
            anchor = monotonic() if config["adaptive_delay"] else started_at
            self.job_due[key] = anchor + delay
            self.job_status[key] = {
                "outcome": outcome, "checked_at": time(), "next_check_seconds": delay,
            }
            self.job_running.pop(key, None)

    async def evaluate(self, key):
        rule = self.rules[key]
        observed = self.observations[key]
        try:
            values = {**rule["variables"], "probe": None}
            if probe := rule.get("probe"):
                values["probe"] = await self.call(probe, response=True)
            verdict = self.render(key, "fault", values)
            recovery = rule.get("recovery")
            active = self.incidents.get(key)
            if active and active.attempts and active.cleared_at is None and verdict is False:
                # A changed fault predicate (e.g. entry left setup_error) does not
                # prove that the underlying sensors have come back.
                if (recovery is None
                        or time() - active.last_attempt < recovery["verify_delay_seconds"]
                        or self.render(key, "verify", values) is not True):
                    verdict = None
            now = time()
            observed.update(verdict, monotonic())
            updated = transition(
                active, observed, monotonic(), rule["fault_seconds"], rule["healthy_seconds"],
            )
            if updated is not active:
                if updated.cleared_at is not None:
                    updated = replace(updated, cleared_at=now, settling_scope=None, settling_until=0)
                else:
                    updated = replace(updated, opened_at=now)
                await self.record(key, updated)
            if updated and updated.cleared_at is None and verdict is True and recovery:
                await self.recover(key, updated, recovery, values)
        except Exception:
            observed.update(None, monotonic())
            _LOGGER.warning("Watcher rule %s could not complete its check", key)
        finally:
            self.running.pop(key, None)

    async def recover(self, key, incident, config, values):
        scope = config["scope"]
        now = time()
        window = config.get("startup_window_seconds")
        if (not config["enabled"] or self.writing_failed
                or incident.attempts >= config["max_attempts"]
                or incident.had_uncertain_action or scope in self.scopes
                or any(
                    item.uncertain_scope == scope
                    or item.settling_scope == scope and item.settling_until > now
                    for item in self.incidents.values()
                )
                or (window is not None and (
                    monotonic() - self.started_at > window
                    or key in self.boot_attempts))
                or (incident.last_attempt is not None and
                    now - incident.last_attempt < max(config["retry_seconds"], config["verify_delay_seconds"]))
                or self.render(key, "when", values) is not True
                or not self.hass.services.has_service(*config["action"].split("."))):
            return

        self.scopes.add(scope)
        try:
            reserved = replace(
                incident, attempts=incident.attempts + 1, last_attempt=now,
                had_uncertain_action=True, uncertain_scope=scope,
            )
            await self.record(key, reserved)
            if (self.render(key, "fault", values) is not True
                    or self.render(key, "when", values) is not True):
                await self.record(key, incident)
                return
            self.boot_attempts.add(key)
            try:
                await self.call(config)
            except Exception:
                _LOGGER.warning("Watcher recovery outcome is uncertain for rule %s", key)
            else:
                await self.record(
                    key, replace(
                        reserved, had_uncertain_action=False, uncertain_scope=None,
                        last_attempt=time(), settling_scope=scope,
                        settling_until=time() + config["verify_delay_seconds"],
                    )
                )
        finally:
            self.scopes.remove(scope)

    @callback
    def start(self):
        self.started_at = monotonic()
        self.job_due = {
            key: self.started_at + job["start_delay_seconds"] for key, job in self.jobs.items()
        }
        cancel_tick = async_track_time_interval(self.hass, self.tick, timedelta(seconds=5))

        @callback
        def stop(_event):
            cancel_tick()
            for task in (*self.running.values(), *self.job_running.values()):
                task.cancel()

        self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop)

    def pending(self):
        notices = []
        for key, rule in self.rules.items():
            if key in self.running or self.writing_failed:
                continue
            text = rule.get("notification")
            if not text:
                continue
            incident = self.incidents.get(key)
            kind = notice_kind(
                incident, self.observations[key], time(), text.get("repeat_seconds"),
                bool(text.get("recovery_message")),
            )
            if kind == "fault" and incident.last_attempt is not None:
                if time() - incident.last_attempt < rule.get("recovery", {}).get("verify_delay_seconds", 0):
                    continue
            if kind:
                notices.append({
                    "rule_id": key, "incident_id": incident.id, "kind": kind,
                    "title": rule["title"],
                    "message": text["message" if kind == "fault" else "recovery_message"],
                    "tag": f"ha-watcher-{key}", "attempts": incident.attempts,
                })
        return notices

    async def acknowledge(self, data):
        key = data["rule_id"]
        # If evaluation overlaps, apply the receipt only to the current incident.
        async with self.write_lock:
            item = self.incidents.get(key)
            if key not in self.rules or item is None or item.id != data["incident_id"]:
                return
            if data["kind"] == "fault":
                updated = replace(item, last_notice=time())
            else:
                if item.cleared_at is None:
                    return
                updated = replace(item, recovery_notice_sent=True)
            await self._record_locked(key, updated)


async def async_setup(hass, config):
    if DOMAIN not in config:
        return True
    path = Path(hass.config.path(".storage", DOMAIN + ".json"))
    try:
        data = await hass.async_add_executor_job(storage.load, path)
        rules = config[DOMAIN]["rules"]
        incidents = {
            key: Incident(**value) for key, value in data["incidents"].items()
            if key in rules or value.get("uncertain_scope") or value.get("settling_until", 0) > time()
        }
        watcher = Watcher(hass, config[DOMAIN], path, incidents)
    except Exception:
        _LOGGER.error("Watcher could not load its rules or journal")
        return False

    if config[DOMAIN]["restart_audit"]:
        if "restart_audit" in config:
            _LOGGER.error("Remove the standalone restart_audit configuration to enable Watchdog restart auditing")
        else:
            await async_setup_restart_audit(hass)

    hass.data[DOMAIN] = watcher

    async def status(_call):
        return {"rules": {
            key: {
                "fault": watcher.observations[key].fault,
                "incident": asdict(watcher.incidents[key]) if key in watcher.incidents else None,
            }
            for key in watcher.rules
        }, "jobs": watcher.job_status, "journal_available": not watcher.writing_failed}

    async def pending(_call):
        return {"notices": watcher.pending()}

    async def acknowledge(call):
        await watcher.acknowledge(call.data)

    async def deliver(call):
        action = watcher.routes.get(call.data["route"])
        if action is None:
            raise HomeAssistantError("Unknown Watchdog delivery route")
        domain, service = action.split(".")
        await hass.services.async_call(
            domain, service, call.data["payload"], blocking=True, context=call.context
        )

    for name, handler in (("status", status), ("pending_notifications", pending)):
        async_register_admin_service(
            hass, DOMAIN, name, handler, supports_response=SupportsResponse.ONLY,
        )
    async_register_admin_service(hass, DOMAIN, "acknowledge_notification", acknowledge, schema=vol.Schema({
        vol.Required("rule_id"): identifier,
        vol.Required("incident_id"): vol.All(str, vol.Match(r"^[0-9a-f]{32}$")),
        vol.Required("kind"): vol.In(("fault", "recovered")),
    }))
    async_register_admin_service(hass, DOMAIN, "deliver", deliver, schema=vol.Schema({
        vol.Required("route"): identifier,
        vol.Required("payload"): dict,
    }))

    @callback
    def start(_hass):
        watcher.start()

    async_at_started(hass, start)
    return True
