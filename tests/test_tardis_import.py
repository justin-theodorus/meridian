"""Importing a Tardis day end to end: a local HTTP server stands in for Tardis, files are real.

Every message is hand-written in Binance's format; no vendor data is committed.
"""

import gzip
import json
import threading
from collections.abc import Iterator
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from recorded_tape import assert_book_is_continuous, records

from meridian.marketdata import (
    BinanceNormalizer,
    BookUpdate,
    Gap,
    MarketRecord,
    RawMessage,
    RawSnapshot,
    Trade,
)
from meridian.tape import read_tape
from meridian.tardis import TardisError, import_day
from meridian.tardis.__main__ import main
from meridian.tardis._api import download_day

DAY = date(2024, 1, 1)
MIDNIGHT_NS = 1_704_067_200_000_000_000


class FakeTardis:
    """Serves slices by minute offset; an offset nobody filled is an empty slice."""

    def __init__(self) -> None:
        self.slices: dict[int, bytes] = {}
        self.failures: list[int] = []
        self.requests: list[dict[str, str]] = []
        self.url = ""


@pytest.fixture
def tardis() -> Iterator[FakeTardis]:
    fake = FakeTardis()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            query = {key: values[0] for key, values in parse_qs(urlsplit(self.path).query).items()}
            fake.requests.append(query)
            status = fake.failures.pop() if fake.failures else 200
            body = gzip.compress(fake.slices.get(int(query["offset"]), b""))
            self.send_response(status)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_port}"
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    yield fake
    server.shutdown()
    thread.join()
    server.server_close()


def line(second: str, stream: str, data: dict[str, object], **extra: object) -> bytes:
    envelope = {"stream": stream, **extra, "data": data}
    return f"2024-01-01T00:{second}Z {json.dumps(envelope)}\n".encode()


def depth(second: str, first: int, last: int) -> bytes:
    data: dict[str, object] = {"e": "depthUpdate", "E": 1704067200000, "s": "BTCUSDT"}
    levels: dict[str, object] = {"U": first, "u": last, "b": [["100.5", "1"]], "a": []}
    return line(second, "btcusdt@depth@100ms", data | levels)


def snapshot(second: str, sequence: int) -> bytes:
    data: dict[str, object] = {"lastUpdateId": sequence, "bids": [["100", "2"]], "asks": []}
    return line(second, "btcusdt@depthSnapshot", data, generated=True)


def trade(second: str) -> bytes:
    data: dict[str, object] = {"e": "trade", "s": "ETHUSDT", "t": 7, "p": "2000", "q": "0.5"}
    return line(second, "ethusdt@trade", data | {"T": 1704067200001, "m": False})


def kinds(tape: Path) -> list[str]:
    return [type(record).__name__ for record in records(tape)]


