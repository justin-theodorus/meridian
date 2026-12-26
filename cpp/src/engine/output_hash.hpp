#pragma once

#include <cstdint>

#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// FNV-1a over a fixed byte encoding of the event stream, so the value depends on neither struct
// layout nor byte order. Each event is a u8 tag, then its fields in declaration order: integers
// little-endian at their own width, Side as a u8, strings as a u64 length and their bytes.
class OutputHash {
public:
    void add(const Event& event) noexcept;
    [[nodiscard]] std::uint64_t value() const noexcept { return value_; }

private:
    static constexpr std::uint64_t kFnvOffsetBasis = 0xcbf29ce484222325;
    std::uint64_t value_ = kFnvOffsetBasis;
};

}  // namespace meridian::engine
