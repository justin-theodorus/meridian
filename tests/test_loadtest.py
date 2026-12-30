"""The load test: what it counts as latency, what it blames, and what it refuses."""

import asyncio
import json
import math
import subprocess
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import SecretStr

from meridian.loadtest import _traffic
from meridian.loadtest.__main__ import main
from meridian.loadtest._accounts import (
    AccountsFileError,
    BotAccount,
    load_accounts,
    refuse_tracked_path,
    save_accounts,
)
from meridian.loadtest._guards import Prober, check_limit, order_problems
from meridian.loadtest._measure import (
    acknowledged_at,
    clock_offset,
    fill_delays,
    gateway_p99_at_most_ms,
    spread,
    windows,
)
from meridian.loadtest._records import RecordedFill, SavedOrder, _saved_order
from meridian.loadtest._results import (
    REPORT_FILE,
    ClockOffset,
    LoadResult,
    Spread,
    Step,
    Verdict,
    save_result,
    summarize,
)
from meridian.loadtest._run import next_rate
from meridian.loadtest._traffic import (
    REFUSED,
    Bots,
    Clock,
    Instruction,
    Submit,
    allow_connections,
    failures,
)

ALICE = BotAccount(id=UUID(int=1), api_key=SecretStr("alice-key"))
BOB = BotAccount(id=UUID(int=2), api_key=SecretStr("bob-key"))
IN_STEP = ClockOffset(ms=0, uncertainty_ms=1)


def submit(
    number: int = 0,
    *,
    account: BotAccount = ALICE,
    sent: float = 0,
    answered: float | None = 0.01,
    failure: str | None = None,
) -> Submit:
    return Submit(
        account.id,
        f"key-{number}",
        due_at=0,
        sent_at=sent,
        answered_at=answered,
        order_id=None if failure or answered is None else UUID(int=100 + number),
        created_at=None if failure or answered is None else (sent + answered) / 2,
        failure=failure,
    )


def saved(
    number: int = 0,
    *,
    account: BotAccount = ALICE,
    status: str = "FILLED",
    created: float = 0.005,
    acknowledged: float | None = 0.02,
) -> SavedOrder:
    return SavedOrder(
        UUID(int=100 + number), account.id, f"key-{number}", status, created, acknowledged
    )


def by_key(*orders: SavedOrder) -> dict[str, SavedOrder]:
    return {order.idempotency_key: order for order in orders}


def latency(p99_ms: float | None) -> Spread:
    return Spread(p50_ms=1, p90_ms=1, p99_ms=p99_ms, max_ms=p99_ms)


def step(
    rate: float = 100,
    *,
    p99_ms: float | None = 20,
    from_send_ms: float | None = None,
    late_ms: float = 1,
    acks: float | None = None,
    settled: float | None = 1,
    problems: tuple[str, ...] = (),
) -> Step:
    return Step(
        orders_per_second=rate,
        seconds=10,
        warm_up_seconds=1,
        due=round(rate * 10),
        acks_per_second=rate if acks is None else acks,
        order_to_ack=latency(p99_ms),
        order_to_ack_from_send=latency(p99_ms if from_send_ms is None else from_send_ms),
        order_to_answer=latency(p99_ms),
        gateway_p99_at_most_ms=p99_ms,
        send_delay=latency(late_ms),
        failures={},
        resent=0,
        orders_by_status={"FILLED": round(rate * 10)},
        clock_offset=IN_STEP,
        cpus_used={"gateway": 0.5, "generator": 0.1},
        settled_after_seconds=settled,
        windows=[],
        problems=list(problems),
    )


def missed(rate: float) -> Step:
    """So far beyond the stack that it needs no second try."""
    return step(rate, p99_ms=None, acks=rate / 2)


def result(*steps: Step, is_search: bool = True, minute: int = 0) -> LoadResult:
    return LoadResult(
        target="laptop",
        machine="a machine",
        cpus=4,
        started_at=datetime(2027, 1, 1, 12, minute, tzinfo=UTC),
        ended_at=datetime(2027, 1, 1, 13, tzinfo=UTC),
        bots=2,
        is_search=is_search,
        steps=list(steps),
    )