def test_day_lands_on_the_tape_as_raw_and_normalized_records(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {
        0: depth("00:00.0021333", 11, 12) + snapshot("00:01.5", 11),
        1430: trade("00:02"),
    }

    tape = import_day(DAY, tmp_path, api_url=tardis.url)

    assert kinds(tape) == [
        "RawMessage",
        "BookSnapshot",
        "BookUpdate",
        "RawSnapshot",
        "Trade",
        "RawMessage",
    ]
    assert [record.timestamp_ns - MIDNIGHT_NS for record in read_tape(tape)] == [
        2_133_300,
        *[1_500_000_000] * 3,
        *[2_000_000_000] * 2,
    ]
    held_update = records(tape)[2]
    assert isinstance(held_update, BookUpdate)
    assert held_update.receive_ts_ns == MIDNIGHT_NS + 2_133_300


def test_whole_day_is_requested_for_both_symbols_and_kept_in_the_data_directory(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {0: trade("00:01")}

    import_day(DAY, tmp_path, api_url=tardis.url)

    assert sorted(int(request["offset"]) for request in tardis.requests) == [*range(0, 1440, 10)]
    assert {request["from"] for request in tardis.requests} == {"2024-01-01"}
    assert json.loads(tardis.requests[0]["filters"]) == [
        {"channel": channel, "symbols": ["btcusdt", "ethusdt"]}
        for channel in ("depth", "depthSnapshot", "trade")
    ]
    downloads = tmp_path / "tardis" / "binance" / "2024-01-01"
    assert len(list(downloads.glob("*.ndjson.gz"))) == 144


@pytest.mark.parametrize(
    "disconnect",
    [
        b"\n",
        b'2024-01-01T00:00:03Z {"tardisType":"disconnect","reason":"connection_error"}\n',
    ],
)
def test_missed_updates_are_recorded_as_a_gap_and_the_book_resyncs(
    tardis: FakeTardis, tmp_path: Path, disconnect: bytes
) -> None:
    before, after = snapshot("00:01", 10) + depth("00:02", 11, 12), depth("00:05", 20, 21)
    tardis.slices = {0: before + disconnect + after + snapshot("00:06", 20)}

    tape = import_day(DAY, tmp_path, api_url=tardis.url)

    assert Gap("BTCUSDT", MIDNIGHT_NS + 5_000_000_000, 13, 19) in records(tape)
    assert kinds(tape)[-3:] == ["BookSnapshot", "BookUpdate", "RawSnapshot"]
    assert_book_is_continuous(records(tape, "BTCUSDT"))


def test_gap_is_recorded_when_the_snapshot_arrives_before_the_first_update(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    before = snapshot("00:01", 10) + depth("00:02", 11, 12)
    tardis.slices = {0: before + b"\n" + snapshot("00:05", 20) + depth("00:06", 21, 22)}

    tape = import_day(DAY, tmp_path, api_url=tardis.url)

    assert Gap("BTCUSDT", MIDNIGHT_NS + 6_000_000_000, 13, 20) in records(tape)


def test_normalization_can_be_rerun_from_the_raw_records(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {
        0: snapshot("00:01", 10) + depth("00:02", 11, 12) + trade("00:03") + depth("00:04", 14, 15),
        10: snapshot("10:00", 14) + depth("10:01", 16, 16),
    }
    normalizer = BinanceNormalizer()
    rerun: list[MarketRecord] = []
    normalized: list[MarketRecord] = []

    for record in records(import_day(DAY, tmp_path, api_url=tardis.url)):
        match record:
            case RawMessage(receive_ts_ns, raw):
                rerun.extend(normalizer.on_message(raw, receive_ts_ns))
            case RawSnapshot(symbol, receive_ts_ns, raw):
                rerun.extend(normalizer.on_snapshot(symbol, raw, receive_ts_ns))
            case event:
                normalized.append(event)

    assert rerun == normalized
    assert any(isinstance(event, Trade) for event in normalized)


def test_importing_a_day_again_changes_nothing_and_downloads_nothing(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {0: trade("00:01")}
    tape = import_day(DAY, tmp_path, api_url=tardis.url)
    before = {path: path.read_bytes() for path in tape.iterdir()}
    tardis.requests.clear()

    assert import_day(DAY, tmp_path, api_url=tardis.url) == tape

    assert {path: path.read_bytes() for path in tape.iterdir()} == before
    assert tardis.requests == []


def test_failed_import_leaves_no_tape_and_a_retry_starts_it_over(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {0: trade("00:01"), 10: trade("10:00")}
    damaged = tmp_path / "tardis" / "binance" / "2024-01-01" / "0010.ndjson.gz"
    damaged.parent.mkdir(parents=True)
    damaged.write_bytes(gzip.compress(tardis.slices[10])[:-12])

    with pytest.raises(TardisError, match=r"0010\.ndjson\.gz is damaged"):
        import_day(DAY, tmp_path, api_url=tardis.url)
    assert not (tmp_path / "tapes" / "tardis-binance" / "2024-01-01").exists()

    damaged.unlink()
    tardis.requests.clear()
    tape = import_day(DAY, tmp_path, api_url=tardis.url)
    assert kinds(tape) == ["Trade", "RawMessage"] * 2
    assert [request["offset"] for request in tardis.requests] == ["10"]


def test_slice_file_a_crash_left_empty_fails_the_import(tardis: FakeTardis, tmp_path: Path) -> None:
    tardis.slices = {0: trade("00:01")}
    empty = tmp_path / "tardis" / "binance" / "2024-01-01" / "0010.ndjson.gz"
    empty.parent.mkdir(parents=True)
    empty.touch()

    with pytest.raises(TardisError, match=r"0010\.ndjson\.gz is damaged"):
        import_day(DAY, tmp_path, api_url=tardis.url)


def test_receive_time_that_steps_back_is_held_at_the_latest(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {0: trade("00:02") + trade("00:01")}

    tape = import_day(DAY, tmp_path, api_url=tardis.url)

    assert {record.timestamp_ns for record in read_tape(tape)} == {MIDNIGHT_NS + 2_000_000_000}


@pytest.mark.parametrize(
    "bad",
    [
        b"yesterday {}\n",
        b"\xff {}\n",
        line("00:01", "btcusdt@depthSnapshot", {}).replace(b'"data"', b'"other"'),
    ],
)
def test_unreadable_message_fails_the_import_and_names_its_slice(
    tardis: FakeTardis, tmp_path: Path, bad: bytes
) -> None:
    tardis.slices = {0: bad}
    with pytest.raises(TardisError, match=r"0000\.ndjson\.gz"):
        import_day(DAY, tmp_path, api_url=tardis.url)


def test_message_binance_would_not_send_is_kept_as_raw_only(
    tardis: FakeTardis, tmp_path: Path
) -> None:
    tardis.slices = {0: trade("00:01").replace(b'"2000"', b'"-1"') + trade("00:02")}

    assert kinds(import_day(DAY, tmp_path, api_url=tardis.url)) == [
        "RawMessage",
        "Trade",
        "RawMessage",
    ]


def test_day_without_any_messages_is_not_imported(tardis: FakeTardis, tmp_path: Path) -> None:
    with pytest.raises(TardisError, match="no messages"):
        import_day(DAY, tmp_path, api_url=tardis.url)


def test_temporary_failure_is_retried_with_backoff(tardis: FakeTardis, tmp_path: Path) -> None:
    tardis.failures = [503, 429]
    waits: list[float] = []

    slices = download_day(DAY, tmp_path / "day", api_url=tardis.url, sleep=waits.append)

    assert all(path.exists() for path in slices)
    assert len(waits) == 2


def test_refused_request_fails_at_once(tardis: FakeTardis, tmp_path: Path) -> None:
    tardis.failures = [401] * 200
    waits: list[float] = []

    with pytest.raises(TardisError, match="401"):
        download_day(DAY, tmp_path / "day", api_url=tardis.url, sleep=waits.append)

    assert waits == []


@pytest.mark.parametrize(
    ("day", "reason"),
    [("2024-01-02", "not free"), ("2999-01-01", "not over yet")],
)
def test_command_refuses_a_day_tardis_does_not_give_away(
    day: str, reason: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert main([day, "--data-dir", str(tmp_path)]) == 1
    assert reason in caplog.text


def test_command_prints_the_tape_of_an_imported_day(
    tardis: FakeTardis, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tardis.slices = {0: trade("00:01")}
    tape = import_day(DAY, tmp_path, api_url=tardis.url)

    assert main(["2024-01-01", "--data-dir", str(tmp_path)]) == 0

    assert capsys.readouterr().out.strip() == str(tape)
