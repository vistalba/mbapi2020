"""New data of the vehicles: finding it, hiding what is personal, and the report."""

from __future__ import annotations

import json
from pathlib import Path
import struct
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from custom_components.mb_connect import unknown_data
from custom_components.mb_connect.api.messages import events
from custom_components.mb_connect.api.unknown import Privacy, find_in_message, find_in_vehicle, value_without_name
from custom_components.mb_connect.const import DOMAIN
from custom_components.mb_connect.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .conftest import AddEntry, wait_for
from .server import USERNAME, VIN, MercedesServer
from .test_repairs import choose, issues

PLATE = "ZH 123456"
LATITUDE, LONGITUDE = 47.123456, 8.654321
PRIVACY = Privacy([VIN, PLATE], [LATITUDE, LONGITUDE, 0.0])


def _varint(value: int) -> bytes:
    """Return a number as it is sent."""
    result = b""
    while value > 0x7F:
        result += bytes([value & 0x7F | 0x80])
        value >>= 7
    return result + bytes([value])


def field(number: int, value: float | str | bytes, *, short: bool = False) -> bytes:
    """Return a field as it is sent."""
    if isinstance(value, float):
        if short:
            return _varint(number << 3 | 5) + struct.pack("<f", value)
        return _varint(number << 3 | 1) + struct.pack("<d", value)
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    data = value.encode() if isinstance(value, str) else value
    return _varint(number << 3 | 2) + _varint(len(data)) + data


def _status(extra: bytes, vin: str = VIN) -> Any:
    """Return the values of a vehicle with additional fields."""
    status = events.VehicleStatusUpdate()
    status.fin_or_vin = vin
    status.MergeFromString(extra)
    return status


def _message(extra: bytes, vin: str = VIN) -> Any:
    """Return a message with the values of a vehicle."""
    message = events.PushMessage()
    message.vehicle_status_updates.sequence_number = 1
    message.vehicle_status_updates.vehicle_status_updates[vin].CopyFrom(_status(extra, vin))
    return message


async def _send(hass: HomeAssistant, entry: ConfigEntry[Any], extra: bytes, vin: str = VIN) -> None:
    """Let the vehicle send new data."""
    entry.runtime_data._async_message(_message(extra, vin).SerializeToString())
    await hass.async_block_till_done()


def _content(value: float | str | bytes, *, short: bool = False) -> str:
    """Return the description of a new field."""
    (finding,) = find_in_vehicle(_status(field(900, value, short=short)), PRIVACY)
    return finding.content


@pytest.mark.parametrize(
    ("value", "content"),
    [
        (7, "7"),
        ((1 << 64) - 5, "-5"),
        (1798482274, "(time hidden)"),
        (1798482274000, "(time hidden)"),
        (47123, "(location hidden)"),
        (123456, "(identifier hidden)"),
        (98765432, "(number with 8 digits hidden)"),
        (1.5, "1.5"),
        (0.0, "0.0"),
        (47.12, "(location hidden)"),
        (47.9876, "(location hidden)"),
        (21.388000000000002, "21.xxx"),
        (-51.50735, "-51.xxxxx"),
        (1e-30, "(not readable, left out)"),
        ("eco mode", '"eco mode"'),
        (f"for {VIN}", '"for (identifier hidden)"'),
        ("for W1N0000000T000777", '"for (VIN hidden)"'),
        ("plate zh-123456", '"plate (identifier hidden)"'),
        ("mail a@example.com", '"mail (e-mail hidden)"'),
        ("at 2026-12-28T10:00:00Z", '"at (time hidden)"'),
        ("at 46.94809", '"at (location hidden)"'),
        ("0123456789abcdef0123456789", '"(identifier hidden)"'),
        ("+41 79 000 11 22", '"+(long number hidden)"'),
        (b"", "(empty)"),
        (b"\xff\xfe\x00", "(not readable, left out)"),
        (field(1, 5) + field(2, "home"), '{1: 5, 2: "home"}'),
        (field(1, LONGITUDE), "{1: (location hidden)}"),
    ],
)
def test_content(value: float | str | bytes, content: str) -> None:
    """The description hides what tells who or where somebody is."""
    assert _content(value) == content


def test_content_of_other_types() -> None:
    """Short decimal numbers are not exact, and old or deep structures are left out."""
    assert _content(1.1, short=True) == "1.1"
    assert _content(LATITUDE, short=True) == "(location hidden)"
    deep = b"\x01\x02"
    for _ in range(8):
        deep = field(1, deep)
    assert _content(deep).count("{") <= 6
    (group,) = find_in_vehicle(_status(b"\xa3\x38\x08\x01\xa4\x38"), PRIVACY)
    assert group.content == "(not readable, left out)"


