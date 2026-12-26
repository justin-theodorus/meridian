#include "meridian/engine/live_engine.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <mutex>
#include <set>
#include <stdexcept>
#include <string>
#include <thread>
#include <variant>
#include <vector>

#include "engine_messages.hpp"
#include "tape_files.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using meridian::tape::TapeCorruptError;
using meridian::tape::testing::append_le;
using meridian::tape::testing::Record;
using meridian::tape::testing::TapeDirectory;
using ::testing::ElementsAre;
using ::testing::IsEmpty;
using ::testing::IsSupersetOf;

// Record types and layouts as src/meridian/simulator/tape_codec.py and
// src/meridian/marketdata/tape_codec.py document them.
constexpr std::uint16_t kBookSnapshot = 16;
constexpr std::uint16_t kTrade = 18;
constexpr std::uint16_t kSubmit = 256;
constexpr std::uint16_t kCancel = 257;
constexpr std::uint16_t kQueueModel = 258;

void append_text(std::string& out, const std::string& text) {
    append_le(out, static_cast<std::uint8_t>(text.size()));
    out += text;
}

std::int64_t timestamp_of(std::uint64_t offset) {
    return static_cast<std::int64_t>(offset) * 10;
}

// The codes of a submit record's order type and time in force.
struct OrderKind {
    std::uint8_t type;
    std::uint8_t time_in_force;
};
constexpr OrderKind kLimitGtc{1, 1};
constexpr OrderKind kLimitIoc{1, 2};
constexpr OrderKind kMarketIoc{2, 2};

Record submit_record(std::uint64_t offset, Side side, std::int64_t price, std::int64_t quantity,
                     OrderKind kind = kLimitGtc, const std::string& symbol = kBtc) {
    std::string payload(16, 'a');
    append_text(payload, "client-" + std::to_string(offset));
    append_text(payload, symbol);
    append_le(payload, static_cast<std::uint8_t>(side == Side::Buy ? 1 : 2));
    append_le(payload, kind.type);
    append_le(payload, kind.time_in_force);
    append_le(payload, price);
    append_le(payload, quantity);
    return {offset, timestamp_of(offset), kSubmit, payload};
}

Record cancel_record(std::uint64_t offset, std::uint64_t order,
                     const std::string& symbol = kBtc) {
    std::string payload;
    append_text(payload, symbol);
    append_le(payload, order);
    return {offset, timestamp_of(offset), kCancel, payload};
}

Record trade_record(std::uint64_t offset, Side aggressor, std::int64_t price, std::int64_t size,
                    const std::string& symbol = kBtc) {
    std::string payload;
    append_le(payload, std::int64_t{6});
    append_text(payload, symbol);
    append_le(payload, std::int64_t{5});
    append_le(payload, std::uint64_t{7});
    append_le(payload, static_cast<std::uint8_t>(aggressor == Side::Buy ? 1 : 2));
    append_le(payload, price);
    append_le(payload, size);
    return {offset, timestamp_of(offset), kTrade, payload};
}

Record snapshot_record(std::uint64_t offset, const std::vector<PriceLevel>& levels,
                       const std::string& symbol = kBtc) {
    std::string payload;
    append_le(payload, std::int64_t{6});
    append_text(payload, symbol);
    append_le(payload, std::uint64_t{7});
    append_le(payload, static_cast<std::uint32_t>(levels.size()));
    for (const auto& level : levels) {
        append_le(payload, static_cast<std::uint8_t>(level.side == Side::Buy ? 1 : 2));
        append_le(payload, level.price.units);
        append_le(payload, level.size.units);
    }
    return {offset, timestamp_of(offset), kBookSnapshot, payload};
}

Record queue_model_record(std::uint64_t offset, std::uint8_t code) {
    std::string payload;
    append_le(payload, code);
    return {offset, timestamp_of(offset), kQueueModel, payload};
}

// Lets the test wait for the engine's thread.
class Signal {
public:
    void set() {
        {
            const std::scoped_lock lock(mutex_);
            is_set_ = true;
        }
        condition_.notify_one();
    }

    void wait() {
        std::unique_lock lock(mutex_);
        ASSERT_TRUE(condition_.wait_for(lock, std::chrono::seconds(10), [&] { return is_set_; }));
        is_set_ = false;
    }

private:
    std::mutex mutex_;
    std::condition_variable condition_;
    bool is_set_ = false;
};

void push(LiveEngine& engine, const Record& record) {
    engine.push({record.offset, record.timestamp_ns, record.record_type, record.payload});
}

