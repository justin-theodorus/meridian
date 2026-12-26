// Fees on fills: which rate a fill pays, how it is rounded, and that it is part of the output hash.

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <limits>
#include <stdexcept>
#include <variant>
#include <vector>

#include "engine_messages.hpp"
#include "meridian/engine/engine.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using ::testing::ElementsAre;

constexpr std::int64_t kOne = 100'000'000;
constexpr std::int64_t kLargest = std::numeric_limits<std::int64_t>::max();
// 0.05 and 0.1 percent.
constexpr FeeRates kRates{.maker = 50'000, .taker = 100'000};

std::vector<std::int64_t> fees(Engine& engine, const Command& command) {
    std::vector<std::int64_t> fees;
    for (const auto& event : engine.process(command)) {
        if (const auto* fill = std::get_if<OrderFilled>(&event)) {
            fees.push_back(fill->fee.units);
        }
    }
    return fees;
}

Engine with_fees(FeeRates rates) {
    return Engine(QueueModel::Proportional, rates);
}

TEST(Fees, AreZeroByDefault) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100 * kOne, kOne));

    EXPECT_THAT(fees(engine, submit(2, Side::Buy, 100 * kOne, kOne)), ElementsAre(0, 0));
}

TEST(Fees, ChargeTheIncomingOrderTheTakerRateAndTheRestingOneTheMakerRate) {
    auto engine = with_fees(kRates);
    engine.process(submit(1, Side::Sell, 100 * kOne, 2 * kOne));

    // On a value of 200: 0.2 and 0.1.
    EXPECT_THAT(fees(engine, submit(2, Side::Buy, 100 * kOne, 2 * kOne)),
                ElementsAre(20'000'000, 10'000'000));
}

TEST(Fees, ChargeTheTakerRateAgainstMarketLiquidityAtTheFillPrice) {
    auto engine = with_fees(kRates);
    engine.process({1, BookSnapshot{kBtc, {ask(100 * kOne, kOne), ask(200 * kOne, kOne)}}});

    EXPECT_THAT(fees(engine, market(2, Side::Buy, 2 * kOne)), ElementsAre(10'000'000, 20'000'000));
}

TEST(Fees, ChargeTheMakerRateWhenATradeFillsARestingOrder) {
    auto engine = with_fees(kRates);
    engine.process(submit(1, Side::Buy, 100 * kOne, kOne));
    engine.process(submit(2, Side::Buy, 200 * kOne, kOne));

    // Through the order at 200, then at the price of the one at 100.
    EXPECT_THAT(fees(engine, {3, Trade{kBtc, Side::Sell, Price{100 * kOne}, Quantity{kOne}}}),
                ElementsAre(10'000'000, 5'000'000));
}

TEST(Fees, ChargeTheMakerRateOnceTheRemainderOfATakerRests) {
    auto engine = with_fees(kRates);
    engine.process(submit(1, Side::Sell, 100 * kOne, kOne));
    EXPECT_THAT(fees(engine, submit(2, Side::Buy, 100 * kOne, 2 * kOne)),
                ElementsAre(10'000'000, 5'000'000));

    EXPECT_THAT(fees(engine, submit(3, Side::Sell, 100 * kOne, kOne)),
                ElementsAre(10'000'000, 5'000'000));
}

TEST(Fees, RoundUpToTheNextUnit) {
    auto engine = with_fees({.maker = 0, .taker = 100'000});
    engine.process({1, BookSnapshot{kBtc, {ask(kOne, kLargest)}}});

    // 0.1 percent of 1000 units is exactly one.
    EXPECT_THAT(fees(engine, market(2, Side::Buy, 1'000)), ElementsAre(1));
    EXPECT_THAT(fees(engine, market(3, Side::Buy, 1'001)), ElementsAre(2));
    EXPECT_THAT(fees(engine, market(4, Side::Buy, 1)), ElementsAre(1));
}

TEST(Fees, StayExactForValuesThatOverflow64Bits) {
    auto engine = with_fees(kRates);
    // 0.1 percent of 6e9.
    engine.process({1, BookSnapshot{kBtc, {ask(2'000'000'000 * kOne, 3 * kOne)}}});

    EXPECT_THAT(fees(engine, market(2, Side::Buy, 3 * kOne)), ElementsAre(6'000'000 * kOne));
}

TEST(Fees, StopAtTheLargestAmount) {
    auto engine = with_fees({.maker = kOne, .taker = kOne});
    engine.process({1, BookSnapshot{kBtc, {ask(kLargest, kLargest)}}});

    EXPECT_THAT(fees(engine, market(2, Side::Buy, kLargest)), ElementsAre(kLargest));
}

TEST(Fees, RefuseRatesBelowZeroOrAboveOne) {
    EXPECT_THROW(with_fees({.maker = -1, .taker = 0}), std::invalid_argument);
    EXPECT_THROW(with_fees({.maker = 0, .taker = -1}), std::invalid_argument);
    EXPECT_THROW(with_fees({.maker = kOne + 1, .taker = 0}), std::invalid_argument);
    EXPECT_THROW(with_fees({.maker = 0, .taker = kOne + 1}), std::invalid_argument);
}

TEST(Fees, AreCoveredByTheOutputHash) {
    const auto hash_with = [](FeeRates rates) {
        auto engine = with_fees(rates);
        engine.process(submit(1, Side::Sell, 100 * kOne, kOne));
        engine.process(submit(2, Side::Buy, 100 * kOne, kOne));
        return engine.output_hash();
    };

    EXPECT_EQ(hash_with(kRates), hash_with(kRates));
    EXPECT_NE(hash_with(kRates), hash_with({}));
    EXPECT_NE(hash_with(kRates), hash_with({.maker = 50'000, .taker = 100'001}));
}

}  // namespace