def test_serial_number_without_zeros() -> None:
    """The serial number of a VIN can arrive as a number."""
    privacy = Privacy(["W1N0000000T045678"], [])
    (finding,) = find_in_vehicle(_status(field(900, 45678)), privacy)
    assert finding.content == "(identifier hidden)"


def test_new_fields_and_values() -> None:
    """New data is found on every level."""
    assert not find_in_vehicle(_status(field(278, b"") + field(281, 3)), PRIVACY)
    known = {f.name: f for f in events.VehicleStatusUpdate.DESCRIPTOR.fields}
    charging = known["smart_charging_information"]
    status = _status(field(charging.number, field(1, field(900, "My home"))) + field(900, 1))
    findings = {finding.key: finding for finding in find_in_vehicle(status, PRIVACY)}
    assert findings["proto.VehicleStatusUpdate#900"].name == "field 900"
    nested = next(finding for key, finding in findings.items() if "VehicleStatusUpdate" not in key)
    assert nested.name.startswith("smart_charging_information.")
    # A place has a name the user has chosen
    assert nested.content == "(text hidden)"

    # A new value of a known field
    name, number = next(
        (field.name, sub.number)
        for field in events.VehicleStatusUpdate.DESCRIPTOR.fields
        if field.message_type is not None
        for sub in field.message_type.fields
        if sub.enum_type is not None and sub.name == "value"
    )
    (finding,) = find_in_vehicle(_status(field(known[name].number, field(number, 77))), PRIVACY)
    assert finding.is_value
    assert (finding.name, finding.content) == (f"{name}.value", "77")
    # The sensor finds it as well
    double = value_without_name(name.replace("_", "").upper(), 77, PRIVACY)
    other = value_without_name("other", 77, PRIVACY)
    assert unknown_data.without_duplicates([double, finding, other]) == [finding, other]


def test_new_kind_of_message() -> None:
    """A message of a kind that is not known is new data as well, and vehicles are kept apart."""
    message = events.PushMessage()
    message.MergeFromString(field(900, "news"))
    (finding,), vehicles = find_in_message(message, PRIVACY)
    assert finding.kind == "new message (text or structure)"
    assert not vehicles
    general, vehicles = find_in_message(_message(field(900, 1)), PRIVACY)
    assert not general
    assert list(vehicles) == [VIN]


