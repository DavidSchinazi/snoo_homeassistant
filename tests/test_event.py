"""The event entity accepts every event python-snoo can report."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from python_snoo.containers import SnooEvents

from custom_components.snoo_local import event


def test_event_types_cover_every_snoo_event() -> None:
    """A type missing here makes HA raise ValueError when the SNOO sends it."""
    built = []
    entry = SimpleNamespace(runtime_data={"serial": object()})
    with patch.object(
        event, "SnooEvent", lambda coordinator, description: description
    ):
        asyncio.run(event.async_setup_entry(None, entry, built.extend))
    (description,) = built
    assert set(description.event_types) == {e.value for e in SnooEvents}
