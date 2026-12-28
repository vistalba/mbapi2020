"""Repair issues. Most of them disappear by themselves, some need a decision of the user."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

import probatio

from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, issue_registry as ir

from .api.util import mask_vin
from .const import DOMAIN, URL_REPOSITORY
from .unknown_data import UNKNOWN_DATA, async_build_report, async_count_unknown_data, async_mark_handled

if TYPE_CHECKING:
    from .account import Account
    from .unknown_data import Report

LONG_BLOCK = 24 * 3600
FAILED_RENEWALS = 3

ISSUES = ("long_block", "renewals_fail", "app_version_refused")
VEHICLE_UNASSIGNED = "vehicle_unassigned"


@callback
def async_update_issues(account: Account) -> None:
    """Create the issues that apply now, and delete the others."""
    state = account.budget.state
    active = {
        "long_block": state.block is not None and time.time() - state.block.start >= LONG_BLOCK,
        "renewals_fail": state.failed_renewals >= FAILED_RENEWALS,
        "app_version_refused": account.app_version.refused,
    }
    for name, is_active in active.items():
        issue_id = f"{name}_{account.entry.entry_id}"
        if not is_active:
            ir.async_delete_issue(account.hass, DOMAIN, issue_id)
            continue
        ir.async_create_issue(
            account.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=name,
            translation_placeholders={"account": account.entry.title},
            learn_more_url=URL_REPOSITORY,
        )
    _async_update_unassigned(account)


@callback
def _async_update_unassigned(account: Account) -> None:
    """Ask what to do with the devices of the vehicles the account does not have any more."""
    registry = dr.async_get(account.hass)
    for vin, vehicle in account.unassigned.items():
        device = registry.async_get(vehicle.device_id)
        if device is None or device.disabled:
            # Whoever disables a device has already decided to keep it
            async_delete_unassigned_issue(account.hass, account.entry.entry_id, vehicle.device_id)
            continue
        ir.async_create_issue(
            account.hass,
            DOMAIN,
            # Without the VIN, because the list of the issues is stored
            _unassigned_issue_id(account.entry.entry_id, device.id),
            data={"entry_id": account.entry.entry_id, "device_id": device.id},
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=VEHICLE_UNASSIGNED,
            translation_placeholders={
                "name": device.name_by_user or device.name or mask_vin(vin),
                "account": account.entry.title,
            },
        )


def _unassigned_issue_id(entry_id: str, device_id: str) -> str:
    """Return the issue for the device of a vehicle."""
    return f"{VEHICLE_UNASSIGNED}_{entry_id}_{device_id}"


@callback
def async_delete_unassigned_issue(hass: HomeAssistant, entry_id: str, device_id: str) -> None:
    """Delete the issue for the device of a vehicle."""
    ir.async_delete_issue(hass, DOMAIN, _unassigned_issue_id(entry_id, device_id))


@callback
def async_delete_issues(hass: HomeAssistant, entry_id: str, *, unassigned: bool = False) -> None:
    """Delete the issues of an entry.

    The ones for unassigned vehicles stay when the entry is only unloaded. Otherwise Home Assistant would forget
    that the user ignores them.
    """
    for name in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, f"{name}_{entry_id}")
    if unassigned:
        prefix = _unassigned_issue_id(entry_id, "")
        for domain, issue_id in list(ir.async_get(hass).issues):
            if domain == DOMAIN and issue_id.startswith(prefix):
                ir.async_delete_issue(hass, DOMAIN, issue_id)


class VehicleUnassignedFlow(RepairsFlow):
    """Delete the device of a vehicle the account does not have any more, or keep it.

    Home Assistant has no button to ignore an issue with a dialog, so the dialog offers it.
    """

    def __init__(self, entry_id: str, device_id: str) -> None:
        """Initialize."""
        self._entry_id = entry_id
        self._device_id = device_id

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Let the user choose."""
        return self.async_show_menu(
            step_id="init", menu_options=["delete", "keep"], description_placeholders=self._placeholders()
        )

    async def async_step_delete(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Delete the device after a confirmation."""
        if user_input is None:
            return self.async_show_form(
                step_id="delete", data_schema=probatio.Schema({}), description_placeholders=self._placeholders()
            )
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None or entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="account_not_loaded")
        account: Account = entry.runtime_data
        vin = next((vin for vin, lost in account.unassigned.items() if lost.device_id == self._device_id), None)
        if vin is None:
            # With the issue, the account was just started and has not confirmed yet that the vehicle is missing
            reason = "account_not_loaded" if self._find_issue() is not None else "vehicle_is_back"
            return self.async_abort(reason=reason)
        account.async_delete_unassigned(vin)
        return self.async_create_entry(title="", data={})

    async def async_step_keep(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Ignore the issue. The dialog has to end with an abort, because any other end deletes the issue."""
        if (issue := self._find_issue()) is None:
            return self.async_abort(reason="vehicle_is_back")
        ir.async_ignore_issue(self.hass, DOMAIN, issue.issue_id, True)
        return self.async_abort(reason="device_kept")

    def _find_issue(self) -> ir.IssueEntry | None:
        """Return the issue, None if the vehicle is back or its device was deleted."""
        issue_id = _unassigned_issue_id(self._entry_id, self._device_id)
        issue = ir.async_get(self.hass).async_get_issue(DOMAIN, issue_id)
        return issue if issue is not None and issue.active else None

    def _placeholders(self) -> dict[str, str]:
        """Return the names in the texts."""
        issue = self._find_issue()
        return dict(issue.translation_placeholders or {}) if issue else {"name": "-", "account": "-"}


class UnknownDataFlow(RepairsFlow):
    """Show the new data of the vehicles, with a link that carries it to GitHub. Nothing is sent from here."""

    _report: Report | None = None

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Let the user choose."""
        count = async_count_unknown_data(self.hass)
        return self.async_show_menu(
            step_id="init", menu_options=["report", "ignore"], description_placeholders={"count": str(count)}
        )

    async def async_step_report(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Show the report and the link. Confirming the dialog means that it is done."""
        if user_input is not None and self._report is not None:
            await async_mark_handled(self.hass, self._report.keys)
            if async_count_unknown_data(self.hass):
                # The end of the dialog would delete the issue, but there is more
                return self.async_abort(reason="more_data")
            return self.async_create_entry(title="", data={})
        # It is kept, because more data can arrive while the dialog is open
        self._report = await async_build_report(self.hass)
        return self.async_show_form(
            step_id="report",
            data_schema=probatio.Schema({}),
            description_placeholders={
                "data": self._report.data,
                "vehicle": self._report.vehicle,
                "report_url": self._report.url,
                "existing_url": self._report.existing_url,
            },
        )

    async def async_step_ignore(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Remember the data as ignored."""
        await async_mark_handled(self.hass)
        return self.async_abort(reason="data_ignored")


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None) -> RepairsFlow:
    """Return the dialog of an issue."""
    if issue_id.startswith(VEHICLE_UNASSIGNED) and data:
        return VehicleUnassignedFlow(str(data["entry_id"]), str(data["device_id"]))
    if issue_id == UNKNOWN_DATA:
        return UnknownDataFlow()
    return ConfirmRepairFlow()
