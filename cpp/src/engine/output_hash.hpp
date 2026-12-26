#pragma once

#include <cstdint>

#include "fnv1a.hpp"
#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// FNV-1a over a fixed byte encoding of the event stream, so the value depends on neither struct
// layout nor byte order. Each event is a u8 tag, then its fields in declaration order: integers
// little-endian at their own width, enums as a u8, strings as a u64 length and their bytes,
// a PriceLevel as its fields, an optional as a u8 0 or 1 and then its value if it has one.
//
// An accepted order differs: its time in force picks the tag, and a market order's price is 0. Runs
// with only GTC orders and no rejected cancel thus keep the hashes they had before other orders.
// A fill without a fee likewise has a tag of its own and leaves the fee out.
class OutputHash {
public:
    void add(const Event& event) noexcept;
    [[nodiscard]] std::uint64_t value() const noexcept { return hash_.value(); }

private:
    Fnv1a hash_;
};

}  // namespace meridian::engine
