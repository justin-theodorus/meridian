"""The Binance normalizer, driven only by raw messages in and normalized events and Gaps out.

Every fixture is hand-written in Binance's message format; no vendor data is committed.
"""

import json
from decimal import Decimal

import pytest

from meridian.marketdata import (
    BinanceMessageError,
    BinanceNormalizer,
    BookSnapshot,
    BookUpdate,
    Gap,
    PriceLevel,
    Side,
    Trade,
)

RECEIVED_NS = 1_700_000_000_123_456_789


def synced_normalizer(last_update_id: int) -> BinanceNormalizer:
    normalizer = BinanceNormalizer()
    normalizer.on_snapshot("BTCUSDT", snapshot(last_update_id), RECEIVED_NS)
    return normalizer


def snapshot(last_update_id: int) -> str:
    """A REST depth response in Binance's format."""
    return json.dumps(
        {
            "lastUpdateId": last_update_id,
            "bids": [["100.00", "1.0"]],
            "asks": [["101.00", "2.0"]],
        }
    )


def depth_update(first: int, last: int, symbol: str = "BTCUSDT") -> str:
    """A diff-depth stream event in Binance's format."""
    return json.dumps(
        {
            "e": "depthUpdate",
            "E": 1700000000000 + last,
            "s": symbol,
            "U": first,
            "u": last,
            "b": [["100.00", str(last)]],
            "a": [],
        }
    )


def venue_sequences(events: tuple[object, ...]) -> list[tuple[str, int, int]]:
    """Each book event as (kind, first, last) Venue sequence, to compare event order briefly."""
    result: list[tuple[str, int, int]] = []
    for event in events:
        match event:
            case BookSnapshot(venue_sequence=sequence):
                result.append(("snapshot", sequence, sequence))
            case BookUpdate(first_venue_sequence=first, last_venue_sequence=last):
                result.append(("update", first, last))
            case Gap(first_venue_sequence=first, last_venue_sequence=last):
                result.append(("gap", first, last))
            case _:
                raise AssertionError(f"unexpected event {event!r}")
    return result


def depth_with(**overrides: object) -> str:
    """A diff-depth event with some fields replaced, for malformed-message cases."""
    message: dict[str, object] = json.loads(depth_update(101, 103))
    return json.dumps(message | overrides)


def trade_with(**overrides: object) -> str:
    """A trade event with some fields replaced, for malformed-message cases."""
    message = {
        "e": "trade",
        "E": 1700000000200,
        "s": "ETHUSDT",
        "t": 7,
        "p": "1.5",
        "q": "2",
        "T": 1700000000199,
        "m": True,
        "M": True,
    }
    return json.dumps(message | overrides)


def test_snapshot_normalizes_to_book_snapshot_with_both_sides() -> None:
    normalizer = BinanceNormalizer()
    raw = """{
        "lastUpdateId": 1027024,
        "bids": [["4.00000000", "431.00000000"], ["3.99000000", "9.50000000"]],
        "asks": [["4.00000200", "12.00000000"]]
    }"""

    events = normalizer.on_snapshot("BTCUSDT", raw, RECEIVED_NS)

    assert events == (
        BookSnapshot(
            symbol="BTCUSDT",
            receive_ts_ns=RECEIVED_NS,
            venue_sequence=1027024,
            levels=(
                PriceLevel(Side.BUY, Decimal("4"), Decimal("431")),
                PriceLevel(Side.BUY, Decimal("3.99"), Decimal("9.5")),
                PriceLevel(Side.SELL, Decimal("4.000002"), Decimal("12")),
            ),
        ),
    )
    assert not normalizer.awaiting_snapshot("BTCUSDT")


def test_microsecond_timestamps_normalize_to_the_right_exchange_time() -> None:
    normalizer = synced_normalizer(1)
    update = json.loads(depth_update(2, 2)) | {"E": 1_740_787_200_014_616}

    (trade_event,) = normalizer.on_message(trade_with(T=1_740_787_200_015_622), RECEIVED_NS)
    (book_event,) = normalizer.on_message(json.dumps(update), RECEIVED_NS)

    assert isinstance(trade_event, Trade)
    assert trade_event.exchange_ts_ns == 1_740_787_200_015_622_000
    assert isinstance(book_event, BookUpdate)
    assert book_event.exchange_ts_ns == 1_740_787_200_014_616_000


