#pragma once

#include <concepts>
#include <cstddef>
#include <optional>
#include <utility>

namespace meridian::engine {

// A bounded first-in, first-out queue from one producer thread to one consumer thread. Holds
// exactly the capacity it is constructed with, and throws std::invalid_argument when that is zero.
//
// Neither call blocks, so the caller decides how to wait:
// - try_push returns false when the queue is full and then leaves the value untouched.
// - try_pop returns nullopt when the queue is empty.
template <typename Queue>
concept SpscQueue = std::constructible_from<Queue, std::size_t> &&
                    requires(Queue queue, typename Queue::value_type value) {
                        { queue.try_push(std::move(value)) } -> std::same_as<bool>;
                        {
                            queue.try_pop()
                        } -> std::same_as<std::optional<typename Queue::value_type>>;
                    };

}  // namespace meridian::engine
