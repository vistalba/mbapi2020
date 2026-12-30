"""Tests of the connection control with simulated time."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from zoneinfo import ZoneInfo

import pytest

from custom_components.mb_connect.api.budget import Action, Budget, BudgetState, quiet_end
from custom_components.mb_connect.api.errors import (
    AuthError,
    CommandError,
    NotConnectedError,
    RateLimitedError,
    TemporaryError,
)
from custom_components.mb_connect.api.records import Records
from custom_components.mb_connect.api.supervisor import State

from .simulation import DAY, HOUR, START, Account, HandshakeRefusedError, Service, simulate, steady


def longest_gap(account: Account) -> float:
    """Return the longest time between two connections."""
    records = [record for record in account.records.connections if record.get("result") == "connected"]
    return max(
        after["opened"] - before["end"] for before, after in zip(records, records[1:], strict=False) if "end" in before
    )


@simulate
async def test_14_days_with_password() -> None:
    """The integration never gets an HTTP 429 and needs few handshakes."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(14 * DAY)

    assert service.refused == []
    assert service.most_open == 1
    assert len(service.handshakes) <= 14 * 120
    # Only the quiet time interrupts the live data
    assert 5.5 * HOUR < longest_gap(account) < 6.1 * HOUR
    assert all(len(hours) <= 18 for hours in service.days.values())
    # Midnight in Zurich is 22:00 UTC in October
    assert all(pull % DAY >= 22 * HOUR or pull % DAY <= 4.1 * HOUR for pull in account.pulls)
    assert len(account.pulls) > 14 * 5 * 12
    for start in range(0, 13 * DAY, HOUR):
        assert sum(1 for login in service.logins if START + start <= login < START + start + DAY) <= 4
    assert 14 <= len(service.logins) <= 28
    await account.supervisor.async_stop()
    assert service.open == []


@simulate
async def test_14_days_without_password() -> None:
    """Planned pauses avoid an HTTP 429 and stay at the same time of the day."""
    service = Service()
    account = Account(service, password=False)
    account.supervisor.start()
    await asyncio.sleep(14 * DAY)

    assert service.refused == []
    assert service.logins == []
    pauses = [decision for decision in account.records.decisions if decision["request"] == "pause"]
    assert 13 <= len(pauses) <= 15
    for pause in pauses:
        assert 7 * HOUR + 300 <= pause["until"] - pause["time"] <= 9 * HOUR + 300
        # Midnight in Zurich is 22:00 UTC in October
        assert pause["until"] % DAY == pytest.approx(5 * HOUR + 300, abs=30)
    assert len(account.pulls) > 14 * 7 * 12
    await account.supervisor.async_stop()


@simulate
async def test_hold_a_silent_connection() -> None:
    """A parked vehicle that sends nothing is no reason to close the connection."""
    service = Service(close_after=30 * DAY)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(2 * DAY)
    assert len(service.handshakes) == 1
    assert account.budget.used == 1
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_dead_line() -> None:
    """A dead line is given up after 60 seconds at the latest."""
    service = Service(close_after=30 * DAY)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(100)
    service.open[0].dead = True
    service.answers_pings = False
    await asyncio.sleep(60)
    assert account.supervisor.last_close == "client no_answer_to_ping"
    await account.supervisor.async_stop()


@simulate
async def test_service_without_answers_to_pings() -> None:
    """A service that never answers pings does not lose the connection."""
    service = Service(close_after=30 * DAY, answers_pings=False)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(DAY)
    assert len(service.handshakes) == 1
    await account.supervisor.async_stop()