struct Seen {
    std::uint64_t tape_offset;
    std::int64_t timestamp_ns;
    Event event;
    bool operator==(const Seen&) const = default;
};

std::vector<Seen> take(LiveEngine& engine) {
    std::vector<Seen> seen;
    for (const auto& event : engine.take_events()) {
        seen.push_back({event.tape_offset, event.timestamp_ns, event.event});
    }
    return seen;
}

std::vector<Record> session() {
    return {submit_record(0, Side::Sell, 100, 5), submit_record(1, Side::Buy, 90, 3),
            submit_record(2, Side::Buy, 100, 2), trade_record(3, Side::Buy, 101, 1),
            cancel_record(4, 1), cancel_record(5, 1)};
}

const std::vector<Seen> kSessionEvents = {
    {0, 0, accepted(0, Side::Sell, 100, 5)},  {1, 10, accepted(1, Side::Buy, 90, 3)},
    {2, 20, accepted(2, Side::Buy, 100, 2)},  {2, 20, filled({2, 0}, 2, Side::Buy, {100, 2, 0})},
    {2, 20, filled({2, 1}, 0, Side::Sell, {100, 2, 3})},
    {3, 30, filled({3, 0}, 0, Side::Sell, {100, 3, 0})}, {4, 40, canceled(1, 3)},
    {5, 50, cancel_rejected(1)}};

TEST(LiveEngine, ReportsWhatPushedRecordsDoToOrders) {
    const TapeDirectory tape;
    LiveEngine engine(tape.path(), [] {});

    for (const auto& record : session()) {
        push(engine, record);
    }
    engine.stop();

    EXPECT_EQ(take(engine), kSessionEvents);
    EXPECT_THAT(take(engine), IsEmpty());
}

TEST(LiveEngine, RepeatsEveryEventOfTheTapeItStartsFrom) {
    const TapeDirectory tape;
    tape.write_segment(session());

    LiveEngine engine(tape.path(), [] {});

    EXPECT_EQ(take(engine), kSessionEvents);
    std::vector<std::uint64_t> orders;
    for (const auto& record : engine.recovered_orders()) {
        orders.push_back(record.tape_offset);
    }
    EXPECT_THAT(orders, ElementsAre(0, 1, 2, 4, 5));
    EXPECT_EQ(engine.recovered_orders().front().payload, session().front().payload);
}

TEST(LiveEngine, MatchesNewRecordsAgainstTheRecoveredBook) {
    const TapeDirectory tape;
    tape.write_segment({submit_record(0, Side::Sell, 100, 5)});
    LiveEngine engine(tape.path(), [] {});
    static_cast<void>(engine.take_events());

    push(engine, submit_record(1, Side::Buy, 100, 5));
    engine.stop();

    EXPECT_THAT(take(engine), ElementsAre(Seen{1, 10, accepted(1, Side::Buy, 100, 5)},
                                          Seen{1, 10, filled({1, 0}, 1, Side::Buy, {100, 5, 0})},
                                          Seen{1, 10, filled({1, 1}, 0, Side::Sell, {100, 5, 0})}));
}

TEST(LiveEngine, ReportsTheSameProgressOnceItHasReplayedTheTape) {
    const TapeDirectory empty;
    const TapeDirectory tape;
    tape.write_segment(session());
    LiveEngine live(empty.path(), [] {});
    EXPECT_EQ(live.matched_to(), 0U);
    EXPECT_THAT(live.progress(), IsEmpty());

    for (const auto& record : session()) {
        push(live, record);
    }
    live.stop();
    const LiveEngine recovered(tape.path(), [] {});

    EXPECT_EQ(live.matched_to(), session().size());
    EXPECT_EQ(live.progress().at(kBtc).matched_to, session().size());
    EXPECT_NE(live.progress().at(kBtc).output_hash, Engine().output_hash());
    EXPECT_EQ(recovered.matched_to(), live.matched_to());
    EXPECT_EQ(recovered.progress(), live.progress());
}

TEST(LiveEngine, KeepsTheLatestTopOfBookAcrossARestart) {
    const TapeDirectory tape;
    const std::vector<Record> records = {
        snapshot_record(0, {bid(100, 1), ask(102, 2)}),
        // Participant orders are not part of it.
        submit_record(1, Side::Buy, 101, 5), snapshot_record(2, {bid(99, 3)})};
    LiveEngine live(tape.path(), [] {});
    EXPECT_EQ(Event{live.top_of_book(kBtc)}, top_of_book(std::nullopt, std::nullopt));

    for (const auto& record : records) {
        push(live, record);
    }
    live.stop();
    tape.write_segment(records);

    EXPECT_EQ(Event{live.top_of_book(kBtc)}, top_of_book(bid(99, 3), std::nullopt));
    EXPECT_EQ(LiveEngine(tape.path(), [] {}).top_of_book(kBtc), live.top_of_book(kBtc));
    EXPECT_EQ(live.top_of_book(kEth).symbol, kEth);
}

