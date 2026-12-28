"""Repair issues for problems the user can do something about. They disappear by themselves."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN, URL_REPOSITORY

if TYPE_CHECKING:
    from .account import Account

LONG_BLOCK = 24 * 3600
FAILED_RENEWALS = 3

ISSUES = ("long_block", "renewals_fail", "app_version_refused")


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


@callback
def async_delete_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the issues of an entry."""
    for name in ISSUES:
        ir.async_delete_issue(hass, DOMAIN, f"{name}_{entry_id}")