@simulate
async def test_quick_reconnect() -> None:
    """After a good connection the next handshake follows within 10 seconds."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(DAY)
    records = account.records.connections
    delays = [
        after["time"] - before["end"]
        for before, after in zip(records, records[1:], strict=False)
        # Without the quiet time from 22:00 to 04:00 UTC
        if after["trigger"] == "closed" and 4.1 * HOUR < after["time"] % DAY < 22 * HOUR
    ]
    assert delays
    assert max(delays) <= 10
    await account.supervisor.async_stop()


@simulate
async def test_growing_delay() -> None:
    """The delay between failed attempts grows up to 15 minutes, and there are at most 20 in an hour."""
    service = Service(down_until=START + 6 * HOUR)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(6 * HOUR + 17 * 60)
    delays = [b - a for a, b in zip(service.handshakes, service.handshakes[1:], strict=False)]
    assert delays[0] < 45
    assert 11 * 60 < max(delays) <= 15 * 60 + 30
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_short_connections() -> None:
    """Connections that end at once are treated like failures."""
    service = Service(close_after=1)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(HOUR)
    assert len(service.handshakes) <= 12
    await account.supervisor.async_stop()


@simulate
async def test_handshakes_per_hour() -> None:
    """There are never more than 20 handshakes in an hour, also with commands."""
    service = Service(close_after=1)
    account = Account(service)
    account.supervisor.start()
    for _ in range(100):
        await asyncio.sleep(60)
        try:
            await account.supervisor.async_send(b"command")
        except CommandError as err:
            assert err.key == "no_connection"  # noqa: PT017
    hours: dict[int, int] = {}
    for handshake in service.handshakes:
        hours[int(handshake // HOUR)] = hours.get(int(handshake // HOUR), 0) + 1
    assert max(hours.values()) == 20
    await account.supervisor.async_stop()


@simulate
async def test_block_is_ended_by_a_login() -> None:
    """The first HTTP 429 leads to exactly one login, live data comes back."""
    service = Service(limit=12)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(13 * HOUR)
    assert len(service.refused) == 1
    assert len(service.logins) == 1
    assert account.supervisor.is_connected
    block = account.records.blocks[0]
    assert block["ended_by"] == "login"
    assert block["duration"] < 30
    assert block["counts"]["used_since_login"] == 12
    assert account.records.assumptions()["limit_is_18_hours"] == "refuted"
    assert account.records.assumptions()["login_starts_new_count"] == "supported"
    await account.supervisor.async_stop()


@simulate
async def test_block_that_a_login_does_not_end() -> None:
    """After one login the attempts follow after 30 minutes, then hourly, and shortly after midnight."""
    service = Service(faults=[RateLimitedError("429", step="handshake", status=429) for _ in range(9)])
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(5)
    assert account.supervisor.state is State.BLOCKED
    await asyncio.sleep(9 * HOUR)
    assert len(service.logins) == 1
    delays = [b - a for a, b in zip(service.handshakes, service.handshakes[1:], strict=False)]
    assert delays[0] < 5
    assert delays[1] == pytest.approx(30 * 60, abs=5)
    assert all(delay == pytest.approx(60 * 60, abs=5) for delay in delays[2:7])
    assert account.supervisor.is_connected
    block = account.records.blocks[0]
    assert len(account.records.blocks) == 1
    assert len(block["attempts"]) == 9
    assert block["logins"][0]["result"] == "ok"
    # Values were requested meanwhile
    assert len(account.pulls) > 80
    await account.supervisor.async_stop()


@simulate
async def test_block_at_midnight() -> None:
    """An attempt follows shortly after 00:00 UTC."""
    service = Service(faults=[RateLimitedError("429", step="handshake", status=429) for _ in range(99)])
    account = Account(service, pause_hour=12)
    account.supervisor.start()
    await asyncio.sleep(16 * HOUR)
    assert any(60 <= attempt % DAY <= 300 for attempt in service.handshakes)
    await account.supervisor.async_stop()


@simulate
async def test_block_with_waiting_time() -> None:
    """A longer waiting time of Mercedes-Benz is respected."""
    service = Service(faults=[RateLimitedError("429", step="handshake", status=429, retry_after=3 * HOUR)])
    account = Account(service, password=False)
    account.supervisor.start()
    await asyncio.sleep(2.9 * HOUR)
    assert len(service.handshakes) == 1
    with pytest.raises(CommandError) as info:
        await account.supervisor.async_send(b"command")
    assert info.value.key == "connection_blocked"
    assert info.value.placeholders == {"until": "13:20"}
    await asyncio.sleep(0.2 * HOUR)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_restart_keeps_the_count() -> None:
    """A restart continues with the stored hours, also after a crash."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(9.5 * HOUR)
    assert account.budget.used == 10
    # What was on the disk when the process was killed
    stored = json.loads(json.dumps(account.stored[-1]))
    await account.supervisor.async_stop()

    again = Account(service, state=BudgetState.from_dict(stored))
    assert again.budget.used == 10
    again.supervisor.start()
    await asyncio.sleep(HOUR)
    assert again.budget.used == 11
    await again.supervisor.async_stop()


