#pragma once

#include <cstddef>
#include <mutex>
#include <optional>
#include <stdexcept>
#include <utility>
#include <vector>

namespace meridian::engine {

// The SpscQueue baseline SpscRing is measured against: the same slots behind one lock.
template <typename T>
class MutexQueue {
public:
    using value_type = T;

    explicit MutexQueue(std::size_t capacity) : slots_(capacity) {
        if (capacity == 0) {
            throw std::invalid_argument("A queue needs a capacity of at least one");
        }
    }

    [[nodiscard]] bool try_push(T&& value) {
        const std::scoped_lock lock(mutex_);
        if (size_ == slots_.size()) {
            return false;
        }
        slots_[wrapped(head_ + size_)] = std::move(value);
        ++size_;
        return true;
    }

    [[nodiscard]] std::optional<T> try_pop() {
        const std::scoped_lock lock(mutex_);
        if (size_ == 0) {
            return std::nullopt;
        }
        std::optional<T> value(std::move(slots_[head_]));
        head_ = wrapped(head_ + 1);
        --size_;
        return value;
    }

private:
    [[nodiscard]] std::size_t wrapped(std::size_t index) const {
        return index < slots_.size() ? index : index - slots_.size();
    }

    std::mutex mutex_;
    std::vector<T> slots_;
    std::size_t head_ = 0;
    std::size_t size_ = 0;
};

}  // namespace meridian::engine
