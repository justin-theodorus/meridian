"""What the gateway and its outbox relay measure, besides their HTTP requests."""

from enum import StrEnum

from prometheus_client import Counter, Gauge, Histogram

from meridian.bus import Topic
from meridian.gateway.venue import Venue


class SendOutcome(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    """The Venue gave no answer, so the Order is looked up later."""


# Finest around 50 ms, the target for the 99th percentile.
_ORDER_BUCKETS = (
    *(0.0025, 0.005, 0.01, 0.015, 0.02, 0.03, 0.04, 0.05, 0.06, 0.08),
    *(0.1, 0.15, 0.25, 0.5, 1, 2.5, 5, 10),
)

ORDER_TO_ACK = Histogram(
    "meridian_order_to_ack_seconds",
    "Time from the arrival of a submit until the Venue's acceptance of the Order is saved",
    ["venue"],
    buckets=_ORDER_BUCKETS,
)
ORDER_SENDS = Counter(
    "meridian_order_sends", "Orders sent to a Venue, with resends", ["venue", "outcome"]
)
VENUE_STREAM_FAILURES = Counter(
    "meridian_venue_stream_failures", "Times a Venue's update stream failed", ["venue"]
)
UPDATES_BEHIND = Gauge(
    "meridian_venue_updates_behind_seconds",
    "How long the oldest update of a Venue that is not recorded yet has been waiting",
    ["venue"],
)
SUBMITS_REFUSED = Counter(
    "meridian_submits_refused", "New submits refused because the gateway is overloaded"
)
PUBLISH_DELAY = Histogram(
    "meridian_outbox_publish_delay_seconds",
    "Time from the start of the transaction that saved an event until the bus confirmed it",
    ["topic"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300),
)
RELAY_FAILURES = Counter(
    "meridian_outbox_relay_failures", "Times the relay lost its database or the bus"
)

# From zero, because a rate cannot show the first increase of a series that appears with it.
for _venue in Venue:
    ORDER_TO_ACK.labels(_venue.value)
    VENUE_STREAM_FAILURES.labels(_venue.value)
    UPDATES_BEHIND.labels(_venue.value)
    for _outcome in SendOutcome:
        ORDER_SENDS.labels(_venue.value, _outcome)
for _topic in (Topic.ORDERS, Topic.FILLS):
    PUBLISH_DELAY.labels(_topic.value)
