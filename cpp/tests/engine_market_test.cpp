#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstdint>
#include <limits>
#include <map>
#include <random>
#include <stdexcept>
#include <string>
#include <utility>
#include <variant>
#include <vector>

#include "engine_messages.hpp"
#include "meridian/engine/engine.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using ::testing::_;
using ::testing::Contains;
using ::testing::ElementsAre;
using ::testing::IsEmpty;
using ::testing::Not;
using ::testing::Pair;
using ::testing::VariantWith;

constexpr std::int64_t kBtcUnits = 100'000'000;

Command snapshot(std::uint64_t offset, std::vector<PriceLevel> levels,
                 const std::string& symbol = kBtc) {
    return {offset, BookSnapshot{symbol, std::move(levels)}};
}

Command update(std::uint64_t offset, std::vector<PriceLevel> levels,
               const std::string& symbol = kBtc) {
    return {offset, BookUpdate{symbol, std::move(levels)}};
}

Command trade(std::uint64_t offset, Side aggressor, std::int64_t price, std::int64_t size,
              const std::string& symbol = kBtc) {
    return {offset, Trade{symbol, aggressor, Price{price}, Quantity{size}}};
}

// Reads one side of the Market liquidity through the public interface, best price first, by
// submitting an order large enough to take every level.
std::vector<std::pair<std::int64_t, std::int64_t>> depth(Engine& engine, std::uint64_t offset,
                                                         Side side) {
    constexpr auto kMax = std::numeric_limits<std::int64_t>::max();
    const auto sweep = side == Side::Sell ? submit(offset, Side::Buy, kMax, kMax)
                                          : submit(offset, Side::Sell, 1, kMax);
    std::vector<std::pair<std::int64_t, std::int64_t>> levels;
    for (const auto& event : engine.process(sweep)) {
        if (const auto* fill = std::get_if<OrderFilled>(&event)) {
            levels.emplace_back(fill->price.units, fill->quantity.units);
        }
    }
    return levels;
}

// Market events and orders on one symbol, crowded around a narrow spread so they interact.
std::vector<Command> random_commands(std::uint32_t seed, std::uint64_t count) {
    std::mt19937 random(seed);
    const auto pick = [&random](std::uint32_t choices) {
        return static_cast<std::int64_t>(random() % choices);
    };
    std::vector<Command> commands;
    for (std::uint64_t offset = 0; offset < count; ++offset) {
        const auto side = pick(2) == 0 ? Side::Buy : Side::Sell;
        const auto price = (side == Side::Buy ? 95 : 100) + pick(6);
        const auto size = 1 + pick(20);
        const auto kind = pick(10);
        if (kind == 0) {
            commands.push_back(snapshot(offset, {bid(99, size), ask(101, size)}));
        } else if (kind < 4) {
            commands.push_back(update(offset, {{side, Price{price}, Quantity{size - 1}}}));
        } else if (kind < 7) {
            commands.push_back(trade(offset, side, price, size));
        } else {
            commands.push_back(submit(offset, side, price, size));
        }
    }
    return commands;
}

TEST(MarketLiquidity, MatchesASnapshot) {
    const auto book = snapshot(1, {bid(99, 5), ask(101, 7), bid(98, 6), ask(102, 8)});
    Engine asks;
    Engine bids;
    asks.process(book);
    bids.process(book);

    EXPECT_THAT(depth(asks, 2, Side::Sell), ElementsAre(Pair(101, 7), Pair(102, 8)));
    EXPECT_THAT(depth(bids, 2, Side::Buy), ElementsAre(Pair(99, 5), Pair(98, 6)));
}

TEST(MarketLiquidity, AppliesUpdatesAsAbsoluteSizes) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 7), ask(102, 8), ask(103, 9)}));
    engine.process(update(2, {ask(101, 3), ask(102, 0), ask(104, 4), ask(105, 0)}));
    engine.process(update(3, {ask(103, 10)}));

    EXPECT_THAT(depth(engine, 4, Side::Sell),
                ElementsAre(Pair(101, 3), Pair(103, 10), Pair(104, 4)));
}

