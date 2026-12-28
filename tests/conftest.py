"""Fixtures: a small Home Assistant and a simulated server.

They use only Home Assistant itself. The usual test package for custom integrations always belongs to a single
version of Home Assistant, and the tests run with two of them.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
import inspect
import logging
from pathlib import Path
import socket
from types import MappingProxyType
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.mb_connect.api import regions, supervisor
from custom_components.mb_connect.const import DOMAIN
from homeassistant import core, loader
from homeassistant.auth import auth_manager_from_config
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_REGION, CONF_USERNAME
from homeassistant.helpers import (
    area_registry as ar,
    category_registry as cr,
    device_registry as dr,
    entity,
    entity_registry as er,
    floor_registry as fr,
    frame,
    issue_registry as ir,
    label_registry as lr,
    restore_state,
    translation,
)
from homeassistant.setup import async_setup_component

from .server import PASSWORD, USERNAME, MercedesServer

REGISTRIES: tuple[Any, ...] = (ar, cr, dr, er, fr, ir, lr, restore_state)
ROOT = Path(__file__).parent.parent


async def create_hass(config: Path) -> core.HomeAssistant:
    """Return a running Home Assistant without a frontend."""
    components = config / "custom_components"
    if not components.exists():
        components.symlink_to(ROOT / "custom_components")
    hass = core.HomeAssistant(str(config))
    loader.async_setup(hass)
    frame.async_setup(hass)
    hass.config.skip_pip = True
    await hass.config.async_set_time_zone("Europe/Zurich")
    hass.config_entries = ConfigEntries(hass, {})
    entity.async_setup(hass)
    translation.async_setup(hass)
    for registry in REGISTRIES:
        if hasattr(registry, "async_setup"):
            registry.async_setup(hass)
    await asyncio.gather(
        *(registry.async_load(hass) for registry in REGISTRIES), hass.config_entries.async_initialize()
    )
    hass.auth = await auth_manager_from_config(hass, [], [])
    hass.set_state(core.CoreState.running)
    return hass


@pytest.fixture(name="hass")
async def hass_fixture(tmp_path: Path) -> AsyncGenerator[core.HomeAssistant]:
    """Return Home Assistant."""
    hass = await create_hass(tmp_path)
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    assert await async_setup_component(hass, "http", {"http": {"server_host": "127.0.0.1", "server_port": port}})
    yield hass
    for entry in hass.config_entries.async_entries():
        if entry.state.recoverable:
            await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_stop(force=True)


@pytest.fixture(name="server")
async def server_fixture() -> AsyncGenerator[MercedesServer]:
    """Return the simulated server, and let all regions use it."""
    server = MercedesServer()
    await server.start()
    with patch.dict(regions.REGIONS, server.profiles()):
        yield server
    await server.stop()


@pytest.fixture(autouse=True)
def fast_start() -> Generator[None]:
    """Open the first connection of a restarted entry at once."""
    with patch.object(supervisor, "START_GAP", 0):
        yield


@pytest.fixture(autouse=True)
def clean_log(request: pytest.FixtureRequest, caplog: pytest.LogCaptureFixture) -> Generator[None]:
    """Fail if a test with Home Assistant leaves an unexpected error in the log."""
    caplog.set_level(logging.DEBUG, logger="custom_components.mb_connect")
    yield
    if "hass" not in request.fixturenames:
        return
    unexpected = [
        record.getMessage()
        for record in caplog.get_records("call")
        if (record.levelno >= logging.ERROR or "Detected" in record.getMessage())
        # The small Home Assistant of the tests has no zeroconf
        and "Zeroconf" not in record.getMessage()
    ]
    assert not unexpected


def make_entry(options: dict[str, Any] | None = None, **data: Any) -> ConfigEntry[Any]:
    """Return an entry of the integration."""
    values = {
        "version": 1,
        "minor_version": 1,
        "domain": DOMAIN,
        "title": "account",
        "data": {CONF_REGION: "europe", CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD, **data},
        "source": "user",
        "unique_id": f"{data.get(CONF_REGION, 'europe')}_{data.get(CONF_USERNAME, USERNAME)}",
        "options": options or {},
        "discovery_keys": MappingProxyType({}),
        "subentries_data": None,
    }
    known = inspect.signature(ConfigEntry.__init__).parameters
    return ConfigEntry(**{key: value for key, value in values.items() if key in known})  # type: ignore[arg-type]


async def wait_for(condition: Callable[[], Any], timeout: float = 5) -> None:
    """Wait until something is true."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


type AddEntry = Callable[..., Awaitable[ConfigEntry[Any]]]


@pytest.fixture(name="add_entry")
def add_entry_fixture(hass: core.HomeAssistant, server: MercedesServer) -> AddEntry:
    """Return a function that sets up an entry and waits for the connection."""

    async def _add(options: dict[str, Any] | None = None, *, connected: bool = True, **data: Any) -> ConfigEntry[Any]:
        """Set up an entry."""
        entry = make_entry(options, **data)
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        if connected:
            await wait_for(lambda: server.sockets and entry.runtime_data.supervisor.is_connected)
            await wait_for(lambda: all(v.vehicle.full_updates for v in entry.runtime_data.vehicles.values()))
            await hass.async_block_till_done()
        return entry

    return _add