TEST(LiveEngine, SignalsNewEventsWhileItRuns) {
    const TapeDirectory tape;
    Signal has_events;
    LiveEngine engine(tape.path(), [&] { has_events.set(); });

    for (std::uint64_t offset = 0; offset < 100; ++offset) {
        push(engine, submit_record(offset, Side::Sell, 100, 5));
        has_events.wait();
        EXPECT_THAT(take(engine),
                    ElementsAre(Seen{offset, timestamp_of(offset),
                                     accepted(offset, Side::Sell, 100, 5)}));
    }
}

TEST(LiveEngine, WaitsForRoomInsteadOfDroppingRecords) {
    constexpr std::uint64_t kRecords = 50'000;
    const TapeDirectory tape;
    LiveEngine engine(tape.path(), [] {});

    for (std::uint64_t offset = 0; offset < kRecords; ++offset) {
        push(engine, submit_record(offset, Side::Sell, 100, 5));
    }
    engine.stop();

    EXPECT_EQ(engine.take_events().size(), kRecords);
}

TEST(LiveEngine, StopsForGoodAtARecordItCannotMatch) {
    const TapeDirectory tape;
    Signal has_failed;
    LiveEngine engine(tape.path(), [&] { has_failed.set(); });
    auto truncated = submit_record(0, Side::Sell, 100, 5);
    truncated.payload.pop_back();

    push(engine, truncated);
    has_failed.wait();

    EXPECT_THROW(static_cast<void>(engine.take_events()), TapeCorruptError);
    EXPECT_THROW(push(engine, submit_record(1, Side::Sell, 100, 5)), std::runtime_error);
}

TEST(LiveEngine, TakesItsQueueModelFromTheTape) {
    const TapeDirectory unnamed;
    unnamed.write_segment({submit_record(0, Side::Sell, 100, 5)});
    const TapeDirectory pessimistic;
    pessimistic.write_segment({queue_model_record(0, 2), submit_record(1, Side::Sell, 100, 5)});

    EXPECT_EQ(LiveEngine(unnamed.path(), [] {}).queue_model(), QueueModel::Proportional);
    LiveEngine engine(pessimistic.path(), [] {});
    EXPECT_EQ(engine.queue_model(), QueueModel::Pessimistic);
    EXPECT_THAT(take(engine),
                ElementsAre(Seen{1, 10, accepted(1, Side::Sell, 100, 5, kBtc,
                                                 QueueModel::Pessimistic)}));
    EXPECT_EQ(engine.recovered_orders().size(), 1);
}

TEST(LiveEngine, IsCaughtUpOnATapeThatOnlyNamesItsQueueModel) {
    const TapeDirectory tape;
    tape.write_segment({queue_model_record(0, 2)});

    EXPECT_EQ(LiveEngine(tape.path(), [] {}).matched_to(), 1);
}

TEST(LiveEngine, RefusesAQueueModelItDoesNotKnowOrThatComesLate) {
    const TapeDirectory unknown;
    unknown.write_segment({queue_model_record(0, 3)});
    const TapeDirectory late;
    late.write_segment({submit_record(0, Side::Sell, 100, 5), queue_model_record(1, 2)});

    EXPECT_THROW(LiveEngine(unknown.path(), [] {}), TapeCorruptError);
    EXPECT_THROW(LiveEngine(late.path(), [] {}), std::runtime_error);
}

TEST(LiveEngine, MatchesMarketAndIocOrdersFromTheTape) {
    const TapeDirectory tape;
    tape.write_segment({submit_record(0, Side::Sell, 100, 5),
                        submit_record(1, Side::Buy, 99, 1, kLimitIoc),
                        submit_record(2, Side::Buy, 0, 7, kMarketIoc)});
    LiveEngine engine(tape.path(), [] {});

    EXPECT_THAT(take(engine),
                ElementsAre(Seen{0, 0, accepted(0, Side::Sell, 100, 5)},
                            Seen{1, 10, accepted_ioc(1, Side::Buy, 99, 1)},
                            Seen{1, 10, expired(1, 1)},
                            Seen{2, 20, accepted_ioc(2, Side::Buy, std::nullopt, 7)},
                            Seen{2, 20, filled({2, 0}, 2, Side::Buy, {100, 5, 2})},
                            Seen{2, 20, filled({2, 1}, 0, Side::Sell, {100, 5, 0})},
                            Seen{2, 20, expired(2, 2)}));
}