TEST(MarketLiquidity, IsReplacedByALaterSnapshot) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 7), ask(102, 8)}));
    engine.process(snapshot(2, {ask(102, 5), ask(103, 0)}));

    EXPECT_THAT(depth(engine, 3, Side::Sell), ElementsAre(Pair(102, 5)));
}

TEST(MarketLiquidity, IsKeptPerSymbol) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 7)}, kEth));

    EXPECT_THAT(depth(engine, 2, Side::Sell), IsEmpty());
}

TEST(MarketLiquidity, MatchesAReferenceBookAfterRandomUpdates) {
    std::mt19937 random(11);
    Engine engine;
    std::map<std::int64_t, std::int64_t> reference;
    for (std::uint64_t offset = 1; offset <= 1000; ++offset) {
        const auto price = static_cast<std::int64_t>(100 + random() % 30);
        const auto size = static_cast<std::int64_t>(random() % 4);
        if (offset % 200 == 0) {
            engine.process(snapshot(offset, {ask(price, size)}));
            reference.clear();
        } else {
            engine.process(update(offset, {ask(price, size)}));
        }
        reference.erase(price);
        if (size > 0) {
            reference.emplace(price, size);
        }
    }

    ASSERT_FALSE(reference.empty());
    EXPECT_THAT(depth(engine, 1001, Side::Sell), ::testing::ElementsAreArray(reference));
}

TEST(MarketLiquidity, FillsACrossingOrderFromTheBestPriceUpToItsLimit) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 2), ask(102, 3), ask(103, 9)}));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 102, 10)),
                ElementsAre(accepted(2, Side::Buy, 102, 10),
                            filled({2, 0}, 2, Side::Buy, {101, 2, 8}),
                            filled({2, 1}, 2, Side::Buy, {102, 3, 5})));
}

TEST(ConsumedLiquidity, KeepsTwoOrdersFromFillingAgainstTheSameSize) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5), ask(102, 3)}));
    engine.process(submit(2, Side::Buy, 101, 4));

    EXPECT_THAT(process(engine, submit(3, Side::Buy, 101, 4)),
                ElementsAre(accepted(3, Side::Buy, 101, 4),
                            filled({3, 0}, 3, Side::Buy, {101, 1, 3})));
    EXPECT_THAT(depth(engine, 4, Side::Sell), ElementsAre(Pair(102, 3)));
}

TEST(ConsumedLiquidity, IsHeldBackOnBothSides) {
    Engine engine;
    engine.process(snapshot(1, {bid(99, 5)}));
    engine.process(submit(2, Side::Sell, 99, 4));

    EXPECT_THAT(depth(engine, 3, Side::Buy), ElementsAre(Pair(99, 1)));
}

TEST(ConsumedLiquidity, LeavesTheRemainderWhenTheTapeShowsMore) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5)}));
    engine.process(submit(2, Side::Buy, 101, 3));
    engine.process(update(3, {ask(101, 9)}));

    EXPECT_THAT(depth(engine, 4, Side::Sell), ElementsAre(Pair(101, 2)));
}

TEST(ConsumedLiquidity, LeavesTheTapeSizeWhenThatIsLessThanTheRemainder) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 9)}));
    engine.process(submit(2, Side::Buy, 101, 3));
    engine.process(update(3, {ask(101, 4)}));

    EXPECT_THAT(depth(engine, 4, Side::Sell), ElementsAre(Pair(101, 4)));
}

TEST(ConsumedLiquidity, IsSettledByASnapshotLikeByAnUpdate) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5), ask(102, 5)}));
    engine.process(submit(2, Side::Buy, 102, 7));
    engine.process(snapshot(3, {ask(101, 5), ask(102, 1)}));

    EXPECT_THAT(depth(engine, 4, Side::Sell), ElementsAre(Pair(102, 1)));
}

TEST(ConsumedLiquidity, StaysHeldBackWhileOnlyOtherLevelsAreUpdated) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5)}));
    engine.process(submit(2, Side::Buy, 101, 5));
    engine.process(update(3, {ask(102, 4)}));
    engine.process(trade(4, Side::Buy, 101, 1));

    EXPECT_THAT(depth(engine, 5, Side::Sell), ElementsAre(Pair(102, 4)));
}