@simulate
async def test_restart_during_a_pause() -> None:
    """A pause continues with its original end."""
    service = Service()
    account = Account(service, password=False, pause_hour=12)
    account.supervisor.start()
    # 12:00 in Zurich is 10:00 UTC
    await asyncio.sleep(2 * HOUR)
    assert account.supervisor.state is State.PAUSED
    end = account.budget.state.pause_until
    await account.supervisor.async_stop()

    again = Account(service, password=False, pause_hour=12, state=BudgetState.from_dict(account.budget.state.as_dict()))
    again.supervisor.start()
    await asyncio.sleep(1)
    assert again.supervisor.state is State.PAUSED
    assert again.budget.state.pause_until == end
    with pytest.raises(CommandError) as info:
        await again.supervisor.async_send(b"command")
    assert info.value.key == "connection_paused"
    await asyncio.sleep(end - service.true_time + 10)
    assert again.supervisor.is_connected
    assert again.budget.used == 1
    await again.supervisor.async_stop()


@simulate
async def test_renewal_with_temporary_error() -> None:
    """A login that is not possible leads to a pause, the next one follows after an hour."""
    service = Service(login_faults=[TemporaryError("down", step="authorize", status=503)] * 4)
    account = Account(service)
    account.vehicles = "driving"
    account.supervisor.start()
    await asyncio.sleep(15.5 * HOUR)
    assert account.budget.used == 16
    await asyncio.sleep(0.4 * HOUR)
    assert account.supervisor.state is State.PAUSED
    assert len(service.logins) == 1
    assert account.sign_in == []
    await asyncio.sleep(3.2 * HOUR)
    assert len(service.logins) == 4
    # The daily number of logins is reached, so the pause ends the count
    await asyncio.sleep(4 * HOUR)
    assert len(service.logins) == 4
    assert account.supervisor.is_connected
    assert service.refused == []
    await account.supervisor.async_stop()


@simulate
async def test_renewal_waits_for_a_drive() -> None:
    """The session is not renewed during a drive before it is necessary."""
    service = Service()
    account = Account(service)
    account.vehicles = "driving"
    account.supervisor.start()
    await asyncio.sleep(15.5 * HOUR)
    assert service.logins == []
    await asyncio.sleep(0.6 * HOUR)
    assert len(service.logins) == 1
    assert account.budget.used == 1
    await account.supervisor.async_stop()


@simulate
async def test_renewal_with_rejected_password() -> None:
    """The user is asked once, requests continue."""
    service = Service(login_faults=[AuthError("no", step="password", status=401, codes=("invalid",))])
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(20 * HOUR)
    assert len(account.sign_in) == 1
    assert len(service.logins) == 1
    assert account.supervisor.state is State.SIGN_IN_REQUIRED
    assert account.supervisor.next_action == "sign-in by the user"
    assert len(account.pulls) > 12
    with pytest.raises(CommandError) as info:
        await account.supervisor.async_send(b"command")
    assert info.value.key == "connection_sign_in_required"
    await account.supervisor.async_stop()


