"""New data of the vehicles, as an issue and as a report the user can check and send.

Nothing is sent by the integration. The issue shows exactly what a link to a prepared issue on GitHub contains.
The findings are kept in memory, because the next message of the vehicle brings them again. Only what the user has
reported or ignored is stored.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
import logging
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from homeassistant.const import CONF_REGION, __version__ as HA_VERSION
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_integration
from homeassistant.util.hass_dict import HassKey

from .api.model import Vehicle
from .api.unknown import Finding, Privacy, find_in_message, find_in_vehicle, value_without_name, without_duplicates
from .const import DOMAIN

if TYPE_CHECKING:
    from .account import Account

LOGGER = logging.getLogger(__name__)

UNKNOWN_DATA = "unknown_data"
_HANDLED: HassKey[set[str]] = HassKey(f"{DOMAIN}_{UNKNOWN_DATA}")

# The template is on the default branch of the repository
REPORT_TEMPLATE = "unknown_data.yml"
REPORT_TITLE = "New data"
# GitHub refuses an address above about 8 KB, browsers can be stricter
MAX_URL_LENGTH = 6500
MAX_CONTENT_LENGTH = 200


@dataclass(frozen=True, slots=True)
class Report:
    """What the user gets to see, and the link that carries exactly this to GitHub."""

    keys: frozenset[str]
    data: str
    vehicle: str
    url: str
    existing_url: str


class AccountUnknownData:
    """Find the new data in the messages of an account. An error here never stops a message."""

    def __init__(self, account: Account) -> None:
        """Initialize."""
        self._account = account
        self.messages: dict[str, Finding] = {}

    @callback
    def async_check_message(self, message: Any) -> None:
        """Look for new data in a message of the connection."""
        try:
            general, by_vehicle = find_in_message(message, self._privacy())
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("The check for new data failed: %s", type(err).__name__)
            return
        is_new = _add(self.messages, general)
        for vin, findings in by_vehicle.items():
            if (coordinator := self._account.find(vin)) is not None:
                is_new |= _add(coordinator.vehicle.unknown, findings)
        if is_new:
            async_update_unknown_data(self._account.hass)

    @callback
    def async_check_status(self, vehicle: Vehicle, status: Any) -> None:
        """Look for new data in the answer to a pull request."""
        try:
            findings = find_in_vehicle(status, self._privacy())
        except Exception as err:  # noqa: BLE001
            LOGGER.debug("The check for new data failed: %s", type(err).__name__)
            return
        if _add(vehicle.unknown, findings):
            async_update_unknown_data(self._account.hass)

    @callback
    def async_add_value(self, vehicle: Vehicle, attribute: str, value: Any) -> None:
        """Note a value that a sensor has no name for."""
        if _add(vehicle.unknown, [value_without_name(attribute, value, self._privacy())]):
            async_update_unknown_data(self._account.hass)

    def _privacy(self) -> Privacy:
        """Return the rules for all vehicles of the account."""
        account = self._account
        vehicles = [coordinator.vehicle for coordinator in account.vehicles.values()]
        identifiers = {*account.excluded, *account.unassigned}
        coordinates = []
        for vehicle in vehicles:
            identifiers |= {vehicle.vin, vehicle.fin, vehicle.plate}
            coordinates += [vehicle.number(name) for name in ("positionLat", "positionLong")]
        return Privacy(identifiers, [value for value in coordinates if value is not None])


def _add(known: dict[str, Finding], findings: Iterable[Finding]) -> bool:
    """Add findings, True if one was not known."""
    is_new = False
    for finding in findings:
        before = known.get(finding.key)
        is_new |= before is None
        # A new field often arrives without a value first
        if before is None or len(finding.content) > len(before.content):
            known[finding.key] = finding
    return is_new


async def async_load_unknown_data(hass: HomeAssistant) -> None:
    """Load what the user has already reported or ignored."""
    if _HANDLED in hass.data:
        return
    stored = await _store(hass).async_load()
    handled = stored.get("handled") if isinstance(stored, dict) else None
    # Another account can have loaded it in the meantime
    hass.data.setdefault(_HANDLED, {str(key) for key in handled} if isinstance(handled, list) else set())


async def async_remove_unknown_data(hass: HomeAssistant) -> None:
    """Delete everything after the last account is gone."""
    hass.data.pop(_HANDLED, None)
    await _store(hass).async_remove()


def _store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """Return the file for all accounts."""
    return Store(hass, 1, f"{DOMAIN}.{UNKNOWN_DATA}", private=True, atomic_writes=True)


def _pending(hass: HomeAssistant, without: str | None = None) -> Iterator[tuple[Finding, str]]:
    """Return what the user has neither reported nor ignored, with a description of the vehicle."""
    handled = hass.data.get(_HANDLED, set())
    seen: set[str] = set()
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        account: Account = entry.runtime_data
        if entry.entry_id == without or not account.report_unknown_data:
            continue
        region = f"region {entry.data[CONF_REGION]}"
        sources = [(account.unknown_data.messages, region)]
        sources += [
            (coordinator.vehicle.unknown, f"{_describe(coordinator.vehicle)}, {region}")
            for coordinator in account.vehicles.values()
        ]
        for findings, vehicle in sources:
            for finding in without_duplicates(findings.values()):
                if finding.key not in handled and finding.key not in seen:
                    seen.add(finding.key)
                    yield finding, vehicle


@callback
def async_count_unknown_data(hass: HomeAssistant) -> int:
    """Return how much new data waits for the user."""
    return len(list(_pending(hass)))


@callback
def async_update_unknown_data(hass: HomeAssistant, *, without: str | None = None) -> None:
    """Create or delete the issue. An entry that is being unloaded does not count any more."""
    count = len(list(_pending(hass, without)))
    if not count:
        ir.async_delete_issue(hass, DOMAIN, UNKNOWN_DATA)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        UNKNOWN_DATA,
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key=UNKNOWN_DATA,
        translation_placeholders={"count": str(count)},
    )


async def async_mark_handled(hass: HomeAssistant, keys: Iterable[str] | None = None) -> None:
    """Remember what was reported or ignored, without keys all of it. Only other new data creates an issue again."""
    handled = hass.data.setdefault(_HANDLED, set())
    handled.update(keys if keys is not None else {finding.key for finding, _ in _pending(hass)})
    await _store(hass).async_save({"handled": sorted(handled)})
    async_update_unknown_data(hass)


async def async_build_report(hass: HomeAssistant) -> Report:
    """Return the report, with as many findings as fit into a link. The others follow with the next one."""
    integration = await async_get_integration(hass, DOMAIN)
    versions = f"{DOMAIN} {integration.version}, Home Assistant {HA_VERSION}"
    pending = list(_pending(hass))
    while True:
        report = _build_report(pending, versions, str(integration.issue_tracker))
        if len(report.url) <= MAX_URL_LENGTH or len(pending) <= 1:
            return report
        pending = pending[:-1]


def _build_report(pending: list[tuple[Finding, str]], versions: str, issue_tracker: str) -> Report:
    """Return the report of some findings."""
    findings = [finding for finding, _ in pending]
    rows = (f"| {_cell(item.name)} | {item.kind} | {_cell(item.content)} |" for item in findings)
    data = "\n".join(["| Field | What is new | Content |", "|---|---|---|", *rows])
    vehicle = "\n".join(f"- {line}" for line in (*dict.fromkeys(vehicle for _, vehicle in pending), versions))
    names = [f"{item.name} = {item.content}" if item.is_value else item.name for item in findings]
    title = f"{REPORT_TITLE}: {', '.join(names[:3])}" + (f" and {len(names) - 3} more" if len(names) > 3 else "")
    query = {"template": REPORT_TEMPLATE, "title": title, "vehicle": vehicle, "data": data}
    search = {"q": f'is:issue in:title "{REPORT_TITLE}"'}
    return Report(
        frozenset(item.key for item in findings),
        data,
        vehicle,
        f"{issue_tracker}/new?{urlencode(query, quote_via=quote)}",
        f"{issue_tracker}?{urlencode(search, quote_via=quote)}",
    )


def _describe(vehicle: Vehicle) -> str:
    """Return the type and the software of a vehicle, nothing that tells which one it is."""
    parts = [vehicle.model or "unknown model"]
    for name, key in (
        ("type", "baumuster"),
        ("model year code", "modelYearCode"),
        ("architecture", "starArchitecture"),
        ("head unit", "headUnitType"),
        ("software", "headUnitSoftwareVersionRaw"),
        ("system", "mbOsVersion"),
        ("connection", "tcuType"),
    ):
        if value := vehicle.info.get(key):
            parts.append(f"{name} {value}")
    return ", ".join(parts)


def _cell(text: str) -> str:
    """Return a text as code in the cell of a table."""
    if len(text) > MAX_CONTENT_LENGTH:
        text = f"{text[:MAX_CONTENT_LENGTH]}..."
    return "`" + re.sub(r"[`|<>\\\s]+", " ", text) + "`"
