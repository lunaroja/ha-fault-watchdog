"""Exercise the shipped rules and blueprint using Home Assistant Core."""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from time import monotonic

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service
import yaml

from custom_components.fault_watchdog import DOMAIN, Incident, Watcher, storage


EXAMPLES = yaml.safe_load(Path("examples/rules.yaml").read_text())


async def setup(hass, tmp_path, rules):
    hass.config.config_dir = str(tmp_path)
    assert await async_setup_component(hass, DOMAIN, {
        DOMAIN: {"startup_grace_seconds": 0, "rules": rules},
    })
    runner = hass.data[DOMAIN]
    runner.started_at = monotonic()
    return runner


async def test_ring_uses_source_time(hass, tmp_path, enable_custom_integrations):
    rule = deepcopy(EXAMPLES["rules"]["ring_source_freshness"])
    rule["fault_seconds"] = rule["healthy_seconds"] = 0
    watcher = await setup(hass, tmp_path, {"ring": rule})
    hass.states.async_set(rule["variables"]["alarm"], "disarmed")
    contact = rule["variables"]["contacts"][0]
    stale = (dt_util.utcnow() - timedelta(hours=4)).isoformat()
    hass.states.async_set(contact, "closed", {"lastCommTime": stale})
    await watcher.evaluate("ring")
    incident = watcher.incidents["ring"]
    assert watcher.pending()[0]["kind"] == "fault"
    await watcher.acknowledge({"rule_id": "ring", "incident_id": incident.id, "kind": "fault"})
    hass.states.async_set(contact, "closed", {"lastCommTime": stale, "fresh_write": True})
    await watcher.evaluate("ring")
    assert watcher.incidents["ring"].cleared_at is None
    future = (dt_util.utcnow() + timedelta(hours=1)).isoformat()
    hass.states.async_set(contact, "closed", {"lastCommTime": future})
    await watcher.evaluate("ring")
    assert watcher.incidents["ring"].cleared_at is None
    hass.states.async_set(contact, "closed", {"lastCommTime": dt_util.utcnow().isoformat()})
    await watcher.evaluate("ring")
    assert watcher.pending()[0]["kind"] == "recovered"
    assert watcher.pending()[0]["incident_id"] == incident.id


async def test_yolink_guards_and_verifies(hass, tmp_path, enable_custom_integrations):
    rule = deepcopy(EXAMPLES["rules"]["yolink_startup"])
    entry = MockConfigEntry(
        domain="yolink", entry_id=rule["variables"]["entry_id"],
        state=ConfigEntryState.SETUP_ERROR,
    )
    entry.add_to_hass(hass)
    watcher = await setup(hass, tmp_path, {"yolink": rule})
    reloads = async_mock_service(hass, "homeassistant", "reload_config_entry")
    sensors = rule["variables"]["sensors"]
    wan = rule["variables"]["wan_a"]
    await watcher.evaluate("yolink")
    assert not reloads
    hass.states.async_set(wan, "on")
    hass.states.async_set(sensors[0], "21")
    await watcher.evaluate("yolink")
    assert not reloads
    hass.states.async_set(sensors[0], "unavailable")
    await watcher.evaluate("yolink")
    assert not reloads  # Example is observe-only until explicitly enabled.
    watcher.rules["yolink"]["recovery"]["enabled"] = True
    await watcher.evaluate("yolink")
    await watcher.evaluate("yolink")
    assert [call.data for call in reloads] == [{"entry_id": entry.entry_id}]
    data = storage.load(watcher.path)
    assert data["incidents"]["yolink"]["attempts"] == 1
    assert "entry_id" not in str(data)
    assert not watcher.pending()
    await watcher.record("yolink", replace(watcher.incidents["yolink"], last_attempt=0))
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    hass.states.async_set(sensors[0], "21")
    await watcher.evaluate("yolink")
    assert watcher.incidents["yolink"].cleared_at is None
    hass.states.async_set(sensors[1], "off")
    await watcher.evaluate("yolink")
    assert watcher.incidents["yolink"].cleared_at is not None
    assert not watcher.pending()  # Successful silent recovery creates no phone noise.
    entry._async_set_state(hass, ConfigEntryState.NOT_LOADED, None)