@pytest.mark.parametrize("password", [True, False])
def test_lost_session(password: bool) -> None:
    """A session that Mercedes-Benz ended is replaced, or the user is asked."""

    @simulate
    async def _test() -> None:
        service = Service()
        account = Account(service, password=password)
        account.auth.token_fault = AuthError("invalid_grant", step="refresh", status=400)
        account.supervisor.start()
        await asyncio.sleep(HOUR)
        assert account.supervisor.is_connected is password
        assert len(account.sign_in) == (0 if password else 1)
        assert len(service.logins) == (1 if password else 0)
        await account.supervisor.async_stop()

    _test()


@simulate
async def test_lost_session_without_a_login_left() -> None:
    """The integration waits if it has made too many logins."""
    service = Service(login_faults=[TemporaryError("down", step="authorize")] * 2)
    account = Account(service)
    account.auth.token_fault = AuthError("invalid_grant", step="refresh", status=400)
    account.supervisor.start()
    await asyncio.sleep(0.9 * HOUR)
    assert len(service.logins) == 1
    assert account.supervisor.state is State.WAITING
    await asyncio.sleep(2.2 * HOUR)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_token_error_is_temporary() -> None:
    """An unreachable login service does not ask for credentials."""
    service = Service()
    account = Account(service)
    account.auth.token_fault = TemporaryError("down", step="refresh")
    account.supervisor.start()
    await asyncio.sleep(HOUR)
    assert account.sign_in == []
    assert service.handshakes == []
    account.auth.token_fault = None
    await asyncio.sleep(16 * 60)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_refused_handshake() -> None:
    """A refused token is refreshed once, a session that is always refused is replaced."""
    refused = HandshakeRefusedError("401", step="handshake", status=401)
    service = Service(faults=[refused])
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(10)
    assert account.auth.refreshes == 1
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()

    service = Service(faults=[refused] * 3)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(120)
    assert len(service.logins) == 1
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@pytest.mark.parametrize(
    ("fault", "logins"), [(AuthError("no", step="refresh"), 1), (TemporaryError("down", step="refresh"), 0)]
)
def test_refused_handshake_with_failing_refresh(fault: Exception, logins: int) -> None:
    """A failing refresh after a refused handshake is handled by its kind."""

    @simulate
    async def _test() -> None:
        service = Service(faults=[HandshakeRefusedError("401", step="handshake", status=401)])
        account = Account(service)
        account.supervisor.start()
        await asyncio.sleep(0.1)
        account.auth.token_fault = fault
        await asyncio.sleep(5)
        assert len(service.logins) == logins
        await account.supervisor.async_stop()

    _test()


@simulate
async def test_pull_mode() -> None:
    """Values are requested after 2 minutes without a connection, then every 5 minutes, until live data is back."""
    service = Service(down_until=START + HOUR)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(HOUR + 16 * 60)
    assert account.pulls[0] - START == pytest.approx(120, abs=1)
    assert account.pulls[1] - account.pulls[0] == pytest.approx(300, abs=1)
    assert account.supervisor.is_connected
    number = len(account.pulls)
    await asyncio.sleep(HOUR)
    assert len(account.pulls) == number
    await account.supervisor.async_stop()


@simulate
async def test_pull_mode_with_errors() -> None:
    """HTTP 429 doubles the interval up to an hour, a success resets it."""
    service = Service(down_until=START + 30 * DAY)
    account = Account(service)
    refused = RateLimitedError("429", step="status", status=429)
    account.pull_faults = [refused, refused, refused, refused, refused, TemporaryError("down"), ValueError("bug")]
    account.supervisor.start()
    await asyncio.sleep(10 * HOUR)
    calls = account.pull.await_count
    assert account.records.refusals[0]["service"] == "status"
    assert len(account.records.refusals) == 5
    # 10, 20, 40, 60, 60 minutes, then two errors at the same interval
    assert account.pulls[0] - START == pytest.approx(120 + (10 + 20 + 40 + 60 * 4) * 60, abs=5)
    assert account.pulls[1] - account.pulls[0] == pytest.approx(300, abs=1)
    assert calls == len(account.pulls) + 7
    await account.supervisor.async_stop()


