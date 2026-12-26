#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <optional>
#include <set>
#include <stdexcept>
#include <utility>
#include <vector>

#include "engine_messages.hpp"
#include "meridian/engine/engine.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using ::testing::ElementsAre;

Command snapshot(std::uint64_t offset, std::vector<PriceLevel> levels) {
    return {offset, BookSnapshot{kBtc, std::move(levels)}};
}

TEST(MarketOrder, WalksTheBookAtTheRestingPrices) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 2), ask(103, 3)}));
    engine.process(submit(2, Side::Sell, 102, 4));

    EXPECT_THAT(process(engine, market(3, Side::Buy, 8)),
                ElementsAre(accepted_ioc(3, Side::Buy, std::nullopt, 8),
                            filled({3, 0}, 3, Side::Buy, {101, 2, 6}),
                            filled({3, 1}, 3, Side::Buy, {102, 4, 2}),
                            filled({3, 2}, 2, Side::Sell, {102, 4, 0}),
                            filled({3, 3}, 3, Side::Buy, {103, 2, 0})));
}

TEST(MarketOrder, SellsIntoTheHighestBidsFirst) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 2), bid(1, 3)}));

    EXPECT_THAT(process(engine, market(2, Side::Sell, 4)),
                ElementsAre(accepted_ioc(2, Side::Sell, std::nullopt, 4),
                            filled({2, 0}, 2, Side::Sell, {100, 2, 2}),
                            filled({2, 1}, 2, Side::Sell, {1, 2, 0})));
}

TEST(MarketOrder, ExpiresWhatTheBookCannotFill) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 2)}));

    EXPECT_THAT(process(engine, market(2, Side::Buy, 5)),
                ElementsAre(accepted_ioc(2, Side::Buy, std::nullopt, 5),
                            filled({2, 0}, 2, Side::Buy, {101, 2, 3}), expired(2, 3)));
    EXPECT_THAT(process(engine, market(3, Side::Sell, 5)),
                ElementsAre(accepted_ioc(3, Side::Sell, std::nullopt, 5), expired(3, 5)));
}

TEST(MarketOrder, LeavesWhatEarlierOrdersConsumed) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5)}));
    engine.process(market(2, Side::Buy, 4));

    EXPECT_THAT(process(engine, market(3, Side::Buy, 4)),
                ElementsAre(accepted_ioc(3, Side::Buy, std::nullopt, 4),
                            filled({3, 0}, 3, Side::Buy, {101, 1, 3}), expired(3, 3)));
}

TEST(ImmediateOrCancel, FillsUpToItsLimitAndExpiresTheRest) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 2), ask(102, 2), ask(103, 9)}));

    EXPECT_THAT(process(engine, ioc(2, Side::Buy, 102, 10)),
                ElementsAre(accepted_ioc(2, Side::Buy, 102, 10),
                            filled({2, 0}, 2, Side::Buy, {101, 2, 8}),
                            filled({2, 1}, 2, Side::Buy, {102, 2, 6}), expired(2, 6)));
}

TEST(ImmediateOrCancel, ExpiresInFullWhenNothingIsInReach) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 99, 5));

    EXPECT_THAT(process(engine, ioc(2, Side::Sell, 100, 5)),
                ElementsAre(accepted_ioc(2, Side::Sell, 100, 5), expired(2, 5)));
}

TEST(ImmediateOrCancel, DoesNotExpireWhenItFillsInFull) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));

    EXPECT_THAT(process(engine, ioc(2, Side::Buy, 100, 5)),
                ElementsAre(accepted_ioc(2, Side::Buy, 100, 5),
                            filled({2, 0}, 2, Side::Buy, {100, 5, 0}),
                            filled({2, 1}, 1, Side::Sell, {100, 5, 0})));
}

TEST(ImmediateOrCancel, NeverRests) {
    Engine engine;
    engine.process(ioc(1, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, submit(2, Side::Sell, 100, 5)),
                ElementsAre(accepted(2, Side::Sell, 100, 5)));
    EXPECT_THAT(process(engine, cancel(3, 1)), ElementsAre(cancel_rejected(1)));
}

TEST(Rejection, NamesWhatIsWrongWithAnOrder) {
    const Command market_gtc{5, SubmitOrder{kBtc, Side::Buy, std::nullopt, Quantity{5},
                                            TimeInForce::GoodTillCanceled}};
    Engine engine;
    engine.process(snapshot(0, {ask(100, 50)}));

    EXPECT_THAT(process(engine, submit(1, Side::Buy, 0, 5)),
                ElementsAre(rejected(1, RejectReason::PriceNotPositive)));
    EXPECT_THAT(process(engine, ioc(2, Side::Buy, -1, 5)),
                ElementsAre(rejected(2, RejectReason::PriceNotPositive)));
    EXPECT_THAT(process(engine, submit(3, Side::Buy, 100, 0)),
                ElementsAre(rejected(3, RejectReason::QuantityNotPositive)));
    EXPECT_THAT(process(engine, market(4, Side::Buy, -1)),
                ElementsAre(rejected(4, RejectReason::QuantityNotPositive)));
    EXPECT_THAT(process(engine, market_gtc),
                ElementsAre(rejected(5, RejectReason::MarketOrderMustBeIoc)));
}

TEST(Rejection, LeavesTheBookAloneAndUsesTheTapeOffset) {
    Engine engine;
    engine.process(submit(1, Side::Sell, 100, 5));
    engine.process(submit(2, Side::Buy, 100, 0));

    EXPECT_THROW(engine.process(submit(2, Side::Buy, 100, 5)), std::invalid_argument);
    EXPECT_THAT(process(engine, cancel(3, 2)), ElementsAre(cancel_rejected(2)));
    EXPECT_THAT(process(engine, cancel(4, 1)), ElementsAre(canceled(1, 5)));
}

TEST(OutputHash, TellsOrderKindsAndRejectReasonsApart) {
    const auto hash_after = [](const Command& command) {
        Engine engine;
        engine.process(command);
        return engine.output_hash();
    };
    const std::set<std::uint64_t> hashes{
        hash_after(submit(1, Side::Buy, 100, 5)), hash_after(ioc(1, Side::Buy, 100, 5)),
        hash_after(market(1, Side::Buy, 5)),      hash_after(submit(1, Side::Buy, 0, 5)),
        hash_after(submit(1, Side::Buy, 100, 0)),
    };
    EXPECT_EQ(hashes.size(), 5U);
}

}  // namespace