TEST(ConsumedLiquidity, IsOverOnceASecondUpdateShowsTheLevel) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5)}));
    engine.process(submit(2, Side::Buy, 101, 5));
    engine.process(update(3, {ask(101, 6)}));
    engine.process(update(4, {ask(101, 7)}));

    EXPECT_THAT(depth(engine, 5, Side::Sell), ElementsAre(Pair(101, 7)));
}

TEST(ConsumedLiquidity, CanBeTakenFromWhatAnEarlierUpdateLeft) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 5)}));
    engine.process(submit(2, Side::Buy, 101, 2));
    engine.process(update(3, {ask(101, 9)}));
    engine.process(submit(4, Side::Buy, 101, 1));
    engine.process(update(5, {ask(101, 9)}));

    EXPECT_THAT(depth(engine, 6, Side::Sell), ElementsAre(Pair(101, 2)));
}

TEST(ConsumedLiquidity, LeavesTheTopOfBookAsTheTapeShowsIt) {
    Engine engine;
    engine.process(snapshot(1, {bid(99, 1), ask(101, 5)}));
    engine.process(submit(2, Side::Buy, 101, 5));

    EXPECT_THAT(process(engine, update(3, {ask(101, 4)})),
                ElementsAre(top_of_book(bid(99, 1), ask(101, 4))));
}

TEST(ConsumedLiquidity, LeavesTheQueueAheadOfANewOrderInPlace) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 10));
    engine.process(submit(3, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 11)),
                ElementsAre(filled({4, 0}, 3, Side::Buy, {100, 1, 4})));
}

TEST(ConsumedLiquidity, IsTakenFromTheFrontOfTheQueue) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 4)}));
    engine.process(submit(2, Side::Sell, 100, 2));
    engine.process(update(3, {ask(100, 7)}));
    engine.process(submit(4, Side::Buy, 100, 3));

    EXPECT_THAT(process(engine, submit(5, Side::Buy, 100, 10)),
                ElementsAre(accepted(5, Side::Buy, 100, 10),
                            filled({5, 0}, 5, Side::Buy, {100, 1, 9}),
                            filled({5, 1}, 5, Side::Buy, {100, 2, 7}),
                            filled({5, 2}, 2, Side::Sell, {100, 2, 0}),
                            filled({5, 3}, 5, Side::Buy, {100, 3, 4})));
}

TEST(TopOfBook, ChangesWithTheBestPriceOrItsSize) {
    Engine engine;

    EXPECT_THAT(process(engine, snapshot(1, {bid(99, 1), bid(98, 2), ask(101, 3)})),
                ElementsAre(top_of_book(bid(99, 1), ask(101, 3))));
    EXPECT_THAT(process(engine, update(2, {bid(99, 5)})),
                ElementsAre(top_of_book(bid(99, 5), ask(101, 3))));
    EXPECT_THAT(process(engine, update(3, {bid(99, 0), ask(100, 4)})),
                ElementsAre(top_of_book(bid(98, 2), ask(100, 4))));
    EXPECT_THAT(process(engine, update(4, {bid(98, 0)})),
                ElementsAre(top_of_book({}, ask(100, 4))));
}

TEST(TopOfBook, IsSilentWhileTheBestLevelsStayTheSame) {
    Engine engine;
    engine.process(snapshot(1, {bid(99, 1), ask(101, 3)}));

    EXPECT_THAT(process(engine, update(2, {bid(98, 7), ask(102, 7)})), IsEmpty());
    EXPECT_THAT(process(engine, trade(3, Side::Buy, 101, 1)), IsEmpty());
    EXPECT_THAT(process(engine, snapshot(4, {bid(99, 1), ask(101, 3)})), IsEmpty());
}