@simulate
async def test_pull_mode_with_lost_session() -> None:
    """A session that ended during a pause is replaced."""
    service = Service(down_until=START + HOUR)
    account = Account(service, password=False)
    account.pull_faults = [AuthError("no", step="refresh")]
    account.supervisor.start()
    await asyncio.sleep(1000)
    assert len(account.sign_in) == 1
    account.supervisor.sign_in_lost(AuthError("again"))
    assert len(account.sign_in) == 1
    await account.supervisor.async_stop()


@simulate
async def test_command_connects() -> None:
    """A command ends the waiting time after a failure."""
    service = Service(down_until=START + 600)
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(620)
    assert not account.supervisor.is_connected
    started = steady()
    await account.supervisor.async_send(b"command")
    assert steady() - started < 15
    assert service.open[0].sent[-1] == b"command"
    assert account.records.connections[-1]["trigger"] == "command"
    await account.supervisor.async_stop()


@simulate
async def test_command_without_connection() -> None:
    """A command fails after 15 seconds and is not sent later."""
    service = Service(down_until=START + 600)
    account = Account(service)
    account.supervisor.start()
    with pytest.raises(CommandError) as info:
        await account.supervisor.async_send(b"command")
    assert info.value.key == "no_connection"
    await asyncio.sleep(1000)
    if service.open:
        assert b"command" not in service.open[0].sent
    await account.supervisor.async_stop()


@simulate
async def test_command_on_lost_connection() -> None:
    """A command on a connection that just broke fails."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(5)

    async def _send(data: bytes) -> None:
        raise NotConnectedError("lost")

    service.open[0].send = _send  # type: ignore[method-assign]
    with pytest.raises(CommandError) as info:
        await account.supervisor.async_send(b"command")
    assert info.value.key == "no_connection"
    await account.supervisor.async_stop()


@simulate
async def test_unreadable_message() -> None:
    """An unreadable message is skipped, the connection stays."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(5)
    service.open[0]._events.append(b"unreadable")  # noqa: SLF001
    await asyncio.sleep(60)
    assert account.supervisor.unreadable == 1
    assert account.supervisor.is_connected
    assert len(service.handshakes) == 1
    await account.supervisor.async_stop()


