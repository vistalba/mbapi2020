"""The values of the charge inlet coupler can be translated."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .conftest import REPO_ROOT, SYNTH_VIN, make_client
from .fixtures.build import build_vehicle_status_updates

VALUES = {
    "PLUGGED": "plugged",
    "VEHICLE_PLUGGED": "vehicle_plugged",
    "VEHICLE_NOT_PLUGGED": "vehicle_not_plugged",
    "DEFECT": "defect",
}


@pytest.mark.parametrize(("name", "expected"), VALUES.items())
def test_value(name: str, expected: str) -> None:
    """A value is a valid translation key, without spaces."""
    client = make_client()
    message = build_vehicle_status_updates()
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.full_update = True
    update.charge_inlets.metadata.timestamp.seconds = 1798288384
    inlet = update.charge_inlets.value.add()
    states = inlet.DESCRIPTOR.fields_by_name["coupler_state"].enum_type.values_by_name
    inlet.coupler_state = states[f"CHARGE_INLETS_COUPLER_STATE_{name}"].number
    client._process_vehicle_status_updates(message)

    assert client.cars[SYNTH_VIN].electric.chargeinletcoupler.value == expected


@pytest.mark.parametrize("language", ["en", "de"])
def test_every_value_has_a_text(language: str) -> None:
    """The texts cover all values the integration returns."""
    path = Path(REPO_ROOT, "custom_components", "mbapi2020", "translations", f"{language}.json")
    entity = json.loads(path.read_text(encoding="utf-8"))["entity"]["sensor"]["chargeinletcoupler"]

    assert set(entity["state"]) == set(VALUES.values())