// Both symbols trade, and neither one's records are at the same Tape offsets as in a session alone.
std::vector<Record> two_symbol_session() {
    return {queue_model_record(0, 2),
            snapshot_record(1, {bid(99, 4), ask(101, 6)}),
            snapshot_record(2, {bid(9, 40), ask(11, 60)}, kEth),
            submit_record(3, Side::Buy, 99, 5),
            submit_record(4, Side::Sell, 10, 7, kLimitGtc, kEth),
            submit_record(5, Side::Buy, 11, 9, kLimitGtc, kEth),
            submit_record(6, Side::Sell, 0, 2, kMarketIoc),
            trade_record(7, Side::Sell, 8, 1, kEth),
            trade_record(8, Side::Sell, 98, 1),
            submit_record(9, Side::Buy, 1, 1, kLimitGtc, kEth),
            cancel_record(10, 9, kEth),
            cancel_record(11, 9)};
}

std::vector<Record> only(const std::string& symbol, const std::vector<Record>& records) {
    std::vector<Record> kept;
    for (const auto& record : records) {
        if (record.record_type == kQueueModel ||
            record.payload.find(symbol) != std::string::npos) {
            kept.push_back(record);
        }
    }
    return kept;
}

TEST(LiveEngine, MatchesEachSymbolAsIfItWereAlone) {
    const auto records = two_symbol_session();
    const TapeDirectory empty;
    const TapeDirectory tape;
    tape.write_segment(records);
    LiveEngine both(empty.path(), [] {});
    for (const auto& record : records) {
        push(both, record);
    }
    both.stop();
    LiveEngine recovered(tape.path(), [] {});
    const auto events = take(both);

    EXPECT_EQ(take(recovered), events);
    EXPECT_EQ(recovered.progress(), both.progress());
    ASSERT_EQ(both.progress().size(), 2U);
    std::size_t events_alone = 0;
    for (const auto& symbol : {kBtc, kEth}) {
        LiveEngine alone(empty.path(), [] {});
        for (const auto& record : only(symbol, records)) {
            push(alone, record);
        }
        alone.stop();

        EXPECT_EQ(alone.progress().at(symbol).output_hash, both.progress().at(symbol).output_hash);
        EXPECT_EQ(alone.top_of_book(symbol), both.top_of_book(symbol));
        const auto expected = take(alone);
        EXPECT_THAT(events, IsSupersetOf(expected));
        events_alone += expected.size();
    }
    EXPECT_EQ(events.size(), events_alone);
}

// Until every symbol had an engine of its own, one engine matched the whole Tape. Tapes from then
// must keep their order and fill IDs.
TEST(LiveEngine, RecoversATapeToWhatOneEngineForAllSymbolsMadeOfIt) {
    const TapeDirectory tape;
    tape.write_segment(two_symbol_session());
    LiveEngine recovered(tape.path(), [] {});

    Engine shared(QueueModel::Pessimistic);
    std::vector<Event> expected;
    for (const auto& command : std::vector<Command>{
             {1, BookSnapshot{kBtc, {bid(99, 4), ask(101, 6)}}},
             {2, BookSnapshot{kEth, {bid(9, 40), ask(11, 60)}}},
             submit(3, Side::Buy, 99, 5),
             submit(4, Side::Sell, 10, 7, kEth),
             submit(5, Side::Buy, 11, 9, kEth),
             market(6, Side::Sell, 2),
             {7, Trade{kEth, Side::Sell, Price{8}, Quantity{1}}},
             {8, Trade{kBtc, Side::Sell, Price{98}, Quantity{1}}},
             submit(9, Side::Buy, 1, 1, kEth),
             cancel(10, 9, kEth),
             cancel(11, 9),
         }) {
        for (const auto& event : process(shared, command)) {
            if (!std::holds_alternative<TopOfBookChanged>(event)) {
                expected.push_back(event);
            }
        }
    }
    std::vector<Event> events;
    std::vector<FillId> fill_ids;
    for (const auto& seen : take(recovered)) {
        events.push_back(seen.event);
        if (const auto* fill = std::get_if<OrderFilled>(&seen.event)) {
            fill_ids.push_back(fill->fill_id);
        }
    }

    EXPECT_EQ(events, expected);
    EXPECT_THAT(fill_ids, ElementsAre(FillId{5, 0}, FillId{5, 1}, FillId{5, 2}, FillId{6, 0},
                                      FillId{8, 0}));
}