@simulate
async def test_clock_jump() -> None:
    """A jump of the system clock does not make the count smaller."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(5 * HOUR)
    used = account.budget.used
    service.clock_jump = 9 * HOUR
    await asyncio.sleep(0.5 * HOUR)
    assert account.budget.used >= used
    service.clock_jump = -9 * HOUR
    await asyncio.sleep(0.5 * HOUR)
    assert account.budget.used >= used
    await account.supervisor.async_stop()


@simulate
async def test_unexpected_error() -> None:
    """An error in the integration does not end the connection control."""
    service = Service()
    service.faults = [ValueError("bug")]  # type: ignore[list-item]
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(16 * 60)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_end_of_the_hour() -> None:
    """A handshake in the last seconds of an hour waits for the next one."""
    service = Service()
    account = Account(service)
    await asyncio.sleep(40 * 60 - 2)
    account.supervisor.start()
    await asyncio.sleep(10)
    assert service.handshakes[0] % HOUR < 10
    await account.supervisor.async_stop()


def _block(service: Service, days: float) -> Records:
    """Return the records after some days with another rule."""
    records = []

    @simulate
    async def _test() -> None:
        account = Account(service)
        records.append(account.records)
        account.supervisor.start()
        await asyncio.sleep(days * DAY)
        await account.supervisor.async_stop()

    _test()
    return records[0]


def test_other_rules_are_visible() -> None:
    """The counts at an HTTP 429 show which rule Mercedes-Benz uses."""
    # A limit in a sliding day: all hours of the day, although the session has fewer
    counts = _block(Service(rule="day"), 2).blocks[0]["counts"]
    assert counts["used_24h"] == 18
    assert counts["used_since_login"] < 18

    # The same count for all sessions of a device: the login does not help
    records = _block(Service(rule="device"), 2)
    counts = records.blocks[0]["counts"]
    assert counts["used_all_sessions_since_pause"] == 18
    assert counts["used_since_login"] < 18
    assert records.assumptions()["login_starts_new_count"] == "refuted"

    # A lower limit
    records = _block(Service(limit=12), 1)
    assert records.blocks[0]["counts"]["used_since_login"] == 12
    assert records.assumptions()["limit_is_18_hours"] == "refuted"


@pytest.mark.parametrize("zone", ["Europe/Zurich", "Asia/Kolkata", "America/Los_Angeles", "Pacific/Auckland"])
@pytest.mark.parametrize("hour", [0, 5, 12, 23])
def test_day_limit_in_all_time_zones(zone: str, hour: int) -> None:
    """The quiet time avoids the limit of a day, wherever it is and also when the clocks change."""

    @simulate
    async def _test() -> None:
        service = Service()
        account = Account(service, pause_hour=hour, zone=zone)
        account.supervisor.start()
        await asyncio.sleep(35 * DAY)
        assert service.refused == []
        assert max(len(hours) for hours in service.days.values()) <= 19
        await account.supervisor.async_stop()

    _test()


@simulate
async def test_command_in_the_quiet_time() -> None:
    """A command opens the connection, afterwards it rests again."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    # 01:20 in Zurich
    await asyncio.sleep(15 * HOUR)
    assert account.supervisor.state is State.PAUSED
    number = len(service.handshakes)
    await account.supervisor.async_send(b"command")
    assert service.open[0].sent[-1] == b"command"
    await asyncio.sleep(HOUR)
    assert account.supervisor.state is State.PAUSED
    assert len(service.handshakes) == number + 1
    # 06:20 in Zurich
    await asyncio.sleep(4 * HOUR)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()


@simulate
async def test_drive_in_the_quiet_time() -> None:
    """Live data comes back during a drive."""
    service = Service()
    account = Account(service)
    account.supervisor.start()
    await asyncio.sleep(15 * HOUR)
    assert not account.supervisor.is_connected
    account.vehicles = "driving"
    await asyncio.sleep(0.5 * HOUR)
    assert account.supervisor.is_connected
    account.vehicles = "parked"
    await asyncio.sleep(0.5 * HOUR)
    assert account.supervisor.state is State.PAUSED
    await account.supervisor.async_stop()


@simulate
async def test_restart_without_values_in_the_quiet_time() -> None:
    """A start without the values of the vehicles opens the connection once, afterwards it rests."""
    service = Service()
    # The quiet time started an hour before
    hour = datetime.fromtimestamp(START, ZoneInfo("Europe/Zurich")).hour
    for is_complete in (True, False):
        account = Account(service, pause_hour=(hour - 1) % 24)
        account.budget.state.last_handshake = START - 2 * HOUR
        account.is_complete = is_complete
        account.supervisor.start()
        await asyncio.sleep(120)
        assert account.supervisor.is_connected is not is_complete
        await asyncio.sleep(HOUR)
        # Also if the message with all values did not come
        assert account.supervisor.state is State.PAUSED
        await account.supervisor.async_stop()


