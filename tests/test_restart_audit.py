"""Verify the optional audit through Home Assistant's service registry."""

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError, Unauthorized
from homeassistant.helpers.storage import Store
from homeassistant.setup import async_setup_component
import pytest

from custom_components.fault_watchdog import DOMAIN


async def test_restart_audit_is_opt_in(hass, tmp_path, enable_custom_integrations):
    hass.config.config_dir = str(tmp_path)
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {}})
    assert not hass.services.has_service(DOMAIN, "restart")
    assert not hass.services.has_service(DOMAIN, "restart_history")


async def test_existing_history_and_admin_restart(
    hass, tmp_path, enable_custom_integrations, hass_read_only_user, hass_storage, monkeypatch
):
    hass.config.config_dir = str(tmp_path)
    monkeypatch.delenv("SUPERVISOR_SOCKET", raising=False)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    store = Store(hass, 1, "restart_audit", private=True)
    observed = {"started_at": "2026-10-01T00:00:00+00:00", "cause": "unknown"}
    await store.async_save({"history": [observed]})
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"restart_audit": True}})
    with pytest.raises(HomeAssistantError, match="waiting for Core startup"):
        await hass.services.async_call(DOMAIN, "restart_current", blocking=True, return_response=True)
    assert hass_storage["restart_audit"]["data"]["history"] == [observed]

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    await hass.async_block_till_done()

    for service in ("restart_current", "restart_history", "restart_pending", "restart"):
        data = {"reason": "Synthetic test"} if service == "restart" else {}
        with pytest.raises(Unauthorized):
            await hass.services.async_call(
                DOMAIN, service, data, blocking=True,
                return_response=service != "restart",
                context=Context(user_id=hass_read_only_user.id),
            )
    report = await hass.services.async_call(DOMAIN, "restart_history", blocking=True, return_response=True)
    assert report["startups"][0] == observed
    assert report["startups"][1]["cause"] == "unknown"
    assert report["requests"] == []

    requests = []

    async def restart(_call):
        requests.append(hass_storage["restart_audit"]["data"]["pending"]["reason"])

    hass.services.async_register("homeassistant", "restart", restart)
    await hass.services.async_call(DOMAIN, "restart", {"reason": "Synthetic test"}, blocking=True)
    assert requests == ["Synthetic test"]
    with pytest.raises(HomeAssistantError, match="already in progress"):
        await hass.services.async_call(DOMAIN, "restart", {"reason": "Second request"}, blocking=True)
    assert requests == ["Synthetic test"]


async def test_legacy_owner_does_not_disable_watchdog(hass, tmp_path, enable_custom_integrations):
    hass.config.config_dir = str(tmp_path)
    assert await async_setup_component(hass, DOMAIN, {
        DOMAIN: {"restart_audit": True}, "restart_audit": {},
    })
    assert hass.services.has_service(DOMAIN, "status")
    assert not hass.services.has_service(DOMAIN, "restart_history")


async def test_invalid_audit_history_does_not_disable_watchdog(
    hass, tmp_path, enable_custom_integrations
):
    hass.config.config_dir = str(tmp_path)
    store = Store(hass, 1, "restart_audit", private=True)
    await store.async_save({"history": ["invalid legacy row"]})
    assert await async_setup_component(hass, DOMAIN, {DOMAIN: {"restart_audit": True}})
    assert hass.services.has_service(DOMAIN, "status")
    assert not hass.services.has_service(DOMAIN, "restart")
    assert await store.async_load() == {"history": ["invalid legacy row"]}