TEST(TopOfBook, LeavesOutParticipantOrders) {
    Engine engine;
    engine.process(snapshot(1, {bid(98, 1), ask(101, 3)}));

    EXPECT_THAT(process(engine, submit(2, Side::Buy, 100, 5)),
                Not(Contains(VariantWith<TopOfBookChanged>(_))));
    EXPECT_THAT(process(engine, update(3, {bid(97, 2)})), IsEmpty());
    EXPECT_THAT(process(engine, update(4, {bid(98, 2)})),
                ElementsAre(top_of_book(bid(98, 2), ask(101, 3))));
}

TEST(QueueEstimate, StartsAtTheSizeAheadOfANewOrder) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10), bid(99, 50)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Sell, 100, 11)),
                ElementsAre(filled({3, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, HoldsTheOrderBackUntilTradesUseItUp) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Buy, 100, 4)), IsEmpty());
    EXPECT_THAT(process(engine, trade(4, Side::Buy, 100, 6)), IsEmpty());
    EXPECT_THAT(process(engine, trade(5, Side::Buy, 100, 3)),
                ElementsAre(filled({5, 0}, 2, Side::Sell, {100, 3, 2})));
    EXPECT_THAT(process(engine, trade(6, Side::Buy, 100, 9)),
                ElementsAre(filled({6, 0}, 2, Side::Sell, {100, 2, 0})));
    EXPECT_THAT(process(engine, trade(7, Side::Buy, 100, 9)), IsEmpty());
}

TEST(QueueEstimate, IsZeroWhereTheMarketHasNoSize) {
    Engine engine;
    engine.process(snapshot(1, {bid(99, 10), ask(101, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Sell, 100, 2)),
                ElementsAre(filled({3, 0}, 2, Side::Buy, {100, 2, 3})));
}

TEST(QueueEstimate, IgnoresTradesThatTookTheOtherSide) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Buy, 100, 50)), IsEmpty());
    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 10)), IsEmpty());
}

TEST(QueueEstimate, ShrinksInProportionToASizeDecreaseWithoutATrade) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 30)}));
    engine.process(update(4, {bid(100, 12)}));

    // 10 of 30 were ahead, so 4 of the remaining 12 are.
    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 5)),
                ElementsAre(filled({5, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, DoesNotGrowWithSizeThatArrivesLater) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 500)}));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 11)),
                ElementsAre(filled({4, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, DoesNotCountATradeAgainWhenTheUpdateShowsIt) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 20)}));
    engine.process(trade(4, Side::Sell, 100, 4));
    engine.process(update(5, {bid(100, 16)}));

    EXPECT_THAT(process(engine, trade(6, Side::Sell, 100, 7)),
                ElementsAre(filled({6, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, AppliesOnlyTheDecreaseThatTradesDoNotExplain) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 20)}));
    engine.process(trade(4, Side::Sell, 100, 4));
    engine.process(update(5, {bid(100, 8)}));

    // The trade left 6 of 16 ahead, then half of the 16 was canceled.
    EXPECT_THAT(process(engine, trade(6, Side::Sell, 100, 4)),
                ElementsAre(filled({6, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, NeverExceedsTheSizeAtThePrice) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(trade(2, Side::Sell, 100, 4));
    engine.process(submit(3, Side::Buy, 100, 5));
    engine.process(update(4, {bid(100, 6)}));

    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 7)),
                ElementsAre(filled({5, 0}, 3, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, ReachingZeroByCancelsWaitsForATradeToFill) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    engine.process(update(3, {bid(100, 0)}));
    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 1)),
                ElementsAre(filled({4, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, ShrinksWhenASnapshotShowsLessSize) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(snapshot(3, {bid(100, 5)}));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 6)),
                ElementsAre(filled({4, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(QueueEstimate, RoundsUpSoItOnlyReachesZeroWithTheLevel) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 1)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 10)}));
    engine.process(update(4, {bid(100, 3)}));

    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 1)), IsEmpty());
}

