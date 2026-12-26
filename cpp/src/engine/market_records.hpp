#pragma once

// Market data on the Tape; src/meridian/marketdata/tape_codec.py documents the record layouts.

#include <cstddef>
#include <cstdint>
#include <optional>
#include <span>
#include <string_view>

#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

enum class MarketRecordType : std::uint16_t {
    BinanceRawMessage = 1,
    BinanceRawSnapshot = 2,
    BookSnapshot = 16,
    BookUpdate = 17,
    Trade = 18,
    Gap = 19,
};

// A normalized market event with only its symbol decoded. Borrows the Tape record.
struct MarketRecordView {
    std::uint64_t tape_offset;
    MarketRecordType type;
    std::string_view symbol;
    std::span<const std::byte> body;
};

// Returns nullopt for the raw Venue messages, which the normalized events repeat. Throws
// tape::TapeCorruptError when the payload is malformed and std::runtime_error for other types.
[[nodiscard]] std::optional<MarketRecordView> view_market_record(
    const tape::TapeRecordView& record);

// Returns nullopt for a Gap, which the engine has no command for. Throws tape::TapeCorruptError
// when the body does not fit its layout exactly.
[[nodiscard]] std::optional<Command> decode_command(const MarketRecordView& record);

}  // namespace meridian::engine
