"""Keep a local history of Core startups and record reasons for requested restarts."""

import asyncio
import json
import logging
import os

import aiohttp
import voluptuous as vol

from homeassistant.const import (
    EVENT_HOMEASSISTANT_CLOSE,
    EVENT_HOMEASSISTANT_START,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    __version__ as CORE_VERSION,
)
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .config import DOMAIN
from .restart_evidence import classify, host_boot_time, iso_time

STORE_KEY = "restart_audit"
REASON = vol.All(cv.string, str.strip, vol.Length(min=1, max=200), vol.Match(r"^[^<>\x00-\x1f\x7f]+\Z"))
SOURCE = vol.All(cv.string, str.strip, vol.Length(min=1, max=100), vol.Match(r"^[^<>\x00-\x1f\x7f]+\Z"))
MAX_HISTORY = 100
MAX_EVIDENCE_BYTES = 512 * 1024
_LOGGER = logging.getLogger(__name__)


async def async_setup_restart_audit(hass):
    """Keep the existing store so upgrades retain history and pending requests."""
    store = Store(hass, 1, STORE_KEY, private=True)
    try:
        saved = await store.async_load()
        if saved is None:
            saved = {}
        history = saved.get("history", [])
        requests = saved.get("requests", [])
        pending = saved.get("pending")
        if (not isinstance(history, list) or not all(isinstance(row, dict) for row in history)
                or not isinstance(requests, list) or not all(isinstance(row, dict) for row in requests)
                or (pending is not None and (not isinstance(pending, dict)
                    or not isinstance(pending.get("reason"), str)))):
            raise ValueError("Invalid restart journal")
        history = history[-MAX_HISTORY:]
        requests = requests[-MAX_HISTORY:]
    except (AttributeError, HomeAssistantError, OSError, ValueError):
        _LOGGER.error("Restart audit could not load its journal")
        return
    shutdown_at = saved.get("shutdown_at")
    lock = asyncio.Lock()
    socket = os.environ.get("SUPERVISOR_SOCKET")
    if socket:
        session = aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=socket))

        async def close_session(_event):
            await session.close()

        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_CLOSE, close_session)
    else:
        session = async_get_clientsession(hass)
    token = os.environ.get("SUPERVISOR_TOKEN")
    headers = {"Authorization": f"Bearer {token}"} if not socket and token else {}
    started_at = dt_util.utcnow()
    ready_at = None
    current = None

    async def save():
        await store.async_save({
            "history": history, "requests": requests, "pending": pending,
            "shutdown_at": shutdown_at,
        })

    async def supervisor(path, *, params=None, as_json=False):
        if not socket and not token:
            return None
        try:
            async with session.get(
                f"http://supervisor{path}", headers=headers,
                params=params, timeout=aiohttp.ClientTimeout(total=8), allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(16384):
                    data.extend(chunk)
                    if len(data) > MAX_EVIDENCE_BYTES:
                        return None
                if not as_json:
                    return data.decode(errors="replace")
                payload = json.loads(data)
                host = payload.get("data") if isinstance(payload, dict) else None
                return host if isinstance(host, dict) else None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return None

    async def record_start_time(event):
        nonlocal started_at
        started_at = event.time_fired

    async def record_shutdown(event):
        nonlocal shutdown_at
        async with lock:
            shutdown_at = event.time_fired.isoformat()
            await save()

    async def record_ready(event):
        nonlocal ready_at
        ready_at = event.time_fired
        await collect()

    async def collect():
        nonlocal current, pending, shutdown_at
        if ready_at is None:
            raise HomeAssistantError("Restart audit is waiting for Core startup")
        async with lock:
            if current is not None:
                return current
            log, host = await asyncio.gather(
                supervisor("/supervisor/logs", params={"lines": 900, "no_colors": "true"}),
                supervisor("/host/info", as_json=True),
            )
            previous_start = iso_time(history[-1].get("started_at")) if history else None
            observed = classify(
                log or "", started_at, host_boot_time((host or {}).get("boot_timestamp")),
                CORE_VERSION, pending, previous_start, ready_at, iso_time(shutdown_at),
            )
            if observed["cause"] == "planned":
                observed["requested_by"] = pending.get("source", "Home Assistant")
            updated_history = [*history, observed][-MAX_HISTORY:]
            await store.async_save({
                "history": updated_history, "requests": requests, "pending": None,
                "shutdown_at": None,
            })
            history[:] = updated_history
            pending = None
            shutdown_at = None
            current = observed
            return current

    async def report(_call):
        return dict(await collect())

    async def read_pending(_call):
        return dict(pending or {})

    async def read_history(_call):
        await collect()
        async with lock:
            return {"startups": list(history), "requests": list(requests)}

    async def restart(call):
        nonlocal pending
        await collect()
        request = {
            "requested_at": dt_util.utcnow().isoformat(),
            "source": call.data.get("source", "Home Assistant"),
            "reason": call.data["reason"],
        }
        async with lock:
            if pending is not None:
                raise HomeAssistantError("A logged restart is already in progress.")
            updated_requests = [*requests, request][-MAX_HISTORY:]
            await store.async_save({
                "history": history, "requests": updated_requests, "pending": request,
                "shutdown_at": shutdown_at,
            })
            requests[:] = updated_requests
            pending = request

        try:
            await hass.services.async_call(
                "homeassistant", "restart", blocking=True, context=call.context,
            )
        except HomeAssistantError:
            async with lock:
                pending = None
                await save()
            raise

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_START, record_start_time)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, record_ready)
    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, record_shutdown)
    async_register_admin_service(hass, DOMAIN, "restart_current", report, supports_response=SupportsResponse.ONLY)
    async_register_admin_service(hass, DOMAIN, "restart_pending", read_pending, supports_response=SupportsResponse.ONLY)
    async_register_admin_service(hass, DOMAIN, "restart_history", read_history, supports_response=SupportsResponse.ONLY)
    async_register_admin_service(
        hass, DOMAIN, "restart", restart,
        schema=vol.Schema({vol.Required("reason"): REASON, vol.Optional("source"): SOURCE}),
    )