TEST(QueueEstimate, StaysExactForSizesWhoseProductOverflows) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 40'000 * kBtcUnits)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 80'000 * kBtcUnits)}));
    engine.process(update(4, {bid(100, 60'000 * kBtcUnits)}));

    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 30'000 * kBtcUnits + 1)),
                ElementsAre(filled({5, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(PessimisticQueueModel, IgnoresDecreasesWithoutTrades) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 4)}));
    engine.process(snapshot(4, {bid(100, 2)}));
    engine.process(update(5, {bid(100, 0)}));

    EXPECT_THAT(process(engine, trade(6, Side::Sell, 100, 10)), IsEmpty());
    EXPECT_THAT(process(engine, trade(7, Side::Sell, 100, 1)),
                ElementsAre(filled({7, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(PessimisticQueueModel, CountsATradeOnceWhenTheUpdateShowsIt) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(trade(3, Side::Sell, 100, 4));
    engine.process(update(4, {bid(100, 6)}));

    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 7)),
                ElementsAre(filled({5, 0}, 2, Side::Buy, {100, 1, 4})));
}

TEST(PessimisticQueueModel, FillsInFullOnATradeThrough) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Sell, 99, 1)),
                ElementsAre(filled({3, 0}, 2, Side::Buy, {100, 5, 0})));
}

TEST(PessimisticQueueModel, KeepsANewOrderBehindTheOlderOneAtItsPrice) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 1)}));
    engine.process(submit(4, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(5, Side::Sell, 100, 9)), IsEmpty());
    EXPECT_THAT(process(engine, trade(6, Side::Sell, 100, 7)),
                ElementsAre(filled({6, 0}, 2, Side::Buy, {100, 5, 0}),
                            filled({6, 1}, 4, Side::Buy, {100, 1, 4})));
}

TEST(PessimisticQueueModel, GivesAnIncomingOrderOnlyTheSizeTheTapeShows) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {ask(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 2));
    engine.process(update(3, {ask(100, 3)}));

    EXPECT_THAT(process(engine, submit(4, Side::Buy, 100, 9)),
                ElementsAre(accepted(4, Side::Buy, 100, 9, kBtc, QueueModel::Pessimistic),
                            filled({4, 0}, 4, Side::Buy, {100, 3, 6}),
                            filled({4, 1}, 4, Side::Buy, {100, 2, 4}),
                            filled({4, 2}, 2, Side::Sell, {100, 2, 0})));
}

TEST(QueueModel, IsNamedByEveryAcceptedOrderAndCoveredByTheOutputHash) {
    Engine proportional;
    Engine pessimistic(QueueModel::Pessimistic);

    EXPECT_THAT(process(proportional, submit(1, Side::Buy, 100, 5)),
                ElementsAre(accepted(1, Side::Buy, 100, 5, kBtc, QueueModel::Proportional)));
    EXPECT_THAT(process(pessimistic, submit(1, Side::Buy, 100, 5)),
                ElementsAre(accepted(1, Side::Buy, 100, 5, kBtc, QueueModel::Pessimistic)));
    EXPECT_NE(proportional.output_hash(), pessimistic.output_hash());
}

TEST(TradeThrough, FillsABuyInFullAtItsOwnPrice) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Sell, 99, 1)),
                ElementsAre(filled({3, 0}, 2, Side::Buy, {100, 5, 0})));
    EXPECT_THAT(process(engine, trade(4, Side::Sell, 99, 1)), IsEmpty());
}

TEST(TradeThrough, FillsASellInFullAtItsOwnPrice) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 5));

    EXPECT_THAT(process(engine, trade(3, Side::Buy, 101, 1)),
                ElementsAre(filled({3, 0}, 2, Side::Sell, {100, 5, 0})));
}

TEST(TradeThrough, LeavesOrdersTheMarketDidNotReach) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 100, 5));
    engine.process(submit(2, Side::Buy, 98, 5));
    engine.process(submit(3, Side::Sell, 103, 5));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 99, 1)),
                ElementsAre(filled({4, 0}, 1, Side::Buy, {100, 5, 0})));
}

TEST(TradeThrough, FillsWhicheverSideTheAggressorWasOn) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 100, 5));

    EXPECT_THAT(process(engine, trade(2, Side::Buy, 99, 1)),
                ElementsAre(filled({2, 0}, 1, Side::Buy, {100, 5, 0})));
}

