#pragma once

#include <atomic>
#include <cstddef>
#include <optional>
#include <stdexcept>
#include <utility>
#include <vector>

namespace meridian::engine {

// The lock-free SpscQueue that feeds the engine thread in the live Simulator.
template <typename T>
class SpscRing {
public:
    using value_type = T;

    // One slot always stays empty, which tells a full ring from an empty one.
    explicit SpscRing(std::size_t capacity) : slots_(capacity + 1) {
        if (capacity == 0) {
            throw std::invalid_argument("A queue needs a capacity of at least one");
        }
    }

    // Called by the producer thread only.
    [[nodiscard]] bool try_push(T&& value) {
        const auto tail = tail_.load(std::memory_order_relaxed);
        const auto next = after(tail);
        if (next == producer_head_) {
            producer_head_ = head_.load(std::memory_order_acquire);
            if (next == producer_head_) {
                return false;
            }
        }
        slots_[tail] = std::move(value);
        tail_.store(next, std::memory_order_release);
        return true;
    }

    // Called by the consumer thread only.
    [[nodiscard]] std::optional<T> try_pop() {
        const auto head = head_.load(std::memory_order_relaxed);
        if (head == consumer_tail_) {
            consumer_tail_ = tail_.load(std::memory_order_acquire);
            if (head == consumer_tail_) {
                return std::nullopt;
            }
        }
        std::optional<T> value(std::move(slots_[head]));
        head_.store(after(head), std::memory_order_release);
        return value;
    }

private:
    // Apple silicon has 128-byte cache lines, and x86 prefetches 64-byte ones in pairs.
    static constexpr std::size_t kCacheLine = 128;

    [[nodiscard]] std::size_t after(std::size_t index) const {
        return index + 1 == slots_.size() ? 0 : index + 1;
    }

    std::vector<T> slots_;
    // Each thread's fields get their own cache line. The last index a thread saw of the other side
    // saves it from reading the other's line on every call.
    alignas(kCacheLine) std::atomic<std::size_t> tail_{0};
    std::size_t producer_head_ = 0;
    alignas(kCacheLine) std::atomic<std::size_t> head_{0};
    std::size_t consumer_tail_ = 0;
};

}  // namespace meridian::engine
