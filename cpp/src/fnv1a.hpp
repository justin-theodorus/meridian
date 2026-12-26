#pragma once

#include <concepts>
#include <cstddef>
#include <cstdint>

namespace meridian {

// FNV-1a over integers taken little-endian at their own width, so it is equal on every platform.
class Fnv1a {
public:
    Fnv1a() = default;
    // Continues from an earlier value().
    explicit Fnv1a(std::uint64_t value) noexcept : value_(value) {}

    template <std::integral Integer>
    void add(Integer value) noexcept {
        const auto bits = static_cast<std::uint64_t>(value);
        for (std::size_t byte = 0; byte < sizeof(Integer); ++byte) {
            value_ = (value_ ^ static_cast<std::uint8_t>(bits >> (8 * byte))) * kPrime;
        }
    }

    [[nodiscard]] std::uint64_t value() const noexcept { return value_; }

private:
    static constexpr std::uint64_t kOffsetBasis = 0xcbf29ce484222325;
    static constexpr std::uint64_t kPrime = 0x100000001b3;
    std::uint64_t value_ = kOffsetBasis;
};

}  // namespace meridian