TEST(TradeThrough, FillsTheBestPriceThenTheOldestOrderFirst) {
    Engine engine;
    engine.process(submit(1, Side::Buy, 100, 1));
    engine.process(submit(2, Side::Buy, 101, 2));
    engine.process(submit(3, Side::Buy, 100, 3));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 99, 1)),
                ElementsAre(filled({4, 0}, 2, Side::Buy, {101, 2, 0}),
                            filled({4, 1}, 1, Side::Buy, {100, 1, 0}),
                            filled({4, 2}, 3, Side::Buy, {100, 3, 0})));
}

TEST(TradeThrough, LeavesMarketLiquidityUnchanged) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 5));
    engine.process(trade(3, Side::Buy, 101, 1));

    EXPECT_THAT(depth(engine, 4, Side::Sell), ElementsAre(Pair(100, 10)));
}

TEST(MixedBook, SharesOneTradeBetweenOrdersInArrivalOrder) {
    Engine engine;
    engine.process(snapshot(1, {bid(100, 10)}));
    engine.process(submit(2, Side::Buy, 100, 3));
    engine.process(submit(3, Side::Buy, 100, 3));

    EXPECT_THAT(process(engine, trade(4, Side::Sell, 100, 14)),
                ElementsAre(filled({4, 0}, 2, Side::Buy, {100, 3, 0}),
                            filled({4, 1}, 3, Side::Buy, {100, 1, 2})));
}

TEST(MixedBook, FillsTheSameFromOneTradeAsFromItsParts) {
    const auto filled_after = [](const std::vector<std::int64_t>& trade_sizes) {
        Engine engine;
        engine.process(submit(1, Side::Buy, 100, 5));
        engine.process(update(2, {bid(100, 10)}));
        engine.process(submit(3, Side::Buy, 100, 5));
        std::map<OrderId, std::int64_t> quantities;
        std::uint64_t offset = 4;
        for (const auto size : trade_sizes) {
            for (const auto& event : engine.process(trade(offset++, Side::Sell, 100, size))) {
                const auto& fill = std::get<OrderFilled>(event);
                quantities[fill.order_id] += fill.quantity.units;
            }
        }
        return quantities;
    };

    // The first order takes 5 of the volume, so 10 more must trade before the second one fills.
    EXPECT_THAT(filled_after({13}), ElementsAre(Pair(OrderId{1}, 5)));
    EXPECT_THAT(filled_after({12, 1}), ElementsAre(Pair(OrderId{1}, 5)));
    EXPECT_THAT(filled_after({12, 4}), ElementsAre(Pair(OrderId{1}, 5), Pair(OrderId{3}, 1)));
    EXPECT_THAT(filled_after({16}), ElementsAre(Pair(OrderId{1}, 5), Pair(OrderId{3}, 1)));
}

TEST(MixedBook, MatchesParticipantOrdersInsideTheMarketSpread) {
    Engine engine;
    engine.process(snapshot(1, {bid(98, 10), ask(103, 10)}));
    engine.process(submit(2, Side::Sell, 101, 2));
    engine.process(submit(3, Side::Sell, 100, 2));
    engine.process(submit(4, Side::Sell, 100, 2));

    EXPECT_THAT(process(engine, submit(5, Side::Buy, 101, 5)),
                ElementsAre(accepted(5, Side::Buy, 101, 5),
                            filled({5, 0}, 5, Side::Buy, {100, 2, 3}),
                            filled({5, 1}, 3, Side::Sell, {100, 2, 0}),
                            filled({5, 2}, 5, Side::Buy, {100, 2, 1}),
                            filled({5, 3}, 4, Side::Sell, {100, 2, 0}),
                            filled({5, 4}, 5, Side::Buy, {101, 1, 0}),
                            filled({5, 5}, 2, Side::Sell, {101, 1, 1})));
}

TEST(MixedBook, TakesMarketLiquidityAheadOfAnOrderBeforeTheOrder) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 4)}));
    engine.process(submit(2, Side::Sell, 100, 2));
    engine.process(update(3, {ask(100, 7)}));

    EXPECT_THAT(process(engine, submit(4, Side::Buy, 100, 10)),
                ElementsAre(accepted(4, Side::Buy, 100, 10),
                            filled({4, 0}, 4, Side::Buy, {100, 4, 6}),
                            filled({4, 1}, 4, Side::Buy, {100, 2, 4}),
                            filled({4, 2}, 2, Side::Sell, {100, 2, 0}),
                            filled({4, 3}, 4, Side::Buy, {100, 3, 1})));
}