async def test_probe_and_failed_recovery_do_not_leak_or_replay(
    hass, tmp_path, enable_custom_integrations
):
    async def probe(_call):
        return {"valid": False, "private": "synthetic-secret"}

    calls = []

    async def risk(_call):
        calls.append(True)
        raise RuntimeError("synthetic-secret")

    hass.services.async_register("example", "read", probe, supports_response=SupportsResponse.ONLY)
    hass.services.async_register("example", "recover", risk)
    runner = await setup(hass, tmp_path, {"sample": {
        "title": "Example", "probe": {"action": "example.read"},
        "fault": "{{ probe.valid is false }}",
        "recovery": {"enabled": True, "scope": "example", "action": "example.recover",
                     "max_attempts": 3, "verify": "{{ probe.valid is true }}"},
    }})
    await runner.evaluate("sample")
    await runner.evaluate("sample")
    assert calls == [True]
    saved = storage.load(runner.path)
    assert saved["incidents"]["sample"]["uncertain_scope"] == "example"
    assert "synthetic-secret" not in str(saved)
    restored = Watcher(
        hass, {"rules": runner.rules, "startup_grace_seconds": 0},
        runner.path, {key: Incident(**value) for key, value in saved["incidents"].items()},
    )
    restored.started_at = monotonic()
    await restored.evaluate("sample")
    assert calls == [True]


async def test_blueprint_defers_and_acknowledges(hass, tmp_path, enable_custom_integrations):
    watcher = await setup(hass, tmp_path, {"sample": {
        "title": "Example", "fault": "{{ true }}",
        "notification": {"message": "An example needs attention."},
    }})
    await watcher.evaluate("sample")
    source = Path("blueprints/automation/fault_watchdog/notifier.yaml")
    dest = tmp_path / source
    dest.parent.mkdir(parents=True)
    dest.write_bytes(source.read_bytes())
    deliveries = async_mock_service(hass, "notify", "example")
    assert await async_setup_component(hass, "automation", {"automation": [{
        "alias": "Example notifier", "use_blueprint": {
            "path": "fault_watchdog/notifier.yaml",
            "input": {
                "delivery_conditions": [{
                    "condition": "state", "entity_id": "input_boolean.awake", "state": "on",
                }],
                "delivery_actions": [{
                    "action": "notify.example", "data": {"message": "{{ notice.message }}"},
                }],
            },
        },
    }]})
    await hass.async_block_till_done()
    for awake in ("off", "on", "on"):
        hass.states.async_set("input_boolean.awake", awake)
        await hass.services.async_call(
            "automation", "trigger",
            {"entity_id": "automation.example_notifier", "skip_condition": False}, blocking=True,
        )
        if awake == "off":
            assert not deliveries
    await hass.services.async_call(
        "automation", "turn_off", {"entity_id": "automation.example_notifier"}, blocking=True
    )
    assert [call.data["message"] for call in deliveries] == ["An example needs attention."]
    assert not watcher.pending()


async def test_failed_journal_write_blocks_dispatch(
    hass, tmp_path, enable_custom_integrations, monkeypatch
):
    calls = async_mock_service(hass, "example", "recover")
    runner = await setup(hass, tmp_path, {"sample": {
        "title": "Example", "fault": "{{ true }}",
        "recovery": {"enabled": True, "scope": "example", "action": "example.recover",
                     "verify": "{{ false }}"},
    }})
    real_save = storage.save

    def fail_on_reservation(path, data):
        if data["incidents"]["sample"]["attempts"]:
            raise OSError("synthetic disk failure")
        real_save(path, data)

    monkeypatch.setattr(storage, "save", fail_on_reservation)
    await runner.evaluate("sample")
    assert not calls
    assert runner.writing_failed


