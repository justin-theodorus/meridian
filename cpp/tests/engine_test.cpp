#include "meridian/engine/engine.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <variant>
#include <vector>

#include "engine_messages.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using ::testing::ElementsAre;

// Crowds a few prices on two symbols so that matches, partial fills and queues are all common.
std::vector<Command> random_commands(std::uint32_t seed, std::uint64_t count) {
    std::mt19937 random(seed);
    const auto pick = [&random](std::uint32_t choices) {
        return static_cast<std::int64_t>(random() % choices);
    };
    std::vector<Command> commands;
    for (std::uint64_t offset = 0; offset < count; ++offset) {
        const auto side = pick(2) == 0 ? Side::Buy : Side::Sell;
        const auto price = 100 + pick(10);
        const auto quantity = 1 + pick(20);
        commands.push_back(submit(offset, side, price, quantity, pick(2) == 0 ? kBtc : kEth));
    }
    return commands;
}

TEST(Engine, AcceptsAnOrderThatDoesNotCross) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 101, 5));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 100, 5)),
                ElementsAre(accepted(2, Side::Buy, 100, 5)));
}

TEST(Engine, FillsBothOrdersWhenPricesMeet) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 100, 5)),
                ElementsAre(accepted(2, Side::Buy, 100, 5),
                            filled({2, 0}, 2, Side::Buy, {100, 5, 0}),
                            filled({2, 1}, 1, Side::Sell, {100, 5, 0})));
}

TEST(Engine, CanceledOrderNoLongerFills) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));
    engine.process(submit(2, Side::Sell, 100, 5));
    engine.process(submit(3, Side::Buy, 100, 2));

    EXPECT_THAT(process(engine, cancel(4, 1)), ElementsAre(canceled(1, 3)));
    EXPECT_THAT(process(engine, submit(5, Side::Buy, 100, 5)),
                ElementsAre(accepted(5, Side::Buy, 100, 5),
                            filled({5, 0}, 5, Side::Buy, {100, 5, 0}),
                            filled({5, 1}, 2, Side::Sell, {100, 5, 0})));
}

TEST(Engine, RejectsTheCancelOfAnOrderThatIsNotOpen) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(submit(3, Side::Buy, 100, 5));
    engine.process(cancel(4, 3));

    // Filled while resting, filled on arrival, canceled already, never submitted, another symbol's.
    EXPECT_THAT(process(engine, cancel(5, 1)), ElementsAre(cancel_rejected(1)));
    EXPECT_THAT(process(engine, cancel(6, 2)), ElementsAre(cancel_rejected(2)));
    EXPECT_THAT(process(engine, cancel(7, 3)), ElementsAre(cancel_rejected(3)));
    EXPECT_THAT(process(engine, cancel(8, 99)), ElementsAre(cancel_rejected(99)));
    engine.process(submit(9, Side::Buy, 100, 5));
    EXPECT_THAT(process(engine, cancel(10, 9, kEth)), ElementsAre(cancel_rejected(9, kEth)));
}

TEST(Engine, FillsACrossingBuyAtTheRestingPrice) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 105, 5)),
                ElementsAre(accepted(2, Side::Buy, 105, 5),
                            filled({2, 0}, 2, Side::Buy, {100, 5, 0}),
                            filled({2, 1}, 1, Side::Sell, {100, 5, 0})));
}

TEST(Engine, FillsACrossingSellAtTheRestingPrice) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 105, 5));

    EXPECT_THAT(process(engine, submit(2, Side::Sell, 100, 5)),
                ElementsAre(accepted(2, Side::Sell, 100, 5),
                            filled({2, 0}, 2, Side::Sell, {105, 5, 0}),
                            filled({2, 1}, 1, Side::Buy, {105, 5, 0})));
}

TEST(Engine, FillsTheLowestSellPricesFirst) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 102, 1));
    engine.process(submit(2, Side::Sell, 100, 1));
    engine.process(submit(3, Side::Sell, 101, 1));

    EXPECT_THAT(process(engine, submit(4, Side::Buy, 101, 3)),
                ElementsAre(accepted(4, Side::Buy, 101, 3),
                            filled({4, 0}, 4, Side::Buy, {100, 1, 2}),
                            filled({4, 1}, 2, Side::Sell, {100, 1, 0}),
                            filled({4, 2}, 4, Side::Buy, {101, 1, 1}),
                            filled({4, 3}, 3, Side::Sell, {101, 1, 0})));
}

TEST(Engine, FillsTheHighestBuyPricesFirst) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 100, 1));
    engine.process(submit(2, Side::Buy, 102, 1));
    engine.process(submit(3, Side::Buy, 101, 1));

    EXPECT_THAT(process(engine, submit(4, Side::Sell, 101, 3)),
                ElementsAre(accepted(4, Side::Sell, 101, 3),
                            filled({4, 0}, 4, Side::Sell, {102, 1, 2}),
                            filled({4, 1}, 2, Side::Buy, {102, 1, 0}),
                            filled({4, 2}, 4, Side::Sell, {101, 1, 1}),
                            filled({4, 3}, 3, Side::Buy, {101, 1, 0})));
}

TEST(Engine, FillsOrdersAtOnePriceInArrivalOrder) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 2));
    engine.process(submit(2, Side::Sell, 100, 2));

    EXPECT_THAT(process(engine, submit(3, Side::Buy, 100, 3)),
                ElementsAre(accepted(3, Side::Buy, 100, 3),
                            filled({3, 0}, 3, Side::Buy, {100, 2, 1}),
                            filled({3, 1}, 1, Side::Sell, {100, 2, 0}),
                            filled({3, 2}, 3, Side::Buy, {100, 1, 0}),
                            filled({3, 3}, 2, Side::Sell, {100, 1, 1})));
}

