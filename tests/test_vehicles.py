"""Every recorded car still shows the states it showed when it was added, see replay.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from .replay import EXPECTED, RECORDING, VEHICLES, differences, replay


@pytest.mark.parametrize("folder", sorted(VEHICLES.iterdir()), ids=lambda folder: folder.name)
def test_vehicle(folder: Path) -> None:
    """A difference is a bug, or a wanted change: then run "python -m tests.replay update"."""
    recording = json.loads((folder / RECORDING).read_text(encoding="utf-8"))
    expected = json.loads((folder / EXPECTED).read_text(encoding="utf-8"))

    assert differences(expected, replay(recording)) == []
