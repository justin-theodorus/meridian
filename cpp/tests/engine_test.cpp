#include "meridian/engine/engine.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <random>
#include <set>
#include <stdexcept>
#include <string>
#include <utility>
#include <variant>
#include <vector>

namespace {

using meridian::engine::Command;
using meridian::engine::Engine;
using meridian::engine::Event;
using meridian::engine::FillId;
using meridian::engine::OrderAccepted;
using meridian::engine::OrderFilled;
using meridian::engine::OrderId;
using meridian::engine::Price;
using meridian::engine::Quantity;
using meridian::engine::Side;
using meridian::engine::SubmitOrder;
using testing::ElementsAre;

const std::string kBtc = "BTCUSDT";
const std::string kEth = "ETHUSDT";

Command submit(std::uint64_t offset, Side side, std::int64_t price, std::int64_t quantity,
               const std::string& symbol = kBtc) {
    return {offset, SubmitOrder{symbol, side, Price{price}, Quantity{quantity}}};
}

Event accepted(std::uint64_t order, Side side, std::int64_t price, std::int64_t quantity,
               const std::string& symbol = kBtc) {
    return OrderAccepted{OrderId{order}, symbol, side, Price{price}, Quantity{quantity}};
}

struct Fill {
    std::int64_t price;
    std::int64_t quantity;
    std::int64_t remaining;
};

Event filled(FillId id, std::uint64_t order, Side side, Fill fill,
             const std::string& symbol = kBtc) {
    return OrderFilled{id,
                       OrderId{order},
                       symbol,
                       side,
                       Price{fill.price},
                       Quantity{fill.quantity},
                       Quantity{fill.remaining}};
}

std::vector<Event> process(Engine& engine, const Command& command) {
    const auto events = engine.process(command);
    return {events.begin(), events.end()};
}

std::vector<Event> process_all(Engine& engine, const std::vector<Command>& commands) {
    std::vector<Event> all;
    for (const auto& command : commands) {
        const auto events = engine.process(command);
        all.insert(all.end(), events.begin(), events.end());
    }
    return all;
}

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

    EXPECT_EQ(engine.output_hash(), 0xade6f12f837c4a25U);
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

TEST(Engine, RefusesNonPositivePricesAndQuantitiesWithoutUsingTheOffset) {
    Engine engine;
    EXPECT_THROW(engine.process(submit(1, Side::Buy, 0, 5)), std::invalid_argument);
    EXPECT_THROW(engine.process(submit(1, Side::Buy, -1, 5)), std::invalid_argument);
    EXPECT_THROW(engine.process(submit(1, Side::Buy, 100, 0)), std::invalid_argument);
    EXPECT_THROW(engine.process(submit(1, Side::Buy, 100, -1)), std::invalid_argument);

    EXPECT_THAT(process(engine, submit(1, Side::Buy, 100, 5)),
                ElementsAre(accepted(1, Side::Buy, 100, 5)));
}

}  // namespace