def test_diff_depth_update_after_the_snapshot_normalizes_to_book_update() -> None:
    normalizer = synced_normalizer(156)
    raw = """{
        "e": "depthUpdate",
        "E": 1700000000123,
        "s": "BTCUSDT",
        "U": 157,
        "u": 160,
        "b": [["0.0024", "10"]],
        "a": [["0.0026", "100"], ["0.0027", "0.00000000"]]
    }"""

    events = normalizer.on_message(raw, RECEIVED_NS)

    assert events == (
        BookUpdate(
            symbol="BTCUSDT",
            exchange_ts_ns=1_700_000_000_123_000_000,
            receive_ts_ns=RECEIVED_NS,
            first_venue_sequence=157,
            last_venue_sequence=160,
            levels=(
                PriceLevel(Side.BUY, Decimal("0.0024"), Decimal("10")),
                PriceLevel(Side.SELL, Decimal("0.0026"), Decimal("100")),
                PriceLevel(Side.SELL, Decimal("0.0027"), Decimal("0")),
            ),
        ),
    )


@pytest.mark.parametrize(
    ("buyer_is_maker", "aggressor"),
    [("true", Side.SELL), ("false", Side.BUY)],
)
def test_trade_normalizes_with_the_aggressor_side(buyer_is_maker: str, aggressor: Side) -> None:
    raw = f"""{{
        "e": "trade",
        "E": 1700000000200,
        "s": "ETHUSDT",
        "t": 12345,
        "p": "2050.10000000",
        "q": "0.50000000",
        "T": 1700000000199,
        "m": {buyer_is_maker},
        "M": true
    }}"""

    events = BinanceNormalizer().on_message(raw, RECEIVED_NS)

    assert events == (
        Trade(
            symbol="ETHUSDT",
            exchange_ts_ns=1_700_000_000_199_000_000,
            receive_ts_ns=RECEIVED_NS,
            venue_sequence=12345,
            side=aggressor,
            price=Decimal("2050.1"),
            size=Decimal("0.5"),
        ),
    )


def test_combined_stream_message_normalizes_like_its_payload() -> None:
    normalizer = synced_normalizer(100)
    combined = f'{{"stream": "btcusdt@depth@100ms", "data": {depth_update(101, 103)}}}'

    events = normalizer.on_message(combined, RECEIVED_NS)

    assert venue_sequences(events) == [("update", 101, 103)]


def test_dropped_update_produces_gap_with_the_exact_missing_range() -> None:
    normalizer = synced_normalizer(100)
    normalizer.on_message(depth_update(101, 105), RECEIVED_NS)

    events = normalizer.on_message(depth_update(111, 114), RECEIVED_NS + 1)

    assert events == (Gap("BTCUSDT", RECEIVED_NS + 1, 106, 110),)
    assert normalizer.awaiting_snapshot("BTCUSDT")


def test_updates_before_the_snapshot_are_held_and_those_it_covers_are_discarded() -> None:
    normalizer = BinanceNormalizer()
    held = [
        normalizer.on_message(depth_update(first, last), RECEIVED_NS)
        for first, last in [(90, 95), (96, 100), (101, 103)]
    ]

    events = normalizer.on_snapshot("BTCUSDT", snapshot(98), RECEIVED_NS)

    assert held == [(), (), ()]
    assert venue_sequences(events) == [
        ("snapshot", 98, 98),
        ("update", 96, 100),
        ("update", 101, 103),
    ]
    assert not normalizer.awaiting_snapshot("BTCUSDT")


def test_update_the_book_already_covers_is_discarded() -> None:
    normalizer = synced_normalizer(100)
    normalizer.on_message(depth_update(101, 105), RECEIVED_NS)

    duplicate = normalizer.on_message(depth_update(101, 105), RECEIVED_NS)
    older = normalizer.on_message(depth_update(95, 99), RECEIVED_NS)
    following = normalizer.on_message(depth_update(106, 108), RECEIVED_NS)

    assert (duplicate, older) == ((), ())
    assert venue_sequences(following) == [("update", 106, 108)]


