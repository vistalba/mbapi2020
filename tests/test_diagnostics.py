"""Diagnostics, system health and the recording of messages."""

from __future__ import annotations

import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.mb_connect import recording, system_health
from custom_components.mb_connect.const import DOMAIN
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.mb_connect.recording import anonymize, recording_path
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_PIN
from homeassistant.core import HomeAssistant

from .conftest import AddEntry, wait_for
from .server import PASSWORD, USERNAME, VIN, MercedesServer

PIN = "7391"
PLACE = "Secret street"


def _secrets(server: MercedesServer) -> set[str]:
    """Return everything that must not leave Home Assistant."""
    return {VIN, USERNAME, PASSWORD, PIN, PLACE, "ZH 1", "47.123456", *server.tokens}


async def test_diagnostics(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The diagnostics explain the connection and contain no secrets, and neither does the log."""
    server.vehicles[VIN] |= {"positionLat": {"double_value": 47.123456}}
    server.geofencing = [{"type": "ENTER", "snapshot": {"name": PLACE}}]
    entry = await add_entry({CONF_PIN: PIN, "excluded_vehicles": ["W1N0000000T000009"], "recording": True})
    await hass.services.async_call("button", "press", {"entity_id": "button.zh_1_ventilate_windows"}, blocking=True)
    await server.drop()
    await wait_for(lambda: not entry.runtime_data.supervisor.is_connected)
    data = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(data)
    for secret in _secrets(server):
        assert secret not in text, secret
        assert secret not in caplog.text, secret
    assert len(text) < 1_000_000

    assert data["password_stored"] is True
    assert data["options"]["excluded_vehicles"] == 1
    (vehicle,) = data["vehicles"]
    assert vehicle["attributes"]["soc"]["value"] == "63" or vehicle["attributes"]["soc"]["value"] == 63
    assert vehicle["attributes"]["positionLat"]["value"] == "**REDACTED**"
    assert data["records"]["connections"]
    assert data["records"]["authentication"][0]["kind"] == "password"
    assert data["evaluation"]


async def test_diagnostics_without_setup(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The records help most if the setup fails."""
    server.answers["login/pass"] = (401, {"errorCode": "INVALID"})
    entry = await add_entry(connected=False)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    data = await async_get_config_entry_diagnostics(hass, entry)
    assert data["setup_error"] == "sign_in_required"
    assert data["records"]["authentication"][-1]["result"] != "ok"
    assert not data["vehicles"]

    # Damaged files are no reason for a failure either
    def _damage(content: str) -> None:
        """Write nonsense."""
        for path in Path(hass.config.path(".storage")).glob(f"{DOMAIN}*"):
            path.write_text(f'{{"version": 1, "minor_version": 1, "key": "x", "data": {content}}}')

    for content in ('{"hourly": 7, "connections": 1}', '{"hourly": {"x": 5}}'):
        await hass.async_add_executor_job(_damage, content)
        assert await async_get_config_entry_diagnostics(hass, entry)


async def test_system_health(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The system health shows the connection."""
    await add_entry()
    info = await system_health.system_health_info(hass)
    assert await info.pop("can_reach_server") == "ok"
    assert info.pop("version")
    assert info == {"connection_state": "connected (1)", "used_hours": "1", "vehicles": 1}

    registered: list[Any] = []

    class _Registration:
        """Registration of Home Assistant."""

        def async_register_info(self, info_callback: Any) -> None:
            """Remember the callback."""
            registered.append(info_callback)

    system_health.async_register(hass, _Registration())  # type: ignore[arg-type]
    assert registered == [system_health.system_health_info]


async def test_recording(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Messages are recorded without personal data, until the recording is long enough."""
    with patch.object(recording, "WRITE_DELAY", 0.01):
        entry = await add_entry({"recording": True})
        path = recording_path(hass, entry.entry_id)
        await wait_for(path.exists)
        await server.send(positionLat=47.123456, soc=62)
        read = path.read_text
        await wait_for(lambda: len(read().splitlines()) > 1)
    text = await hass.async_add_executor_job(path.read_text)
    for secret in _secrets(server):
        assert secret not in text
    assert "soc" in text

    recorder = entry.runtime_data.recorder
    recorder._started = time.time() - recording.MAX_AGE
    await entry.runtime_data._async_check()
    await hass.async_block_till_done()
    assert entry.options["recording"] is False
    assert not recorder.is_full
    # The file stays, so that the user can share it
    assert path.exists()


async def test_recording_cannot_be_written(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """A full disk ends the recording, not the integration."""
    with patch.object(recording, "WRITE_DELAY", 0.01), patch.object(recording, "_append", side_effect=OSError(28, "x")):
        await add_entry({"recording": True})
        await wait_for(lambda: "The recording cannot be written" in caplog.text)


def test_anonymize() -> None:
    """Personal data is replaced wherever it is."""
    data = {VIN: [{"license_plate": "ZH 1", "note": f"car {VIN}"}], "positionLat": 47.1, "soc": 5}
    text = json.dumps(anonymize(data))
    assert VIN not in text
    assert "ZH 1" not in text
    assert "47.1" not in text
    assert '"soc": 5' in text


async def test_password_is_not_in_the_storage(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """The own files do not repeat the credentials."""
    entry = await add_entry()
    await hass.config_entries.async_unload(entry.entry_id)

    def _read() -> str:
        """Return the content of the own files."""
        return "".join(path.read_text() for path in Path(hass.config.path(".storage")).glob(f"{DOMAIN}*"))

    text = await hass.async_add_executor_job(_read)
    assert text
    assert entry.data[CONF_PASSWORD] not in text
    assert USERNAME not in text
