#pragma once

#include <cstddef>
#include <cstdint>
#include <span>

namespace meridian {

// Reads the integer whose bytes start at start; the caller has checked that they are there.
template <typename T>
T read_le(std::span<const std::byte> bytes, std::size_t start) noexcept {
    std::uint64_t value = 0;
    for (std::size_t i = sizeof(T); i-- > 0;) {
        value = (value << 8U) | std::to_integer<std::uint64_t>(bytes[start + i]);
    }
    return static_cast<T>(value);
}

}  // namespace meridian