def test_after_a_gap_a_snapshot_too_old_to_bridge_is_rejected_and_a_fresh_one_resyncs() -> None:
    normalizer = synced_normalizer(100)
    normalizer.on_message(depth_update(101, 105), RECEIVED_NS)
    normalizer.on_message(depth_update(111, 114), RECEIVED_NS)
    normalizer.on_message(depth_update(115, 120), RECEIVED_NS)

    too_old = normalizer.on_snapshot("BTCUSDT", snapshot(109), RECEIVED_NS)
    still_awaiting = normalizer.awaiting_snapshot("BTCUSDT")
    fresh = normalizer.on_snapshot("BTCUSDT", snapshot(112), RECEIVED_NS)

    assert too_old == ()
    assert still_awaiting
    assert venue_sequences(fresh) == [
        ("snapshot", 112, 112),
        ("update", 111, 114),
        ("update", 115, 120),
    ]
    assert not normalizer.awaiting_snapshot("BTCUSDT")


def test_snapshot_ending_just_before_the_first_held_update_bridges_it() -> None:
    normalizer = BinanceNormalizer()
    normalizer.on_message(depth_update(111, 114), RECEIVED_NS)

    events = normalizer.on_snapshot("BTCUSDT", snapshot(110), RECEIVED_NS)

    assert venue_sequences(events) == [("snapshot", 110, 110), ("update", 111, 114)]


def test_hole_while_awaiting_a_snapshot_is_a_gap_and_resync_starts_after_it() -> None:
    normalizer = BinanceNormalizer()
    normalizer.on_message(depth_update(90, 95), RECEIVED_NS)

    hole = normalizer.on_message(depth_update(100, 103), RECEIVED_NS)
    before_hole = normalizer.on_snapshot("BTCUSDT", snapshot(96), RECEIVED_NS)
    after_hole = normalizer.on_snapshot("BTCUSDT", snapshot(101), RECEIVED_NS)

    assert hole == (Gap("BTCUSDT", RECEIVED_NS, 96, 99),)
    assert before_hole == ()
    assert venue_sequences(after_hole) == [("snapshot", 101, 101), ("update", 100, 103)]


def test_update_overlapping_the_synced_book_is_applied() -> None:
    normalizer = synced_normalizer(100)
    normalizer.on_message(depth_update(101, 105), RECEIVED_NS)

    events = normalizer.on_message(depth_update(103, 108), RECEIVED_NS)
    following = normalizer.on_message(depth_update(109, 110), RECEIVED_NS)

    assert venue_sequences(events) == [("update", 103, 108)]
    assert venue_sequences(following) == [("update", 109, 110)]


def test_snapshot_newer_than_the_synced_book_replaces_it() -> None:
    normalizer = synced_normalizer(100)

    events = normalizer.on_snapshot("BTCUSDT", snapshot(120), RECEIVED_NS)
    covered = normalizer.on_message(depth_update(101, 120), RECEIVED_NS)
    following = normalizer.on_message(depth_update(121, 125), RECEIVED_NS)

    assert venue_sequences(events) == [("snapshot", 120, 120)]
    assert covered == ()
    assert venue_sequences(following) == [("update", 121, 125)]


def test_snapshot_older_than_the_synced_book_is_ignored() -> None:
    normalizer = synced_normalizer(100)
    normalizer.on_message(depth_update(101, 110), RECEIVED_NS)

    older = normalizer.on_snapshot("BTCUSDT", snapshot(105), RECEIVED_NS)
    following = normalizer.on_message(depth_update(111, 112), RECEIVED_NS)

    assert older == ()
    assert venue_sequences(following) == [("update", 111, 112)]


def test_first_update_beyond_a_fresh_snapshot_is_a_gap() -> None:
    normalizer = synced_normalizer(100)

    events = normalizer.on_message(depth_update(105, 107), RECEIVED_NS)

    assert venue_sequences(events) == [("gap", 101, 104)]
    assert normalizer.awaiting_snapshot("BTCUSDT")