TEST(Engine, KeepsTimePriorityAfterAPartialFill) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));
    engine.process(submit(2, Side::Sell, 100, 5));
    engine.process(submit(3, Side::Buy, 100, 2));

    EXPECT_THAT(process(engine, submit(4, Side::Buy, 100, 3)),
                ElementsAre(accepted(4, Side::Buy, 100, 3),
                            filled({4, 0}, 4, Side::Buy, {100, 3, 0}),
                            filled({4, 1}, 1, Side::Sell, {100, 3, 0})));
}

TEST(Engine, RestsTheRemainderOfAPartlyFilledOrder) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 2));
    engine.process(submit(2, Side::Buy, 101, 5));

    EXPECT_THAT(process(engine, submit(3, Side::Sell, 99, 3)),
                ElementsAre(accepted(3, Side::Sell, 99, 3),
                            filled({3, 0}, 3, Side::Sell, {101, 3, 0}),
                            filled({3, 1}, 2, Side::Buy, {101, 3, 0})));
}

TEST(Engine, NeverFillsAFinishedOrderAgain) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, submit(3, Side::Buy, 100, 5)),
                ElementsAre(accepted(3, Side::Buy, 100, 5)));
}

TEST(Engine, KeepsOneBookPerSymbol) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5, kBtc));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 100, 5, kEth)),
                ElementsAre(accepted(2, Side::Buy, 100, 5, kEth)));
    EXPECT_THAT(process(engine, submit(3, Side::Sell, 100, 5, kEth)),
                ElementsAre(accepted(3, Side::Sell, 100, 5, kEth),
                            filled({3, 0}, 3, Side::Sell, {100, 5, 0}, kEth),
                            filled({3, 1}, 2, Side::Buy, {100, 5, 0}, kEth)));
}

TEST(Engine, DerivesUniqueFillIdsFromTheCausingTapeOffset) {
    Engine engine;
    std::set<FillId> seen;
    for (const auto& command : random_commands(7, 2000)) {
        for (const auto& event : engine.process(command)) {
            if (const auto* fill = std::get_if<OrderFilled>(&event)) {
                EXPECT_EQ(fill->fill_id.tape_offset, command.tape_offset);
                EXPECT_TRUE(seen.insert(fill->fill_id).second);
            }
        }
    }
    EXPECT_FALSE(seen.empty());
}

TEST(Engine, ReplaysTheSameCommandsToTheSameEventsAndHash) {
    const auto commands = random_commands(42, 5000);
    Engine first;
    Engine second;

    EXPECT_EQ(process_all(first, commands), process_all(second, commands));
    EXPECT_EQ(first.output_hash(), second.output_hash());
}

TEST(Engine, ChangesTheHashWithEveryEvent) {
    Engine engine;
    std::set<std::uint64_t> hashes{engine.output_hash()};
    for (const auto& command : random_commands(3, 500)) {
        engine.process(command);
        EXPECT_TRUE(hashes.insert(engine.output_hash()).second);
    }
}

// Computed outside this codebase from the byte encoding documented in output_hash.hpp. It pins the
// hash across platforms, so a change here means every recorded output hash is void.
TEST(Engine, ProducesTheDocumentedHash) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 2));
    engine.process(submit(2, Side::Buy, 101, 5));

    EXPECT_EQ(engine.output_hash(), 0xf8691ee4ed84d7fbU);

    Engine market_only;
    market_only.process({1, BookSnapshot{kBtc, {bid(100, 2)}}});

    EXPECT_EQ(market_only.output_hash(), 0x37756d9d797b2fd9U);

    Engine order_kinds;
    order_kinds.process(ioc(1, Side::Buy, 100, 5));
    order_kinds.process(market(2, Side::Sell, 5));
    order_kinds.process(submit(3, Side::Buy, 100, 0));
    order_kinds.process(cancel(4, 1));

    EXPECT_EQ(order_kinds.output_hash(), 0xefc476869fae89c7U);

    // The first case again, now with a fee of one unit on the taker's fill.
    Engine with_fees(QueueModel::Proportional, FeeRates{.maker = 0, .taker = 100'000});
    with_fees.process(submit(1, Side::Sell, 100, 2));
    with_fees.process(submit(2, Side::Buy, 101, 5));

    EXPECT_EQ(with_fees.output_hash(), 0x2d755b069b96f5dbU);
}

TEST(Engine, HashesDifferentEventsDifferently) {
    const auto hash_after = [](const std::vector<Command>& commands) {
        Engine engine;
        process_all(engine, commands);
        return engine.output_hash();
    };
    const std::set<std::uint64_t> hashes{
        hash_after({submit(1, Side::Buy, 100, 5)}),       hash_after({submit(2, Side::Buy, 100, 5)}),
        hash_after({submit(1, Side::Sell, 100, 5)}),      hash_after({submit(1, Side::Buy, 101, 5)}),
        hash_after({submit(1, Side::Buy, 100, 6)}),       hash_after({submit(1, Side::Buy, 5, 100)}),
        hash_after({submit(1, Side::Buy, 100, 5, kEth)}),
    };
    EXPECT_EQ(hashes.size(), 7U);
}

TEST(Engine, RefusesATapeOffsetThatDoesNotIncrease) {
    Engine engine;
    engine.process(submit(5, Side::Sell, 100, 5));
    const auto hash = engine.output_hash();

    EXPECT_THROW(engine.process(submit(5, Side::Buy, 100, 5)), std::invalid_argument);
    EXPECT_THROW(engine.process(submit(4, Side::Buy, 100, 5)), std::invalid_argument);

    EXPECT_EQ(engine.output_hash(), hash);
}

}  // namespace