TEST(MixedBook, ReplaysTheSameCommandsToTheSameEventsAndHash) {
    const auto commands = random_commands(5, 5000);
    for (const auto queue_model : {QueueModel::Proportional, QueueModel::Pessimistic}) {
        Engine first(queue_model);
        Engine second(queue_model);

        EXPECT_EQ(process_all(first, commands), process_all(second, commands));
        EXPECT_EQ(first.output_hash(), second.output_hash());
    }
}

TEST(ConsumedLiquidity, IsTakenBeforeAnOrderBehindItAlsoOnceTheLevelHasGrown) {
    Engine engine;
    engine.process(snapshot(1, {ask(100, 10)}));
    engine.process(submit(2, Side::Sell, 100, 5));
    engine.process(submit(3, Side::Buy, 100, 6));
    engine.process(update(4, {ask(100, 20)}));

    // 4 of the 10 ahead of the resting order are left, and what joined since is behind it.
    EXPECT_THAT(process(engine, submit(5, Side::Buy, 100, 5)),
                ElementsAre(accepted(5, Side::Buy, 100, 5),
                            filled({5, 0}, 5, Side::Buy, {100, 4, 1}),
                            filled({5, 1}, 5, Side::Buy, {100, 1, 0}),
                            filled({5, 2}, 2, Side::Sell, {100, 1, 4})));
}

TEST(PessimisticQueueModel, FreesANewerOrderWhenTheOlderOneIsCanceled) {
    Engine engine(QueueModel::Pessimistic);
    engine.process(snapshot(1, {bid(100, 100)}));
    engine.process(submit(2, Side::Buy, 100, 5));
    engine.process(update(3, {bid(100, 5)}));
    engine.process(submit(4, Side::Buy, 100, 5));
    engine.process(cancel(5, 2));

    EXPECT_THAT(process(engine, trade(6, Side::Sell, 100, 7)),
                ElementsAre(filled({6, 0}, 4, Side::Buy, {100, 2, 3})));
}

class EitherQueueModel : public ::testing::TestWithParam<QueueModel> {};

INSTANTIATE_TEST_SUITE_P(MixedBook, EitherQueueModel,
                         ::testing::Values(QueueModel::Proportional, QueueModel::Pessimistic));

TEST_P(EitherQueueModel, NeverFillsAnOrderBeyondItsQuantity) {
    Engine engine(GetParam());
    const auto events = process_all(engine, random_commands(6, 5000));

    std::map<OrderId, std::int64_t> open;
    for (const auto& event : events) {
        if (const auto* order = std::get_if<OrderAccepted>(&event)) {
            open.emplace(order->order_id, order->quantity.units);
        } else if (const auto* fill = std::get_if<OrderFilled>(&event)) {
            auto& left = open.at(fill->order_id);
            left -= fill->quantity.units;
            EXPECT_GT(fill->quantity.units, 0);
            EXPECT_GE(left, 0);
            EXPECT_EQ(fill->remaining.units, left);
        }
    }
}

TEST(MarketEvents, RefusesInvalidPricesAndSizesWithoutChangingTheBook) {
    Engine engine;
    engine.process(snapshot(1, {ask(101, 7)}));

    EXPECT_THROW(engine.process(snapshot(2, {ask(102, 1), ask(0, 1)})), std::invalid_argument);
    EXPECT_THROW(engine.process(update(2, {ask(102, 1), ask(103, -1)})), std::invalid_argument);
    EXPECT_THROW(engine.process(trade(2, Side::Buy, 0, 1)), std::invalid_argument);
    EXPECT_THROW(engine.process(trade(2, Side::Buy, 101, 0)), std::invalid_argument);

    EXPECT_THAT(depth(engine, 2, Side::Sell), ElementsAre(Pair(101, 7)));
}

}  // namespace
