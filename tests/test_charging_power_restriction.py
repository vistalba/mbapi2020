"""The reasons for a limited charging power, an attribute of the charging power limit."""

from __future__ import annotations

import pytest

from .conftest import SYNTH_VIN, make_client
from .fixtures.build import build_vehicle_status_updates


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        ([8], "STATE_OF_CHARGE_TOO_HIGH"),
        ([9, 5], "BATTERY_TEMPERATURE_TOO_LOW, REDUCED_DUE_TO_CHARGING_INFRASTRUCTURE"),
        # A reason that is not in the message definition arrives as a number
        ([8, 99], "STATE_OF_CHARGE_TOO_HIGH, 99"),
    ],
)
def test_reasons(reasons: list[int], expected: str) -> None:
    """The reasons are listed by name, and an unknown one does not stop the rest of the message."""
    client = make_client()
    message = build_vehicle_status_updates()
    update = message.vehicle_status_updates.vehicle_status_updates[SYNTH_VIN]
    update.full_update = True
    update.charging_power_restriction.metadata.timestamp.seconds = 1798288384
    update.charging_power_restriction.value.extend(reasons)
    update.selected_charge_program.metadata.timestamp.seconds = 1798288384
    update.selected_charge_program.value = 9
    client._process_vehicle_status_updates(message)

    electric = client.cars[SYNTH_VIN].electric
    assert electric.chargingPowerRestriction.value == expected
    assert electric.selectedChargeProgram.value == 9