async def test_report(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The issue shows a report without personal data. It returns only for other new data."""
    server.vehicles[VIN] |= {"positionLat": {"double_value": LATITUDE}, "positionLong": {"double_value": LONGITUDE}}
    entry = await add_entry()
    assert not issues(hass, "unknown_data")
    secret = " ".join((VIN, "ZH 1", USERNAME, "2026-12-28T10:00:00Z", str(LATITUDE)))
    await _send(hass, entry, field(900, secret) + field(901, LONGITUDE) + field(902, 5))
    (issue,) = issues(hass, "unknown_data")
    assert issue.translation_placeholders == {"count": "3"}

    manager, result = await choose(hass, issue, "report")
    placeholders = result["description_placeholders"]
    url = urlsplit(placeholders["report_url"])
    assert url.path == "/vistalba/mbapi2020/issues/new"
    query = parse_qs(url.query)
    assert query["data"] == [placeholders["data"]]
    assert query["vehicle"] == [placeholders["vehicle"]]
    assert query["title"] == ["New data: field 900, field 901, field 902"]
    assert "GLC EQ" in placeholders["vehicle"]
    assert "region europe" in placeholders["vehicle"]
    assert "| `field 902` | new field (number) | `5` |" in placeholders["data"]
    diagnostics = json.dumps(await async_get_config_entry_diagnostics(hass, entry))
    assert "field 902" in diagnostics
    texts = (json.dumps(dict(placeholders)), str(query), diagnostics, caplog.text, str(issue))
    for private in (VIN, VIN[-6:], "ZH 1", USERNAME, "2026-12-28T10", str(LATITUDE), str(LONGITUDE)):
        assert not any(private in text for text in texts), private

    # More arrives while the dialog is open: it is not part of this report
    await _send(hass, entry, field(903, 1))
    result = await manager.async_configure(result["flow_id"], {})
    assert (result["type"], result["reason"]) == ("abort", "more_data")
    (issue,) = issues(hass, "unknown_data")
    assert issue.translation_placeholders == {"count": "1"}
    manager, result = await choose(hass, issue, "report")
    result = await manager.async_configure(result["flow_id"], {})
    assert result["type"] == "create_entry"
    await _send(hass, entry, field(900, 1) + field(903, 1))
    assert not issues(hass, "unknown_data")


async def test_ignore(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Ignored data stays ignored after a restart. The file disappears with the last account."""
    entry = await add_entry()
    await _send(hass, entry, field(900, 1))
    _, result = await choose(hass, issues(hass, "unknown_data")[0], "ignore")
    assert result["reason"] == "data_ignored"
    assert not issues(hass, "unknown_data")

    await hass.config_entries.async_unload(entry.entry_id)
    del hass.data[unknown_data._HANDLED]
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await _send(hass, entry, field(900, 1))
    assert not issues(hass, "unknown_data")
    await _send(hass, entry, field(901, 1))
    assert issues(hass, "unknown_data")

    stored = Path(hass.config.path(".storage", f"{DOMAIN}.unknown_data"))
    assert await hass.async_add_executor_job(stored.exists)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert not issues(hass, "unknown_data")
    assert not await hass.async_add_executor_job(stored.exists)


async def test_damaged_file(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A damaged file only means that ignored data is reported again."""

    def _damage() -> None:
        """Write nonsense."""
        path = Path(hass.config.path(".storage", f"{DOMAIN}.unknown_data"))
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"version": 1, "minor_version": 1, "key": path.name, "data": {"handled": 5}}))

    await hass.async_add_executor_job(_damage)
    entry = await add_entry()
    await _send(hass, entry, field(900, 1))
    assert issues(hass, "unknown_data")


async def test_option(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """Without the option there is no issue, but the diagnostics still contain the data."""
    entry = await add_entry({"report_unknown_data": False})
    await _send(hass, entry, field(900, 1))
    assert not issues(hass, "unknown_data")
    (vehicle,) = (await async_get_config_entry_diagnostics(hass, entry))["vehicles"]
    assert vehicle["unknown"] == [{"name": "field 900", "kind": "new field (number)", "content": "1"}]
    hass.config_entries.async_update_entry(entry, options={"report_unknown_data": True})
    await hass.async_block_till_done()
    assert issues(hass, "unknown_data")
    hass.config_entries.async_update_entry(entry, options={"report_unknown_data": False})
    await hass.async_block_till_done()
    assert not issues(hass, "unknown_data")


async def test_other_sources(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """New data also comes from pull requests, from sensors and in messages without a vehicle."""
    entry = await add_entry()
    account = entry.runtime_data
    with patch.object(account.rest, "async_get_status", return_value=_status(field(900, 1))):
        await account._async_pull()
    vehicle = account.vehicles[VIN].vehicle
    assert list(vehicle.unknown) == ["proto.VehicleStatusUpdate#900"]
    await server.send(ignitionstate=77)
    await wait_for(lambda: "ignitionstate=77" in vehicle.unknown)
    account._async_message(field(900, 1))
    assert list(account.unknown_data.messages) == ["proto.PushMessage#900"]
    assert issues(hass, "unknown_data")[0].translation_placeholders == {"count": "3"}
    # A longer description replaces a shorter one, without a new issue
    await _send(hass, entry, field(900, "eco mode"))
    assert vehicle.unknown["proto.VehicleStatusUpdate#900"].content == '"eco mode"'
    # Nothing of a vehicle that is not in the account
    await _send(hass, entry, field(999, 1), "W1N0000000T000009")
    assert not any("999" in key for key in vehicle.unknown)


async def test_long_report(hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry) -> None:
    """A link has a limited length, so the rest follows with the next report."""
    entry = await add_entry()
    await _send(hass, entry, b"".join(field(number, "eco mode " * 40) for number in range(900, 940)))
    report = await unknown_data.async_build_report(hass)
    assert len(report.url) <= unknown_data.MAX_URL_LENGTH
    assert 0 < len(report.keys) < 40
    assert "more" in report.url


async def test_error_does_not_stop_a_message(
    hass: HomeAssistant, server: MercedesServer, add_entry: AddEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """The values arrive, even if the check for new data fails."""
    entry = await add_entry()
    account = entry.runtime_data
    with (
        patch.object(unknown_data, "find_in_message", side_effect=ValueError(VIN)),
        patch.object(unknown_data, "find_in_vehicle", side_effect=ValueError(VIN)),
    ):
        await server.send(soc=64)
        await wait_for(lambda: hass.states.get("sensor.zh_1_state_of_charge").state == "64")
        await account._async_pull()
    assert "The check for new data failed: ValueError" in caplog.text
    assert VIN not in caplog.text
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "unknown_data")
