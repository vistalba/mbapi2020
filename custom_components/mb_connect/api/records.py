"""Records about sign-ins, sessions, connections and rate limits.

They are made to find the cause of a problem with the sign-in or with HTTP 429 from one file, without
reproducing it. They contain no credentials, tokens, account names, vehicle data or texts of the server.
All times are seconds since 1970 in UTC.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import pairwise
import math
import secrets
from statistics import median
import time
from typing import Any

from .auth import AuthRecord
from .budget import ASSUMED_LIMIT, DAY, DAY_HOURS, DAY_LIMIT, HOUR, HOURS_LIMIT, RESET_HOURS, Budget, Session

# Version of the format in the diagnostics
FORMAT_VERSION = 1

RETENTION = 30 * DAY
HOURLY_RETENTION = 90 * DAY
MAX_CONNECTIONS = 5000
MAX_EVENTS = 5000
MAX_BLOCKS = 50
MAX_DRIVES = 100
SNAPSHOT_PERIOD = 2 * DAY
MAX_BLOCK_ATTEMPTS = 100

type Record = dict[str, Any]

LISTS = ("connections", "authentication", "sessions", "decisions", "blocks", "refusals", "drives")
# Records that are still completed after their start
UNFINISHED = ("blocks", "drives")


class Records:
    """Collect records and evaluate them."""

    def __init__(
        self,
        data: Mapping[str, Any] | None = None,
        *,
        wall: Callable[[], float] = time.time,
        on_change: Callable[[bool], None] | None = None,
    ) -> None:
        """Initialize with stored records. on_change is called with True if they have to be stored at once."""
        data = data or {}
        self._wall = wall
        self._on_change = on_change
        self.connections: list[Record] = list(data.get("connections", []))
        self.authentication: list[Record] = list(data.get("authentication", []))
        self.sessions: list[Record] = list(data.get("sessions", []))
        self.decisions: list[Record] = list(data.get("decisions", []))
        self.blocks: list[Record] = list(data.get("blocks", []))
        # HTTP 429 of the login and the request service
        self.refusals: list[Record] = list(data.get("refusals", []))
        # Drives: noticed without a connection, or measured
        self.drives: list[Record] = list(data.get("drives", []))
        self.hourly: dict[int, dict[str, float]] = {
            int(hour): dict(values) for hour, values in data.get("hourly", {}).items()
        }
        self.info: Record = dict(data.get("info", {}))
        self.info.setdefault("device", f"D-{secrets.token_hex(3)}")
        self.info.setdefault("since", round(wall()))
        self.environment: Record = {}

    # Storage

    def split(self, before: float) -> tuple[dict[str, Any], dict[str, Any]]:
        """Return the records before a time and the newer ones, to store them in two files."""
        old: dict[str, Any] = {}
        new: dict[str, Any] = {"info": self.info}
        for name in LISTS:
            records: list[Record] = getattr(self, name)
            old[name] = [record for record in records if record["time"] < before and name not in UNFINISHED]
            new[name] = [record for record in records if record["time"] >= before or name in UNFINISHED]
        hour = int(before // HOUR)
        old["hourly"] = {key: values for key, values in self.hourly.items() if key < hour}
        new["hourly"] = {key: values for key, values in self.hourly.items() if key >= hour}
        return old, new

    def complete_until(self) -> float:
        """Return the time before which no record is changed any more."""
        now = self._wall()
        last = self.connections[-1] if self.connections else {}
        if last and "end" not in last and last.get("result") in (None, "connected"):
            return min(now, float(last["time"]))
        return now

    @staticmethod
    def join(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
        """Return the records of both files. After a crash a record can be in both."""
        joined: dict[str, Any] = {"info": new.get("info", old.get("info", {}))}
        for name in LISTS:
            newer = new.get(name, [])
            first = newer[0]["time"] if newer else math.inf
            joined[name] = [record for record in old.get(name, []) if record["time"] < first] + list(newer)
        joined["hourly"] = {**old.get("hourly", {}), **new.get("hourly", {})}
        return joined

    def prune(self) -> None:
        """Remove what is too old."""
        now = self._wall()
        for name, maximum in (
            ("connections", MAX_CONNECTIONS),
            ("authentication", MAX_EVENTS),
            ("sessions", MAX_EVENTS),
            ("decisions", MAX_EVENTS),
            ("refusals", MAX_EVENTS),
            ("drives", MAX_DRIVES),
        ):
            records: list[Record] = getattr(self, name)
            records[:] = [record for record in records if record["time"] >= now - RETENTION][-maximum:]
        del self.blocks[:-MAX_BLOCKS]
        oldest = int((now - HOURLY_RETENTION) // HOUR)
        self.hourly = {hour: values for hour, values in self.hourly.items() if hour >= oldest}

    def _changed(self, *, now: bool = False) -> None:
        """Report a change."""
        if self._on_change is not None:
            self._on_change(now)

    def _count(self, key: str, amount: float = 1, moment: float | None = None) -> None:
        """Add to the totals of an hour."""
        hour = int((self._wall() if moment is None else moment) // HOUR)
        values = self.hourly.setdefault(hour, {})
        values[key] = round(values.get(key, 0) + amount, 1)

    def note_loss(self, name: str) -> None:
        """Note that stored records were damaged."""
        self.info.setdefault("losses", []).append({"time": round(self._wall()), "file": name})
        self._changed(now=True)

    def note_start(self) -> None:
        """Note a start of the integration."""
        self.info["starts"] = [*self.info.get("starts", []), round(self._wall())][-50:]
        self._changed()

    # Events

    def note_authentication(self, event: AuthRecord, budget: Budget | None) -> None:
        """Record a sign-in, a token refresh or a refused token."""
        now = self._wall()
        record = _compact(asdict(event))
        record["time"] = round(now, 1)
        logins = [entry for entry in self.authentication if entry["kind"] in ("password", "code")]
        if logins:
            record["since_login"] = round(now - logins[-1]["time"])
        if refreshes := [entry for entry in self.authentication if entry["kind"] == "refresh"]:
            record["since_refresh"] = round(now - refreshes[-1]["time"])
        record["logins_24h"] = sum(1 for entry in logins if now - entry["time"] < DAY)
        if budget is not None:
            record["session"] = budget.state.session.label
        self.authentication.append(record)
        self._count("logins" if event.kind in ("password", "code") else event.kind)
        if event.result != "ok":
            self._count("sign_in_errors")
        if event.status == 429:
            self.note_refusal("login", event.retry_after)
        if self.blocks and "end" not in self.blocks[-1] and event.kind in ("password", "code"):
            self.blocks[-1].setdefault("logins", []).append({"time": record["time"], "result": event.result})
        self._changed(now=event.kind in ("password", "code"))

    def note_new_session(self, label: str) -> None:
        """Add the label of the session that a login has started."""
        if self.authentication:
            self.authentication[-1]["new_session"] = label

    def note_refused_token(self, service: str, age: float, budget: Budget | None) -> None:
        """Record that a service did not accept a token."""
        event = AuthRecord(kind="refused_token", trigger=service, step=service, result="rejected", status=401)
        self.note_authentication(event, budget)
        self.authentication[-1]["token_age"] = round(age)

    def note_refusal(self, service: str, retry_after: int | None) -> None:
        """Record an HTTP 429 of another service than the websocket."""
        self.refusals.append(_compact({"time": round(self._wall()), "service": service, "retry_after": retry_after}))
        self._count(f"refused_{service}")
        self._changed()

    def note_decision(self, request: str, action: str, rule: str, used: int, until: float | None = None) -> None:
        """Record a decision of the budget. The same one is recorded once, a handshake contains its own."""
        record = _compact(
            {
                "time": round(self._wall()),
                "request": request,
                "decision": action,
                "rule": rule,
                "used": used,
                "until": round(until) if until is not None else None,
            }
        )
        if self.decisions:
            last = self.decisions[-1]
            if all(last.get(key) == record.get(key) for key in ("request", "decision", "rule", "used", "until")):
                last["repeated"] = last.get("repeated", 0) + 1
                return
        self.decisions.append(record)
        self._changed()

    def note_drive(self, record: Record) -> None:
        """Record a drive. The record is completed later."""
        self.drives.append(record)
        self._changed()

    def drive_changed(self) -> None:
        """Store a completed record of a drive."""
        self._changed()

    def note_reset(self, reason: str, used: int) -> None:
        """Record why the used hours start again at 0."""
        self.note_decision("count", "reset", reason, used)

    def note_session(self, session: Session) -> None:
        """Record a session that has ended."""
        record = _compact(asdict(session))
        record["time"] = round(session.end or self._wall())
        record["longest_gap"] = round(session.longest_gap)
        record.pop("hours", None)
        self.sessions.append(record)
        self._changed(now=True)

    def start_connection(
        self,
        budget: Budget,
        *,
        rule: str,
        trigger: str,
        used_before: int,
        since_handshake: float | None,
        new_hour: bool,
        **details: Any,
    ) -> Record:
        """Record a handshake that is about to be made. The record is completed later."""
        session = budget.state.session
        now = self._wall()
        record = _compact(
            {
                "time": round(now, 1),
                "session": session.label,
                "number": session.handshakes,
                "rule": rule,
                "trigger": trigger,
                "new_hour": new_hour,
                "used_before": used_before,
                "used": budget.used,
                "since_handshake": round(since_handshake, 1) if since_handshake is not None else None,
                "session_age": round(now - session.start),
                **details,
            }
        )
        if self.connections and "end" in self.connections[-1]:
            record["since_connection"] = round(now - self.connections[-1]["end"], 1)
        self.connections.append(record)
        self._count("handshakes")
        if self.blocks and "end" not in self.blocks[-1]:
            attempts = self.blocks[-1].setdefault("attempts", [])
            if len(attempts) < MAX_BLOCK_ATTEMPTS:
                attempts.append({"time": record["time"], "session": session.label})
        return record

    def finish_connection(self, record: Record, **details: Any) -> None:
        """Complete the record of a handshake or connection."""
        now = self._wall()
        record |= _compact(details)
        if record.get("result") == "connected":
            record["end"] = round(now, 1)
            for hour, seconds in _per_hour(record["opened"], now):
                self._count("connected_seconds", seconds, hour * HOUR)
        else:
            self._count("refused" if record.get("status") == 429 else "failed")
        self._changed()

    def note_messages(self, amount: int) -> None:
        """Count messages."""
        self._count("messages", amount)

    # Blocks

    def note_block(self, budget: Budget, record: Record, retry_after: int | None, limits: str | None) -> None:
        """Record an HTTP 429 of the websocket: a snapshot at the first one, then every attempt."""
        if self.blocks and "end" not in self.blocks[-1]:
            attempts = self.blocks[-1].get("attempts")
            if attempts:
                attempts[-1] |= _compact({"status": 429, "retry_after": retry_after})
            self._changed(now=True)
            return
        now = self._wall()
        self.blocks.append(
            _compact(
                {
                    "time": round(now),
                    "service": "websocket",
                    "session": budget.state.session.label,
                    "trigger": record.get("trigger"),
                    "new_hour": record.get("new_hour"),
                    "retry_after": retry_after,
                    "limits": limits,
                    "counts": self.counts(budget),
                    "before": {
                        "handshakes": self._recent_handshakes(now - SNAPSHOT_PERIOD),
                        "authentication": [
                            _pick(entry, "time", "kind", "trigger", "step", "result", "status", "session")
                            for entry in self.authentication
                            if entry["time"] >= now - SNAPSHOT_PERIOD
                        ][-200:],
                    },
                }
            )
        )
        del self.blocks[:-MAX_BLOCKS]
        self._count("blocks")
        self._changed(now=True)

    def end_block(self, budget: Budget) -> None:
        """Complete the snapshot after a successful handshake."""
        if not self.blocks or "end" in self.blocks[-1]:
            return
        block = self.blocks[-1]
        now = self._wall()
        block["end"] = round(now)
        block["duration"] = round(now - block["time"])
        if attempts := block.get("attempts"):
            attempts[-1]["status"] = 101
        # Only a login right before this attempt can be the reason. With another refusal in between it is not
        last_refusal = attempts[-2]["time"] if attempts and len(attempts) > 1 else block["time"]
        logins = [login for login in block.get("logins", []) if login["result"] == "ok"]
        last_contact = max((record["end"] for record in self.connections if "end" in record), default=block["time"])
        if logins and logins[-1]["time"] >= last_refusal:
            block["ended_by"] = "login"
        elif now - last_contact >= RESET_HOURS * HOUR:
            block["ended_by"] = "pause"
        else:
            block["ended_by"] = "midnight" if now % DAY < HOUR else "time"
        block["seconds_after_midnight"] = round(now % DAY)
        block["counts_at_end"] = self.counts(budget)
        self._changed(now=True)

    def _recent_handshakes(self, since: float) -> dict[str, Any]:
        """Return the handshakes since a time in a short form, one row for each."""
        fields = ("time", "session", "new_hour", "status", "error", "duration", "close_code")
        rows = [
            [connection.get(name) for name in fields] for connection in self.connections if connection["time"] >= since
        ]
        return {"fields": list(fields), "rows": rows[-1000:]}

    def counts(self, budget: Budget) -> Record:
        """Count in several ways, because the rule of Mercedes-Benz is only known from observation."""
        now = self._wall()
        session = budget.state.session
        today = now // DAY * DAY
        made = [record for record in self.connections if now - record["time"] < RETENTION]
        own = [record for record in made if record["session"] == session.label]
        last_day = [record for record in made if now - record["time"] < DAY]
        pause = _last_pause(made)
        return {
            "used_since_login": len(session.all_hours),
            "used_since_pause": len(session.hours),
            "longest_gap_in_session": round(session.longest_gap),
            "used_24h": _hours(last_day),
            "used_since_midnight": _hours(record for record in made if record["time"] >= today),
            "used_all_sessions": _hours(made),
            "used_all_sessions_since_pause": _hours(record for record in made if record["time"] >= pause),
            "sessions_since_pause": len({record["session"] for record in made if record["time"] >= pause}),
            "handshakes_session": len(own),
            "handshakes_24h": len(last_day),
            "handshakes_1h": sum(1 for record in last_day if now - record["time"] < HOUR),
            "connected_seconds_session": _connected(own),
            "connected_seconds_24h": _connected(last_day),
            "logins_24h": self._events(("password", "code"), now - DAY),
            "refreshes_24h": self._events(("refresh",), now - DAY),
        }

    def _events(self, kinds: tuple[str, ...], since: float) -> int:
        """Count events of the sign-in."""
        return sum(1 for entry in self.authentication if entry["kind"] in kinds and entry["time"] >= since)

    # Evaluation

    def evaluate(self, budget: Budget, state: str, since: float, next_action: str) -> Record:
        """Return what a person needs first."""
        logins = [entry for entry in self.authentication if entry["kind"] in ("password", "code")]
        refreshes = [entry for entry in self.authentication if entry["kind"] == "refresh"]
        failed = [entry for entry in self.authentication if entry["result"] != "ok"]
        # The session of a block had too many hours, so it says nothing about how many are possible
        blocked = {block["session"] for block in self.blocks}
        without = [session["highest"] for session in self.sessions if session["label"] not in blocked]
        current = budget.state.session
        if current.label not in blocked:
            without.append(current.highest)
        return {
            "state": state,
            "state_since": iso(since),
            "used_hours": budget.used,
            "remaining_hours": max(0, HOURS_LIMIT - budget.used),
            "budget": HOURS_LIMIT,
            "assumed_limit": ASSUMED_LIMIT,
            "used_hours_today": budget.used_today,
            "budget_per_day": DAY_HOURS,
            "assumed_limit_per_day": DAY_LIMIT,
            "next_action": next_action,
            "logins": _rate(logins),
            "refreshes": _rate(refreshes),
            "last_sign_in_error": present(failed[-1]) if failed else None,
            "blocks": len(self.blocks),
            "last_block": iso(self.blocks[-1]["time"]) if self.blocks else None,
            "highest_used_hours_without_429": max(without, default=0),
            "lowest_used_hours_with_429": min(
                (block["counts"]["used_since_pause"] for block in self._session_blocks()), default=None
            ),
            "assumptions": self.assumptions(),
            "refusals_of_other_services": dict(Counter(entry["service"] for entry in self.refusals)),
            "clock_offset": self.environment.get("clock_offset"),
            "connections": self.connection_statistics(),
        }

    def assumptions(self) -> dict[str, str]:
        """Return for each assumption about the limit whether the records support it."""
        blocks = self._session_blocks()
        ended = [block for block in blocks if "end" in block]
        with_login = [block for block in blocks if any(login["result"] == "ok" for login in block.get("logins", []))]
        used = [block["counts"]["used_since_pause"] for block in blocks]
        days: dict[int, set[int]] = {}
        for record in self.connections:
            if record.get("result") == "connected":
                days.setdefault(int(record["time"] // DAY), set()).add(int(record["time"] // HOUR))
        highest = max((record["used"] for record in self.connections if record.get("result") == "connected"), default=0)
        paused = [record for record in self.decisions if record["decision"] == "reset" and record["rule"] == "gap"]
        refused_logins = [entry for entry in self.refusals if entry["service"] == "login"]
        logins = [entry for entry in self.authentication if entry["kind"] == "password" and entry["result"] == "ok"]
        return {
            "login_starts_new_count": _verdict(
                supported=any(block["ended_by"] == "login" for block in ended),
                refuted=any(block.get("ended_by") != "login" for block in with_login),
            ),
            "limit_is_18_hours": _verdict(
                supported=bool(used) and all(count in (ASSUMED_LIMIT, ASSUMED_LIMIT + 1) for count in used),
                refuted=any(count < ASSUMED_LIMIT for count in used) or highest > ASSUMED_LIMIT,
            ),
            "pause_of_6_hours_resets": _verdict(
                supported=any(block["ended_by"] == "pause" for block in ended),
                refuted=any(
                    block["counts"]["used_since_pause"] < ASSUMED_LIMIT
                    and block["counts"]["used_since_login"] >= ASSUMED_LIMIT
                    for block in blocks
                )
                and bool(paused),
            ),
            "limit_of_20_hours_per_day": _verdict(
                supported=any(block.get("ended_by") == "midnight" for block in self.blocks if _is_day_limit(block)),
                refuted=any(len(hours) > DAY_LIMIT for hours in days.values()),
            ),
            "logins_are_tolerated": _verdict(supported=len(logins) > 3, refuted=bool(refused_logins)),
        }

    def _session_blocks(self) -> list[Record]:
        """Return the blocks that the limit of a day does not explain."""
        return [block for block in self.blocks if not _is_day_limit(block)]

    def connection_statistics(self) -> Record:
        """Return how long connections last, for each state of the vehicles, and how they end."""
        finished = [record for record in self.connections if "duration" in record]
        by_state: dict[str, list[float]] = {}
        codes: dict[str, Counter[str]] = {}
        for record in finished:
            state = record.get("vehicles", "unknown")
            by_state.setdefault(state, []).append(record["duration"])
            code = str(record.get("close_code") or record.get("close_reason") or "none")
            codes.setdefault(state, Counter())[f"{record.get('closed_by')} {code}"] += 1
        return {
            state: {
                "number": len(durations),
                "shortest": min(durations),
                "median": median(durations),
                "longest": max(durations),
                "ended": dict(codes[state]),
            }
            for state, durations in sorted(by_state.items())
        }

    def export(self) -> Record:
        """Return all records in the documented format, with readable times."""
        return {
            "format": FORMAT_VERSION,
            "environment": self.environment,
            "info": present(self.info),
            **{name: [present(record) for record in getattr(self, name)] for name in LISTS},
            "hourly": {
                iso(hour * HOUR): {key: _number(value) for key, value in values.items()}
                for hour, values in sorted(self.hourly.items())
            },
        }


TIME_KEYS = frozenset({"time", "start", "end", "until", "opened", "since"})


def iso(moment: float | None) -> str | None:
    """Return a time as text."""
    return datetime.fromtimestamp(moment, UTC).isoformat(timespec="seconds") if moment is not None else None


def present(value: Any, key: str = "") -> Any:
    """Return a record with readable times."""
    if isinstance(value, Mapping):
        if "rows" in value:
            return {**value, "rows": [[iso(row[0]), *row[1:]] for row in value["rows"]]}
        return {name: present(item, name) for name, item in value.items()}
    if isinstance(value, (list, tuple)):
        if key in ("hours", "all_hours"):
            return [iso(hour * HOUR) for hour in value]
        return [present(item, "time" if key == "starts" else "") for item in value]
    if key in TIME_KEYS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return iso(value)
    return value


def _compact(record: Mapping[str, Any]) -> Record:
    """Leave out what is not known."""
    return {key: value for key, value in record.items() if value is not None and value not in ((), "")}


def _pick(record: Record, *keys: str) -> Record:
    """Return some fields of a record."""
    return {key: record[key] for key in keys if key in record}


def _number(value: float) -> float:
    """Return a whole number without a decimal point."""
    return int(value) if value == int(value) else value


def _hours(records: Iterable[Record]) -> int:
    """Return in how many different hours handshakes were made."""
    return len({int(record["time"] // HOUR) for record in records})


def _connected(records: Iterable[Record]) -> int:
    """Return the seconds with a connection."""
    return round(sum(record.get("duration", 0) for record in records))


def _last_pause(records: list[Record]) -> float:
    """Return when the last pause of at least 6 hours ended, over all sessions."""
    for before, after in reversed(list(pairwise(records))):
        if after["time"] - before.get("end", before["time"]) >= RESET_HOURS * HOUR:
            return float(after["time"])
    return 0.0


def _per_hour(start: float, end: float) -> list[tuple[int, float]]:
    """Split a time into the hours it belongs to."""
    parts = []
    while start < end:
        hour = int(start // HOUR)
        stop = min(end, (hour + 1) * HOUR)
        parts.append((hour, stop - start))
        start = stop
    return parts


def _rate(entries: list[Record]) -> Record:
    """Return how many events were successful."""
    good = sum(1 for entry in entries if entry["result"] == "ok")
    return {
        "number": len(entries),
        "successful": good,
        "success_rate": round(100 * good / len(entries)) if entries else None,
        "last": iso(entries[-1]["time"]) if entries else None,
    }


def _is_day_limit(block: Record) -> bool:
    """Return whether a block started after all possible hours of a day (UTC)."""
    return bool(block["counts"]["used_since_midnight"] > DAY_LIMIT)


def _verdict(*, supported: bool, refuted: bool) -> str:
    """Return the result of a check."""
    if refuted:
        return "refuted"
    return "supported" if supported else "open"
