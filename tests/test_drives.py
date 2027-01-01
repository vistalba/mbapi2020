"""Drives without a connection and the measurement of drives."""

from __future__ import annotations

import json
import time
from unittest.mock import patch

from custom_components.mb_connect import drives as drives_module
from custom_components.mb_connect.api.attribute import Attribute, Status
from custom_components.mb_connect.api.errors import RateLimitedError
from custom_components.mb_connect.api.records import Records
from custom_components.mb_connect.api.supervisor import State
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from custom_components.mb_connect.drives import Signals
from homeassistant.core import HomeAssistant

from .conftest import AddEntry, wait_for
from .server import VIN, MercedesServer

PARKED = {"position_lat": 47.123456, "position_long": 8.654321}
MOVED = {"position_lat": 47.126456, "position_long": 8.654321}


def _answer(latitude: float, timestamp: int = 100, **values: object) -> dict[str, Attribute]:
    """Return the values of an answer."""
    position = {"positionLat": latitude, "positionLong": 8.0}
    return {key: Attribute(value, timestamp=timestamp) for key, value in (position | values).items()}


def test_signals() -> None:
    """Only a newer position at some distance is a movement."""
    signals = Signals()
    assert not signals.update({}, 0)
    assert not signals.update(_answer(0.0) | {"positionLong": Attribute(0.0)}, 0)
    assert not signals.update(_answer(47.0, parkbrakestatus=True), 1)
    # About 110 meters, as inaccurate as a position can be. It does not add up
    for _ in range(3):
        assert not signals.update(_answer(47.001, 200), 2)
        assert not signals.update(_answer(46.999, 200), 2)
    assert not signals.update(_answer(47.1, 50), 3)
    invalid = {"positionLat": Attribute(None, Status.INVALID), "positionLong": Attribute("x")}
    assert not signals.update(invalid, 4)
    assert not signals.update(_answer(47.0) | {"positionLong": Attribute("x")}, 4)
    assert not signals.update(_answer(47.0, 300, parkbrakestatus=False), 5)
    assert signals.update(_answer(47.003, 300, parkbrakestatus=True), 6)
    assert not signals.update(_answer(47.003, 400), 7)
    assert signals.changed == {"parkbrakestatus": 5}


def test_stored_drives() -> None:
    """A record of a drive is completed later, so it stays in the newer file, and old ones are removed."""
    now = time.time()
    records = Records()
    records.note_drive({"time": now - 40 * 86400, "kind": "noticed"})
    record = {"time": now - 86400, "kind": "noticed"}
    records.note_drive(record)
    old, new = records.split(now)
    assert not old["drives"]
    record["confirmed"] = True
    joined = Records(Records.join(old, new))
    joined.prune()
    assert joined.drives == [record]


async def test_drive_without_a_connection(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A changed position brings the connection back, which confirms the drive."""
    server.pull_values = PARKED
    entry = await add_entry()
    account = entry.runtime_data
    supervisor = account.supervisor
    # Nothing happens while there is a connection
    server.pull_values = MOVED
    await account._async_pull()
    assert not account.drives.is_moving

    server.pull_values = PARKED
    with patch.object(supervisor, "_quiet_until", lambda: time.time() + 3600):
        await server.drop()
        await wait_for(lambda: supervisor.state is State.WAITING)
        supervisor._not_before = 0
        supervisor._wake.set()
        await wait_for(lambda: supervisor.state is State.PAUSED)
        await supervisor._pull_once()
        await supervisor._pull_once()
        assert account._vehicles_state() == "parked"
        server.pull_values = MOVED
        server.vehicles[VIN]["ignitionstate"] = {"int_value": 4}
        await supervisor._pull_once()
        await wait_for(lambda: supervisor.is_connected)
        await wait_for(lambda: "confirmed" in account.records.drives[0])
    assert not account.drives.is_moving
    record = account.records.drives[0]
    assert record["kind"] == "noticed"
    assert record["connection"] == "paused"
    assert record["confirmed"] is True
    text = json.dumps((await async_get_config_entry_diagnostics(hass, entry))["records"]["drives"])
    assert "47.12" not in text
    assert "8.65" not in text


async def test_measured_drive(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A drive is measured next to the connection until some time after its end."""
    server.pull_values = PARKED | {"parkbrakestatus": True}
    entry = await add_entry()
    account = entry.runtime_data
    with patch.object(drives_module, "MEASURE_INTERVAL", 0.01), patch.object(drives_module, "MEASURE_AFTER", 0.05):
        await server.send(ignitionstate=4)
        await wait_for(lambda: account.records.drives and account.records.drives[0]["requests"] > 2)
        (record,) = account.records.drives
        assert record["moved"] == []
        assert "parkbrakestatus" in record["age_at_start"]
        server.pull_values = MOVED | {"parkbrakestatus": False}
        await wait_for(lambda: record["moved"])
        server.answers["vehicleattributes"] = (503, {})
        await wait_for(lambda: record["failed"])
        server.answers.clear()
        assert account.vehicles[VIN].vehicle.value("parkbrakestatus") == 1
        # A message in between starts no second measurement
        await server.send(soc=50)
        await server.send(ignitionstate=0)
        await wait_for(lambda: not account.drives._measuring)
        assert record["kind"] == "measured"
        assert list(record["changed"]) == ["parkbrakestatus"]
        assert len(record["moved"]) == 1
        assert "ended_after" in record
        assert len(account.records.drives) == 1

        # HTTP 429 ends a measurement
        with patch.object(account.rest, "async_get_status", side_effect=RateLimitedError("no", step="status")):
            await server.send(ignitionstate=4)
            await wait_for(lambda: account.records.refusals)
        await wait_for(lambda: not account.drives._measuring)
        assert account.records.drives[1]["requests"] == 1

        # Only some drives are measured, and none that started long ago
        await server.send(ignitionstate=0)
        await server.send(ignitionstate={"int_value": 4, "timestamp": str(int(time.time()) - 600)})
        await wait_for(lambda: account.drives._was_driving[VIN])
        await server.send(ignitionstate=0)
        await wait_for(lambda: not account.drives._was_driving[VIN])
        account.records.info["measured_drives"] = 10
        await server.send(ignitionstate=4)
        await wait_for(lambda: account.drives._was_driving[VIN])
    assert len(account.records.drives) == 2