async def test_rules_for_same_scope_cannot_dispatch_together(
    hass, tmp_path, enable_custom_integrations
):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def recover(call):
        calls.append(call.data["example"])
        entered.set()
        await release.wait()

    hass.services.async_register("example", "recover", recover)
    rules = {
        key: {"title": key, "fault": "{{ true }}", "recovery": {
            "enabled": True, "scope": "shared_dependency", "action": "example.recover",
            "data": {"example": key}, "verify": "{{ false }}",
        }}
        for key in ("first", "second")
    }
    runner = await setup(hass, tmp_path, rules)
    first = asyncio.create_task(runner.evaluate("first"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await runner.evaluate("second")
        assert calls == ["first"]
    finally:
        release.set()
        await first
    await runner.evaluate("second")
    assert calls == ["first"]  # Scope also cools down while telemetry settles.


async def test_non_admin_cannot_read_pending_notices(
    hass, tmp_path, enable_custom_integrations, hass_read_only_user
):
    await setup(hass, tmp_path, {"sample": {"title": "Example", "fault": "{{ true }}"}})
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "pending_notifications", blocking=True, return_response=True,
            context=Context(user_id=hass_read_only_user.id),
        )


async def test_scheduler_keeps_sampling_after_synchronous_healthy_ticks(
    hass, tmp_path, enable_custom_integrations
):
    """A fast task must not finish before its in-flight handle is stored."""
    runner = await setup(hass, tmp_path, {"sample": {
        "title": "Example",
        "fault": "{{ is_state('input_boolean.fixture_fault', 'on') }}",
    }})
    hass.states.async_set("input_boolean.fixture_fault", "off")
    for _ in range(2):
        runner.due["sample"] = 0
        runner.tick()
        await runner.running["sample"]
        assert "sample" not in runner.running
        assert not runner.incidents
    hass.states.async_set("input_boolean.fixture_fault", "on")
    runner.due["sample"] = 0
    runner.tick()
    await runner.running["sample"]
    assert runner.incidents["sample"].cleared_at is None


async def test_jobs_use_adaptive_delay_without_overlapping(hass, tmp_path, enable_custom_integrations):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def check(call):
        calls.append(call)
        entered.set()
        await release.wait()
        return {"next_check_seconds": 75, "discarded": "private response"}

    hass.services.async_register("fixture", "check", check, supports_response=SupportsResponse.ONLY)
    hass.config.config_dir = str(tmp_path)
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {
        "jobs": {"fixture_check": {"action": "fixture.check", "interval_seconds": 300,
                                   "adaptive_delay": True}},
    }})
    runner = hass.data[DOMAIN]
    runner.tick()
    await asyncio.wait_for(entered.wait(), 4)
    try:
        runner.tick()
        assert len(calls) == 1
    finally:
        release.set()
        await runner.job_running["fixture_check"]
    assert runner.job_status["fixture_check"]["next_check_seconds"] == 75
    assert "private response" not in str(runner.job_status)
    assert runner.job_due["fixture_check"] > monotonic()


async def test_routes_allow_only_configured_transport(hass, tmp_path, enable_custom_integrations, hass_read_only_user):
    hass.config.config_dir = str(tmp_path)
    calls = async_mock_service(hass, "notify", "fictional")
    assert await async_setup_component(hass, DOMAIN, {
        DOMAIN: {"routes": {"phone": "notify.fictional"}},
    })
    payload = {"route": "phone", "payload": {"message": "Synthetic"}}
    await hass.services.async_call(DOMAIN, "deliver", payload, blocking=True)
    assert [call.data["message"] for call in calls] == ["Synthetic"]
    with pytest.raises(Unauthorized):
        await hass.services.async_call(DOMAIN, "deliver", payload, blocking=True,
                                      context=Context(user_id=hass_read_only_user.id))
    assert len(calls) == 1


async def test_job_requires_true_guard_and_rechecks_later(hass, tmp_path, enable_custom_integrations):
    hass.config.config_dir = str(tmp_path)
    calls = async_mock_service(hass, "fixture", "check")
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"jobs": {"probe": {
        "action": "fixture.check", "interval_seconds": 60,
        "when": "{{ is_state('input_boolean.fixture_armed', 'on') }}",
    }}}})
    runner = hass.data[DOMAIN]
    runner.tick()
    await runner.job_running["probe"]
    assert not calls
    assert runner.job_status["probe"]["outcome"] == "skipped"
    hass.states.async_set("input_boolean.fixture_armed", "on")
    runner.job_due["probe"] = 0
    runner.tick()
    await runner.job_running["probe"]
    assert len(calls) == 1