TEST(LiveEngine, RunsEachSymbolOnItsOwnThread) {
    const TapeDirectory tape;
    std::mutex mutex;
    std::set<std::thread::id> threads;
    LiveEngine engine(tape.path(), [&] {
        const std::scoped_lock lock(mutex);
        threads.insert(std::this_thread::get_id());
    });

    for (std::uint64_t offset = 0; offset < 10; ++offset) {
        push(engine, submit_record(offset, Side::Sell, 100, 5, kLimitGtc,
                                   offset % 2 == 0 ? kBtc : kEth));
    }
    engine.stop();

    EXPECT_EQ(threads.size(), 2U);
    EXPECT_FALSE(threads.contains(std::this_thread::get_id()));
}

TEST(LiveEngine, ReturnsEventsInTapeOrderWhenOneSymbolIsBehind) {
    const TapeDirectory tape;
    Signal btc_is_busy;
    Signal btc_may_go_on;
    Signal has_events;
    std::atomic<int> calls = 0;
    LiveEngine engine(tape.path(), [&] {
        if (calls++ == 0) {
            btc_is_busy.set();
            btc_may_go_on.wait();
        }
        has_events.set();
    });
    push(engine, submit_record(0, Side::Sell, 100, 5));
    btc_is_busy.wait();

    push(engine, trade_record(1, Side::Sell, 50, 1));
    push(engine, submit_record(2, Side::Sell, 10, 5, kLimitGtc, kEth));
    has_events.wait();

    // ETHUSDT got through its record while BTCUSDT has one before it to go.
    EXPECT_EQ(engine.progress().at(kEth).matched_to, 3U);
    EXPECT_EQ(engine.progress().at(kBtc).matched_to, 1U);
    EXPECT_EQ(engine.matched_to(), 1U);
    EXPECT_THAT(take(engine), ElementsAre(Seen{0, 0, accepted(0, Side::Sell, 100, 5)}));

    // The trade does nothing to an order, but what waits for it can now be taken.
    btc_may_go_on.set();
    std::vector<Seen> held;
    while (held.empty()) {
        has_events.wait();
        held = take(engine);
    }
    EXPECT_THAT(held, ElementsAre(Seen{2, 20, accepted(2, Side::Sell, 10, 5, kEth)}));
    EXPECT_EQ(engine.matched_to(), 3U);
}

TEST(LiveEngine, NeverReturnsAnEventOlderThanOneItReturnedBefore) {
    constexpr std::uint64_t kRecords = 20'000;
    const TapeDirectory tape;
    LiveEngine engine(tape.path(), [] {});
    std::vector<std::uint64_t> offsets;
    const auto take_offsets = [&] {
        for (const auto& event : engine.take_events()) {
            offsets.push_back(event.tape_offset);
        }
    };

    std::uint64_t matched_to = 0;
    for (std::uint64_t offset = 0; offset < kRecords; ++offset) {
        // Runs of one symbol, so that the engines take turns in being behind.
        push(engine, submit_record(offset, Side::Sell, 100, 5, kLimitGtc,
                                   offset / 100 % 2 == 0 ? kBtc : kEth));
        EXPECT_GE(engine.matched_to(), matched_to);
        matched_to = engine.matched_to();
        take_offsets();
    }
    engine.stop();
    take_offsets();

    EXPECT_EQ(offsets.size(), kRecords);
    EXPECT_TRUE(std::ranges::is_sorted(offsets));
}

TEST(LiveEngine, StopsForGoodAtARecordItCannotAssignToASymbol) {
    const auto repeated = submit_record(0, Side::Sell, 100, 5, kLimitGtc, kEth);
    for (const auto& unusable : {Record{1, 10, kCancel, ""}, Record{1, 10, 999, ""}, repeated}) {
        const TapeDirectory tape;
        LiveEngine engine(tape.path(), [] {});
        push(engine, submit_record(0, Side::Sell, 100, 5));

        EXPECT_ANY_THROW(push(engine, unusable));
        EXPECT_ANY_THROW(static_cast<void>(engine.take_events()));
        EXPECT_THROW(push(engine, submit_record(2, Side::Sell, 100, 5)), std::runtime_error);
    }
}

TEST(LiveEngine, RefusesAnOrderKindItDoesNotKnow) {
    for (const auto unknown : {OrderKind{3, 1}, OrderKind{1, 3}}) {
        const TapeDirectory tape;
        tape.write_segment({submit_record(0, Side::Sell, 100, 5, unknown)});

        EXPECT_THROW(LiveEngine(tape.path(), [] {}), TapeCorruptError);
    }
}

}  // namespace