def test_first_update_after_resuming_past_the_last_received_one_is_a_gap() -> None:
    normalizer = BinanceNormalizer(resume_after={"BTCUSDT": 100})

    missed = normalizer.on_message(depth_update(111, 114), RECEIVED_NS)
    resynced = normalizer.on_snapshot("BTCUSDT", snapshot(112), RECEIVED_NS)

    assert missed == (Gap("BTCUSDT", RECEIVED_NS, 101, 110),)
    assert venue_sequences(resynced) == [("snapshot", 112, 112), ("update", 111, 114)]


def test_resuming_without_missing_an_update_needs_a_snapshot_but_is_no_gap() -> None:
    normalizer = BinanceNormalizer(resume_after={"BTCUSDT": 100})

    held = normalizer.on_message(depth_update(101, 105), RECEIVED_NS)

    assert held == ()
    assert normalizer.awaiting_snapshot("BTCUSDT")


def test_ready_for_a_snapshot_only_while_awaiting_one_with_updates_held() -> None:
    normalizer = BinanceNormalizer(resume_after={"BTCUSDT": 100})

    before_any_update = normalizer.ready_for_snapshot("BTCUSDT")
    normalizer.on_message(depth_update(101, 105), RECEIVED_NS)
    held = normalizer.ready_for_snapshot("BTCUSDT")
    normalizer.on_snapshot("BTCUSDT", snapshot(103), RECEIVED_NS)
    synced = normalizer.ready_for_snapshot("BTCUSDT")
    normalizer.on_message(depth_update(110, 112), RECEIVED_NS)
    after_gap = normalizer.ready_for_snapshot("BTCUSDT")

    assert (before_any_update, held, synced, after_gap) == (False, True, False, True)


@pytest.mark.parametrize("next_first", [150, 201, 250])
def test_updates_a_snapshot_covers_but_that_never_arrived_are_a_gap(next_first: int) -> None:
    normalizer = BinanceNormalizer()
    normalizer.on_message(depth_update(101, 110), RECEIVED_NS)
    normalizer.on_snapshot("BTCUSDT", snapshot(200), RECEIVED_NS)

    events = normalizer.on_message(depth_update(next_first, 260), RECEIVED_NS)

    assert venue_sequences(events) == [("gap", 111, next_first - 1)]
    assert normalizer.awaiting_snapshot("BTCUSDT")


def test_updates_a_snapshot_covers_that_arrive_late_are_no_gap() -> None:
    normalizer = BinanceNormalizer()
    normalizer.on_message(depth_update(101, 110), RECEIVED_NS)
    normalizer.on_snapshot("BTCUSDT", snapshot(200), RECEIVED_NS)

    late = normalizer.on_message(depth_update(111, 190), RECEIVED_NS)
    following = normalizer.on_message(depth_update(191, 210), RECEIVED_NS)

    assert late == ()
    assert venue_sequences(following) == [("update", 191, 210)]


def test_updates_held_through_a_long_snapshot_outage_are_bounded() -> None:
    normalizer = BinanceNormalizer()
    for sequence in range(1, 5001):
        normalizer.on_message(depth_update(sequence, sequence), RECEIVED_NS)

    too_old = normalizer.on_snapshot("BTCUSDT", snapshot(1000), RECEIVED_NS)
    fresh = normalizer.on_snapshot("BTCUSDT", snapshot(4990), RECEIVED_NS)

    assert too_old == ()
    assert len(fresh) == 11


def test_trades_pass_through_while_the_book_awaits_a_snapshot() -> None:
    normalizer = BinanceNormalizer()

    events = normalizer.on_message(trade_with(s="BTCUSDT", t=42), RECEIVED_NS)

    assert normalizer.awaiting_snapshot("BTCUSDT")
    assert [type(event) for event in events] == [Trade]