@simulate
async def test_last_hour_is_for_commands() -> None:
    """After 19 hours only a command opens the connection, after 20 nothing does until the next day."""
    service = Service()
    # The quiet time starts at 16:00 UTC
    account = Account(service, pause_hour=18)
    account.supervisor.start()
    await asyncio.sleep(60)
    # 19 other hours of the same day
    first = int(START // DAY) * 24
    account.budget.state.day_hours = [*range(first, first + 8), *range(first + 13, first + 24)]
    await asyncio.sleep(HOUR)
    assert account.supervisor.state is State.PAUSED
    account.vehicles = "driving"
    await asyncio.sleep(0.5 * HOUR)
    assert not account.supervisor.is_connected
    account.vehicles = "parked"

    await account.supervisor.async_send(b"command")
    assert account.budget.used_today == 20
    await asyncio.sleep(HOUR)
    with pytest.raises(CommandError) as info:
        await account.supervisor.async_send(b"command")
    assert info.value.key == "connection_paused"
    await account.supervisor.async_stop()


def test_block_by_the_limit_of_a_day() -> None:
    """A login does not help, so the next attempt follows on the next day."""
    now = [START - START % DAY + 20.2 * HOUR]
    budget = Budget(wall=lambda: now[0], steady=lambda: now[0])
    first = int(now[0] // DAY) * 24
    budget.state.day_hours = list(range(first, first + 20))
    budget.handshake()
    block = budget.refused(None)
    assert DAY + 60 <= block.next_attempt - first * HOUR <= DAY + 240
    decision = budget.decide(has_password=True, busy=False)
    assert (decision.action, decision.rule) == (Action.WAIT, "block")
    # Still refused on the next day: then the session may be the reason
    now[0] = block.next_attempt
    assert budget.decide(has_password=True, busy=False).action is Action.CONNECT
    budget.handshake()
    budget.refused(None)
    assert budget.decide(has_password=True, busy=False).action is Action.RENEW


def test_state_of_an_older_version() -> None:
    """The hours of the day are taken from the session."""
    budget = Budget(wall=lambda: START)
    budget.handshake()
    stored = budget.state.as_dict()
    del stored["day_hours"]
    assert Budget(BudgetState.from_dict(stored), wall=lambda: START).used_today == 1


def test_quiet_end() -> None:
    """The quiet time is 6 hours, also when the clocks change."""
    zone = ZoneInfo("Europe/Zurich")
    # 2026-10-25 00:00 in Zurich, the night with 25 hours
    midnight = 1792879200.0
    assert quiet_end(midnight - 1, 0, 6, zone) is None
    assert quiet_end(midnight, 0, 6, zone) == midnight + 6 * HOUR
    assert quiet_end(midnight + 6 * HOUR - 1, 0, 6, zone) == midnight + 6 * HOUR
    assert quiet_end(midnight + 6 * HOUR, 0, 6, zone) is None
    assert quiet_end(midnight + 5 * HOUR, 0, 5, zone) is None


def test_records_show_the_limit_of_a_day() -> None:
    """A block of the day says nothing about the session."""
    account = Records(wall=lambda: START)
    assert account.assumptions()["limit_of_20_hours_per_day"] == "open"
    counts = {"used_since_midnight": 21, "used_since_pause": 14, "used_since_login": 14}
    login = {"time": START, "result": "ok"}
    account.blocks.append({"time": START, "counts": counts, "logins": [login], "end": START, "ended_by": "midnight"})
    assert account.assumptions() == {
        "login_starts_new_count": "open",
        "limit_is_18_hours": "open",
        "pause_of_6_hours_resets": "open",
        "limit_of_20_hours_per_day": "supported",
        "logins_are_tolerated": "open",
    }


@simulate
async def test_length_of_the_quiet_time() -> None:
    """The shortest length avoids the limit too, and a change is active at once."""
    service = Service()
    account = Account(service, quiet_hours=5)
    account.supervisor.start()
    await asyncio.sleep(10 * DAY)
    assert service.refused == []
    assert max(len(hours) for hours in service.days.values()) == 19
    # 02:20 in Zurich, a new day has begun in UTC
    await asyncio.sleep(16 * HOUR)
    assert account.supervisor.state is State.PAUSED
    account.supervisor.set_pause(6, 6)
    await asyncio.sleep(60)
    assert account.supervisor.is_connected
    await account.supervisor.async_stop()
