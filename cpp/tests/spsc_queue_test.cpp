#include "meridian/engine/spsc_queue.hpp"

#include <gtest/gtest.h>

#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <stdexcept>
#include <thread>
#include <utility>

#include "meridian/engine/mutex_queue.hpp"
#include "meridian/engine/spsc_ring.hpp"

namespace {

using namespace meridian::engine;

// Move-only, and a race on its slot shows up under a sanitizer.
using Item = std::unique_ptr<std::uint64_t>;

Item item(std::uint64_t value) {
    return std::make_unique<std::uint64_t>(value);
}

template <SpscQueue Queue>
class SpscQueueTest : public ::testing::Test {};

using Queues = ::testing::Types<SpscRing<Item>, MutexQueue<Item>>;
TYPED_TEST_SUITE(SpscQueueTest, Queues);

TYPED_TEST(SpscQueueTest, PopsNothingWhenEmpty) {
    TypeParam queue(2);

    EXPECT_EQ(queue.try_pop(), std::nullopt);
}

TYPED_TEST(SpscQueueTest, RefusesAPushBeyondItsCapacityAndLeavesTheValue) {
    TypeParam queue(2);
    ASSERT_TRUE(queue.try_push(item(1)));
    ASSERT_TRUE(queue.try_push(item(2)));

    auto refused = item(3);

    EXPECT_FALSE(queue.try_push(std::move(refused)));
    ASSERT_NE(refused, nullptr);
    EXPECT_EQ(*refused, 3U);
}

TYPED_TEST(SpscQueueTest, AcceptsAPushOnceAFullQueueIsPopped) {
    TypeParam queue(1);
    ASSERT_TRUE(queue.try_push(item(1)));
    ASSERT_FALSE(queue.try_push(item(2)));

    EXPECT_EQ(**queue.try_pop(), 1U);

    EXPECT_TRUE(queue.try_push(item(2)));
    EXPECT_EQ(**queue.try_pop(), 2U);
    EXPECT_EQ(queue.try_pop(), std::nullopt);
}

TYPED_TEST(SpscQueueTest, KeepsOrderWhileWrappingAround) {
    TypeParam queue(3);
    std::uint64_t next_out = 0;

    for (std::uint64_t next_in = 0; next_in < 20; next_in += 2) {
        ASSERT_TRUE(queue.try_push(item(next_in)));
        ASSERT_TRUE(queue.try_push(item(next_in + 1)));
        EXPECT_EQ(**queue.try_pop(), next_out++);
        EXPECT_EQ(**queue.try_pop(), next_out++);
    }
}

TYPED_TEST(SpscQueueTest, RefusesAZeroCapacity) {
    EXPECT_THROW(TypeParam(0), std::invalid_argument);
}

TYPED_TEST(SpscQueueTest, HandsEveryItemToAnotherThreadInOrder) {
    constexpr std::uint64_t kItems = 200'000;
    TypeParam queue(8);

    std::thread producer([&queue] {
        for (std::uint64_t i = 0; i < kItems; ++i) {
            auto next = item(i);
            while (!queue.try_push(std::move(next))) {
                std::this_thread::yield();
            }
        }
    });
    std::uint64_t out_of_order = 0;
    for (std::uint64_t i = 0; i < kItems; ++i) {
        auto popped = queue.try_pop();
        while (!popped) {
            std::this_thread::yield();
            popped = queue.try_pop();
        }
        out_of_order += **popped == i ? 0U : 1U;
    }
    producer.join();

    EXPECT_EQ(out_of_order, 0U);
    EXPECT_EQ(queue.try_pop(), std::nullopt);
}

}  // namespace