def test_symbols_sync_independently() -> None:
    normalizer = synced_normalizer(100)

    eth_held = normalizer.on_message(depth_update(500, 510, symbol="ETHUSDT"), RECEIVED_NS)
    btc_applied = normalizer.on_message(depth_update(101, 102), RECEIVED_NS)
    eth_synced = normalizer.on_snapshot("ETHUSDT", snapshot(505), RECEIVED_NS)

    assert eth_held == ()
    assert venue_sequences(btc_applied) == [("update", 101, 102)]
    assert venue_sequences(eth_synced) == [("snapshot", 505, 505), ("update", 500, 510)]
    assert [event.symbol for event in (*btc_applied, *eth_synced)] == ["BTCUSDT"] + ["ETHUSDT"] * 2


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("{", id="not-json"),
        pytest.param(b"\xff\xfe", id="not-utf8"),
        pytest.param("[" * 200_000, id="nested-too-deep"),
        pytest.param("[]", id="not-an-object"),
        pytest.param('{"e": "kline", "s": "BTCUSDT"}', id="unknown-event-type"),
        pytest.param('{"result": null, "id": 1}', id="subscription-response"),
        pytest.param('{"stream": "btcusdt@trade", "data": []}', id="combined-data-not-object"),
        pytest.param(depth_with(u=None), id="depth-missing-final-id"),
        pytest.param(depth_with(U="101"), id="depth-id-as-string"),
        pytest.param(depth_with(U=True), id="depth-id-as-bool"),
        pytest.param(depth_with(E=1.5), id="depth-time-as-float"),
        pytest.param(depth_with(U=104), id="depth-first-id-after-final"),
        pytest.param(depth_with(s=""), id="depth-empty-symbol"),
        pytest.param(depth_with(b=[["100.00"]]), id="depth-level-not-a-pair"),
        pytest.param(depth_with(b="100"), id="depth-levels-not-a-list"),
        pytest.param(depth_with(b=[[100.0, "1"]]), id="depth-price-as-number"),
        pytest.param(depth_with(a=[["abc", "1"]]), id="depth-price-not-decimal"),
        pytest.param(depth_with(a=[["NaN", "1"]]), id="depth-price-nan"),
        pytest.param(depth_with(a=[["0", "1"]]), id="depth-price-zero"),
        pytest.param(depth_with(a=[["100", "-1"]]), id="depth-size-negative"),
        pytest.param(trade_with(m="true"), id="trade-maker-flag-not-bool"),
        pytest.param(trade_with(q="Infinity"), id="trade-size-infinite"),
        pytest.param(trade_with(q="0.00000000"), id="trade-size-zero"),
        pytest.param(trade_with(t=-1), id="trade-id-negative"),
        pytest.param(trade_with(t=2**64), id="trade-id-too-large"),
        pytest.param(trade_with(T=2**63), id="trade-time-too-large"),
        pytest.param(trade_with(p="0.000000001"), id="trade-price-too-precise"),
        pytest.param(trade_with(p="1e999999999"), id="trade-price-too-large"),
        pytest.param(trade_with(s="\ud800"), id="trade-symbol-not-text"),
    ],
)
def test_malformed_message_raises_binance_message_error(raw: str | bytes) -> None:
    with pytest.raises(BinanceMessageError):
        BinanceNormalizer().on_message(raw, RECEIVED_NS)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("not json", id="not-json"),
        pytest.param('{"bids": [], "asks": []}', id="missing-last-update-id"),
        pytest.param('{"lastUpdateId": 5, "bids": [["1", "1"]]}', id="missing-asks"),
        pytest.param('{"lastUpdateId": 5, "bids": [], "asks": [["-2", "1"]]}', id="bad-price"),
    ],
)
def test_malformed_snapshot_raises_binance_message_error(raw: str) -> None:
    with pytest.raises(BinanceMessageError):
        BinanceNormalizer().on_snapshot("BTCUSDT", raw, RECEIVED_NS)


@pytest.mark.parametrize("symbol", ["", "btcusdt"])
def test_snapshot_for_a_symbol_not_spelled_as_binance_streams_spell_it_raises(symbol: str) -> None:
    with pytest.raises(ValueError, match="upper-case Binance symbol"):
        BinanceNormalizer().on_snapshot(symbol, snapshot(100), RECEIVED_NS)
