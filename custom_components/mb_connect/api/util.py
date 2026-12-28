"""Helpers for masking, times and coordinates."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
import math
import re
from typing import Any

VIN_LENGTH = 17
VIN_SERIAL_LENGTH = 6
# A VIN never has the letters I, O and Q
_VIN_IN_TEXT = re.compile(rf"\b[A-HJ-NPR-Z0-9]{{{VIN_LENGTH}}}\b")

type Clock = Callable[[], datetime]


def utcnow() -> datetime:
    """Return the current time in UTC."""
    return datetime.now(UTC)


def mask_vin(vin: str) -> str:
    """Return a VIN without its serial number."""
    if len(vin) == VIN_LENGTH:
        return vin[:-VIN_SERIAL_LENGTH] + "X" * VIN_SERIAL_LENGTH
    return "X" * len(vin)


def mask_text(text: str) -> str:
    """Return a text, such as a URL, with every VIN in it masked."""
    return _VIN_IN_TEXT.sub(lambda match: mask_vin(match[0]), text)


def parse_time(value: Any) -> datetime | None:
    """Return the time of an ISO 8601 text with a time zone, UTC if it has none."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def to_int(value: Any) -> int | None:
    """Return a number the server may send as text, None if it is none."""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def json_structure(value: Any, depth: int = 0) -> str:
    """Describe an unknown answer by its field names only, without any of its values."""
    if isinstance(value, dict):
        if depth > 1:
            return "{...}"
        fields = ", ".join(f"{str(key)[:40]}: {json_structure(value[key], depth + 1)}" for key in sorted(value)[:20])
        return f"{{{fields}}}"
    if isinstance(value, list):
        return f"[{json_structure(value[0], depth + 1)}]" if value else "[]"
    return type(value).__name__


def _transform_lat(lon: float, lat: float) -> float:
    """Return the latitude offset of GCJ-02."""
    result = -100.0 + 2.0 * lon + 3.0 * lat + 0.2 * lat * lat + 0.1 * lon * lat + 0.2 * math.sqrt(abs(lon))
    result += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    result += (20.0 * math.sin(lat * math.pi) + 40.0 * math.sin(lat / 3.0 * math.pi)) * 2.0 / 3.0
    result += (160.0 * math.sin(lat / 12.0 * math.pi) + 320 * math.sin(lat * math.pi / 30.0)) * 2.0 / 3.0
    return result


def _transform_lon(lon: float, lat: float) -> float:
    """Return the longitude offset of GCJ-02."""
    result = 300.0 + lon + 2.0 * lat + 0.1 * lon * lon + 0.1 * lon * lat + 0.1 * math.sqrt(abs(lon))
    result += (20.0 * math.sin(6.0 * lon * math.pi) + 20.0 * math.sin(2.0 * lon * math.pi)) * 2.0 / 3.0
    result += (20.0 * math.sin(lon * math.pi) + 40.0 * math.sin(lon / 3.0 * math.pi)) * 2.0 / 3.0
    result += (150.0 * math.sin(lon / 12.0 * math.pi) + 300.0 * math.sin(lon / 30.0 * math.pi)) * 2.0 / 3.0
    return result


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    """Convert GCJ-02 longitude and latitude, as used in China, to WGS-84."""
    radius = 6378245.0
    flattening = 0.00669342162296594323
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * math.pi
    magic = 1 - flattening * math.sin(rad_lat) ** 2
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((radius * (1 - flattening)) / (magic * sqrt_magic) * math.pi)
    d_lon = (d_lon * 180.0) / (radius / sqrt_magic * math.cos(rad_lat) * math.pi)
    return lon - d_lon, lat - d_lat
