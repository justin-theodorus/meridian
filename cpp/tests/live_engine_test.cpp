#include "meridian/engine/live_engine.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <chrono>
#include <cstdint>
#include <mutex>
#include <condition_variable>
#include <stdexcept>
#include <string>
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
                     OrderKind kind = kLimitGtc) {
    std::string payload(16, 'a');
    append_text(payload, "client-" + std::to_string(offset));
    append_text(payload, kBtc);
    append_le(payload, static_cast<std::uint8_t>(side == Side::Buy ? 1 : 2));
    append_le(payload, kind.type);
    append_le(payload, kind.time_in_force);
    append_le(payload, price);
    append_le(payload, quantity);
    return {offset, timestamp_of(offset), kSubmit, payload};
}

Record cancel_record(std::uint64_t offset, std::uint64_t order) {
    std::string payload;
    append_text(payload, kBtc);
    append_le(payload, order);
    return {offset, timestamp_of(offset), kCancel, payload};
}

Record trade_record(std::uint64_t offset, Side aggressor, std::int64_t price, std::int64_t size) {
    std::string payload;
    append_le(payload, std::int64_t{6});
    append_text(payload, kBtc);
    append_le(payload, std::int64_t{5});
    append_le(payload, std::uint64_t{7});
    append_le(payload, static_cast<std::uint8_t>(aggressor == Side::Buy ? 1 : 2));
    append_le(payload, price);
    append_le(payload, size);
    return {offset, timestamp_of(offset), kTrade, payload};
}

Record snapshot_record(std::uint64_t offset, const std::vector<PriceLevel>& levels) {
    std::string payload;
    append_le(payload, std::int64_t{6});
    append_text(payload, kBtc);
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
    EXPECT_EQ(live.progress().matched_to, 0U);

    for (const auto& record : session()) {
        push(live, record);
    }
    live.stop();
    const LiveEngine recovered(tape.path(), [] {});

    EXPECT_EQ(live.progress().matched_to, session().size());
    EXPECT_EQ(recovered.progress(), live.progress());
    EXPECT_NE(live.progress().output_hash, LiveEngine(empty.path(), [] {}).progress().output_hash);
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

    EXPECT_EQ(LiveEngine(tape.path(), [] {}).progress().matched_to, 1);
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

TEST(LiveEngine, RefusesAnOrderKindItDoesNotKnow) {
    for (const auto unknown : {OrderKind{3, 1}, OrderKind{1, 3}}) {
        const TapeDirectory tape;
        tape.write_segment({submit_record(0, Side::Sell, 100, 5, unknown)});

        EXPECT_THROW(LiveEngine(tape.path(), [] {}), TapeCorruptError);
    }
}

}  // namespace
