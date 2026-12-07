"""Realtime push subscription bookkeeping on top of aiophyn's MQTT client.

aiophyn re-subscribes the topics in ``mqtt.topics`` on reconnect, but a
subscribe sent before the CONNACK is dropped by paho and never acknowledged,
and nothing resends it while that connection lasts. These helpers register
the wanted topics without subscribing while disconnected, and resend any
that stay unacknowledged. See docs/operations.md.
"""

from __future__ import annotations

from typing import Any


async def async_subscribe(mqtt: Any, topic: str) -> None:
    """Register *topic* for every reconnect and subscribe now if connected."""
    if topic not in mqtt.topics:
        mqtt.topics.append(topic)
    if mqtt.is_connected():
        await mqtt.subscribe(topic)


def unacked_topics(mqtt: Any, wanted: set[str]) -> set[str]:
    """Return wanted topics that only appear as pending acknowledgements."""
    return {topic for topic in mqtt.pending_acks.values() if topic in wanted}


async def async_resubscribe(mqtt: Any, topics: set[str]) -> None:
    """Drop stale pending entries for *topics* and subscribe again."""
    for mid in [mid for mid, topic in mqtt.pending_acks.items() if topic in topics]:
        del mqtt.pending_acks[mid]
    for topic in topics:
        await mqtt.subscribe(topic)