@asynccontextmanager
async def server(answer: Callable[[], bytes], delay: float = 0) -> AsyncIterator[str]:
    """Answers every request with the same bytes, after the delay."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                lengths = [
                    int(line.split(b":")[1])
                    for line in head.lower().split(b"\r\n")
                    if line.startswith(b"content-length:")
                ]
                await reader.readexactly(sum(lengths))
                await asyncio.sleep(delay)
                writer.write(answer())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    running = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{running.sockets[0].getsockname()[1]}"
    finally:
        running.close()


def http(status: str, body: object, *headers: str) -> bytes:
    content = json.dumps(body).encode()
    head = [f"HTTP/1.1 {status}", f"Content-Length: {len(content)}", *headers]
    return "\r\n".join([*head, "", ""]).encode() + content


def created() -> bytes:
    now = datetime.now(UTC).isoformat()
    return http("201 Created", {"id": str(UUID(int=9)), "created_at": now, "status": "ACCEPTED"})


def put_load(answer: Callable[[], bytes], delay: float = 0, *, rate: float = 100) -> list[Submit]:
    async def run() -> list[Submit]:
        clock = Clock()
        async with (
            server(answer, delay) as url,
            Bots(url, [ALICE, BOB], Instruction("BTCUSDT", "1"), clock) as bots,
        ):
            return await bots.submit_on_schedule(range(2), rate, clock.now() + 0.05, 0.3, "key")

    return asyncio.run(run())


def test_a_slow_gateway_neither_delays_the_next_submit_nor_hides_the_wait() -> None:
    submits = put_load(created, delay=0.5)

    assert len(submits) == 30
    sent = [each.sent_at for each in submits if each.sent_at is not None]
    assert sent[-1] < min(each.answered_at or 0 for each in submits)
    assert all((each.answered_at or 0) - each.due_at >= 0.5 for each in submits)


def test_the_bots_take_turns_with_a_new_key_each() -> None:
    submits = put_load(created)

    assert {each.account_id for each in submits[::2]} == {ALICE.id}
    assert {each.account_id for each in submits[1::2]} == {BOB.id}
    assert len({each.idempotency_key for each in submits}) == len(submits)
    assert [round(each.due_at - submits[0].due_at, 6) for each in submits[:3]] == [0, 0.01, 0.02]


def test_what_was_not_taken_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_traffic, "SUBMIT_TIMEOUT_SECONDS", 0.1)

    refused = put_load(lambda: http("429 Too Many Requests", {}))
    unanswered = put_load(created, delay=0.3)

    assert {each.failure for each in refused} == {"HTTP 429"}
    assert {each.failure for each in unanswered} == {"no answer in time"}


def test_a_refusal_for_overload_is_counted_apart_from_failures() -> None:
    overloaded = put_load(lambda: http("503 Service Unavailable", {}, "Retry-After: 1"))
    disconnected = put_load(lambda: http("503 Service Unavailable", {}))

    assert all(each.is_refused and each.answered_at for each in overloaded)
    assert failures(overloaded) == {}
    assert failures(disconnected) == {"HTTP 503": len(disconnected)}


def test_a_submit_whose_connection_closed_is_sent_again() -> None:
    answers = iter([b"HTTP/1.1 "])

    def lose_the_first() -> bytes:
        return next(answers, None) or created()

    async def run() -> list[Submit]:
        clock = Clock()

        async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"}")
            if (answer := lose_the_first()) != b"HTTP/1.1 ":
                writer.write(answer)
            writer.close()

        running = await asyncio.start_server(handle, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{running.sockets[0].getsockname()[1]}"
        async with Bots(url, [ALICE, BOB], Instruction("BTCUSDT", "1"), clock) as bots:
            submits = await bots.submit_on_schedule(range(1), 100, clock.now(), 0.01, "key")
        running.close()
        return submits

    [only] = asyncio.run(run())

    assert only.is_resent
    assert only.order_id is not None


def test_percentiles_are_of_the_nearest_rank_and_never_hide_what_did_not_happen() -> None:
    assert spread([each / 1000 for each in range(1, 101)]) == Spread(
        p50_ms=50, p90_ms=90, p99_ms=99, max_ms=100
    )
    two_lost = spread([0.001] * 98 + [math.inf] * 2)
    assert (two_lost.p90_ms, two_lost.p99_ms, two_lost.max_ms) == (1, None, None)
    assert spread([]).p50_ms is None


def test_orders_are_read_whatever_their_idempotency_key_holds() -> None:
    line = f"{UUID(int=5)}|{ALICE.id}|a|b|PENDING_SEND|12.5|"

    assert _saved_order(line) == SavedOrder(
        UUID(int=5), ALICE.id, "a|b", "PENDING_SEND", 12.5, None
    )


def test_an_order_without_an_accepted_ack_counts_as_never_acknowledged() -> None:
    submits = [submit(number) for number in range(4)]
    orders = by_key(
        saved(0), saved(1, status="REJECTED"), saved(2, status="PENDING_SEND", acknowledged=None)
    )

    assert acknowledged_at(submits, orders, IN_STEP) == [0.02, math.inf, math.inf, math.inf]


def test_only_the_fills_of_measured_orders_count_as_late() -> None:
    measured = [submit(1), submit(2)]
    orders = by_key(saved(0), saved(1), saved(2))
    fills = [
        RecordedFill(UUID(int=100), 60),
        RecordedFill(UUID(int=101), 0.05),
        RecordedFill(UUID(int=101), 3),
    ]

    assert fill_delays(measured, orders, fills) == [0.05, 3]


def test_a_database_with_another_clock_is_corrected() -> None:
    submits = [submit(number, sent=0, answered=0.01 + number / 1000) for number in range(3)]
    for each in submits:
        each.created_at = 2.005

    offset = clock_offset(submits)

    assert offset.ms == pytest.approx(2000, abs=5)
    assert offset.uncertainty_ms == pytest.approx(5)
    [moment, *_] = acknowledged_at(submits, by_key(saved(0, acknowledged=2.02)), offset)
    assert moment == pytest.approx(0.02, abs=0.005)


def test_one_clock_is_left_alone() -> None:
    assert clock_offset([submit(sent=0, answered=0.01)]) == ClockOffset(ms=0, uncertainty_ms=5)
    assert clock_offset([submit(answered=None)]).uncertainty_ms is None


def test_windows_show_when_it_broke() -> None:
    submits = [submit(number) for number in range(3)]
    for each, due_at in zip(submits, (1, 2, 11), strict=True):
        each.due_at = due_at

    early, late = windows(submits, [1.01, 2.01, 13], 0, 15)

    assert (early.acks_per_second, early.order_to_ack.p99_ms) == (0.2, 10)
    assert (late.from_seconds, late.acks_per_second, late.order_to_ack.p99_ms) == (10, 0.2, 2000)


def test_the_gateways_histogram_counts_only_what_the_step_added() -> None:
    before = {0.05: 100.0, 0.1: 100.0, math.inf: 100.0}

    assert gateway_p99_at_most_ms(before, {0.05: 199.0, 0.1: 200.0, math.inf: 200.0}) == 50
    assert gateway_p99_at_most_ms(before, {0.05: 198.0, 0.1: 200.0, math.inf: 200.0}) == 100
    assert gateway_p99_at_most_ms(before, {0.05: 100.0, 0.1: 100.0, math.inf: 200.0}) is None
    assert gateway_p99_at_most_ms(before, before) is None


@pytest.mark.parametrize(
    ("found", "verdict"),
    [
        (step(p99_ms=49.9), Verdict.WITHIN),
        (step(p99_ms=50), Verdict.STACK),
        (step(p99_ms=None), Verdict.STACK),
        (step(acks=98), Verdict.STACK),
        (step(p99_ms=60, from_send_ms=20, late_ms=45), Verdict.GENERATOR),
        (step(p99_ms=90, from_send_ms=60, late_ms=45), Verdict.STACK),
        (step(p99_ms=45, from_send_ms=5, late_ms=40), Verdict.WITHIN),
    ],
)
def test_only_the_generators_own_delay_is_blamed_on_the_generator(
    found: Step, verdict: Verdict
) -> None:
    assert found.verdict is verdict


def test_the_search_doubles_and_then_halves_the_range() -> None:
    steps = [step(100), step(200), missed(400)]

    assert next_rate(steps[:1], 1000) == 200
    assert next_rate(steps, 1000) == 300
    assert next_rate([*steps, missed(300)], 1000) == 250
    assert next_rate([*steps, step(300), step(350), step(375)], 1000) is None
    assert next_rate([missed(400)], 1000) == 200


def test_one_disturbed_step_does_not_mislead_the_search() -> None:
    steps = [step(100), step(200, p99_ms=80)]

    assert next_rate(steps, 1000) == 200
    assert next_rate([*steps, step(200)], 1000) == 200
    assert next_rate([*steps, step(200), step(200)], 1000) == 400
    assert next_rate([*steps, step(200), step(200, p99_ms=70)], 1000) == 150
    assert next_rate([*steps, step(200, p99_ms=70)], 1000) == 150


def test_the_search_ends_where_nothing_more_can_be_learned() -> None:
    assert next_rate([step(800)], 1000) == 1000
    assert next_rate([step(1000)], 1000) is None
    assert next_rate([step(100, p99_ms=60, from_send_ms=20, late_ms=45)], 1000) is None
    assert next_rate([step(100, p99_ms=80, settled=None)], 1000) is None
    assert next_rate([missed(1.5)], 1000) is None


def test_the_answer_names_the_knee_or_says_there_is_none() -> None:
    fast, slow = step(100), missed(110)

    assert "between 100 and 110" in summarize(result(fast, slow))
    assert "beyond" in summarize(result(fast))
    assert "even at 110" in summarize(result(slow))
    assert "no knee" in summarize(result(step(p99_ms=60, from_send_ms=20, late_ms=45)))
    assert "NOT sustained" in summarize(result(step(acks=50), is_search=False))


def test_the_report_covers_every_run_and_shows_problems(tmp_path: Path) -> None:
    save_result(result(step(100)), tmp_path)
    path = save_result(
        result(step(200, problems=("an Order is gone",)), is_search=False, minute=1), tmp_path
    )

    assert LoadResult.model_validate_json(path.read_bytes()).problems == [
        "at 200/s: an Order is gone"
    ]
    report = (tmp_path / REPORT_FILE).read_text()
    assert "search for the knee" in report
    assert "PROBLEM: at 200/s: an Order is gone" in report


def test_the_report_shows_refusals_and_reads_results_from_before_them(tmp_path: Path) -> None:
    before = result(missed(500), is_search=False)
    overloaded = missed(500).model_copy(
        update={
            "refused_per_second": 440.5,
            "order_to_ack_of_acknowledged": latency(61),
            "send_to_refusal": latency(7),
        }
    )
    after = result(overloaded, is_search=False, minute=1)

    save_result(before, tmp_path)
    save_result(after, tmp_path)

    report = (tmp_path / REPORT_FILE).read_text()
    assert "| never | 61.0 ms | 440.5 | 7.0 ms |" in report
    assert "440.5/s were refused for overload" in summarize(after)
    assert "refused" not in summarize(before)


def test_the_report_shows_how_late_fills_were_and_reads_results_without_it(
    tmp_path: Path,
) -> None:
    late = Spread(p50_ms=20, p90_ms=9000, p99_ms=130_000, max_ms=134_000)
    save_result(result(step(100)), tmp_path)
    save_result(result(step(500).model_copy(update={"fill_delay": late}), minute=1), tmp_path)

    report = (tmp_path / REPORT_FILE).read_text()

    assert "| 0.02 s | 130.00 s | 134.00 s |" in report


def test_the_limit_holds_if_no_more_got_in_than_it_allows() -> None:
    """Also if the gateway took them long after the Bot had given up on them."""
    taken = [submit(number, answered=None) for number in range(210)]
    refused = [submit(210, failure="HTTP 429")]
    orders = [saved(number, created=number * 10 / 209) for number in range(210)]

    found, problems = check_limit([*taken, *refused], orders, 100, 10)

    assert (found.saved, found.refused, found.allowed, problems) == (210, 1, 210, [])
    _, broken = check_limit([*taken, *refused], [*orders, orders[0]], 100, 10)
    assert "211 Orders in and may have 210" in broken[0]


def test_a_limit_that_was_never_reached_is_not_shown_to_hold() -> None:
    _, problems = check_limit([submit()], [saved()], 100, 10)

    assert "never refused" in problems[0]


def test_every_order_must_be_the_one_its_bot_was_told_of() -> None:
    submits = [submit(0), submit(1, account=BOB)]
    own = {ALICE.id, BOB.id}

    assert order_problems(submits, by_key(saved(0), saved(1, account=BOB)), own) == []
    [gone] = order_problems(submits, by_key(saved(0)), own)
    [misplaced] = order_problems(submits, by_key(saved(0), saved(1)), own)
    [foreign] = order_problems(submits[:1], by_key(saved(0), saved(7)), own)
    assert "gone" in gone
    assert "another Bot" in misplaced
    assert "other than this run's Bots" in foreign


def test_a_refused_submit_must_not_be_saved() -> None:
    refused = submit(failure=REFUSED)

    assert order_problems([refused], {}, {ALICE.id}) == []
    assert (
        "refused for overload and saved"
        in order_problems([refused], by_key(saved()), {ALICE.id})[0]
    )
    refused.is_resent = True
    assert order_problems([refused], by_key(saved()), {ALICE.id}) == []


def test_a_bot_within_its_limit_must_not_be_refused() -> None:
    limited = [submit(failure="HTTP 429")]

    assert "within their submit limit" in order_problems(limited, {}, {ALICE.id})[0]
    assert order_problems(limited, {}, {BOB.id}) == []


@pytest.mark.parametrize("status", ["200 OK", "404 Not Found"])
def test_a_gateway_that_shows_another_account_is_a_breach(status: str) -> None:
    async def probe() -> Prober:
        async with (
            server(lambda: http(status, [{"id": str(UUID(int=9))}])) as url,
            Bots(url, [ALICE, BOB], Instruction("BTCUSDT", "1"), Clock()) as bots,
        ):
            prober = Prober(bots, "probe")
            bots.owners[UUID(int=9)] = UUID(int=3)
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(prober.run(), 0.5)
            return prober

    prober = asyncio.run(probe())

    if status == "200 OK":
        assert len(prober.breaches) == 5
    else:
        assert prober.breaches == []
        assert prober.result().refused == 4
        assert prober.problems() == ["no probe of the isolation got an answer"]


def test_keys_are_kept_where_only_the_owner_reads_them(tmp_path: Path) -> None:
    path = tmp_path / "made" / "accounts.json"

    save_accounts(path, [ALICE])
    save_accounts(path, [ALICE, BOB])

    assert path.stat().st_mode & 0o777 == 0o600
    assert load_accounts(path) == [ALICE, BOB]
    assert "alice-key" not in repr(load_accounts(path))


def test_a_file_that_others_can_read_or_that_is_damaged_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "accounts.json"
    save_accounts(path, [ALICE])
    path.chmod(0o640)
    with pytest.raises(AccountsFileError, match="chmod 600"):
        load_accounts(path)

    path.chmod(0o600)
    path.write_text('{"accounts": [{"id": "x", "api_key": "alice-key"}]}')
    with pytest.raises(AccountsFileError) as refused:
        load_accounts(path)
    assert "alice-key" not in str(refused.value)
    with pytest.raises(AccountsFileError, match="provision"):
        load_accounts(tmp_path / "other.json")


def test_keys_are_never_put_where_git_would_take_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("/data/*\n")
    monkeypatch.chdir(tmp_path)

    refuse_tracked_path(Path("data/loadtest/accounts.json"))
    assert main(["provision", "--project", "p", "--accounts", "src/data/accounts.json"]) == 1
    assert "git does not ignore" in capsys.readouterr().err


def test_a_password_in_the_gateways_address_is_refused_and_not_shown(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("MERIDIAN_GATEWAY_URL", "https://user:hunter2@gateway.test")

    assert main(["provision", "--project", "p"]) == 1
    assert "hunter2" not in capsys.readouterr().err


def test_too_few_open_files_are_refused_before_any_load() -> None:
    with pytest.raises(ValueError, match="ulimit"):
        allow_connections(2000, 500, lambda: (256, 1024))


@pytest.mark.parametrize("missing", ["--project", "--target"])
def test_the_stack_under_load_is_never_guessed(missing: str) -> None:
    arguments = ["run", "--project", "some-stack", "--target", "test"]
    position = arguments.index(missing)

    with pytest.raises(SystemExit):
        main([*arguments[:position], *arguments[position + 2 :]])


def test_a_load_test_without_accounts_says_what_to_do(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    accounts = str(tmp_path / "accounts.json")

    assert main(["run", "--project", "p", "--target", "t", "--accounts", accounts]) == 1
    assert "run `provision` first" in capsys.readouterr().err
