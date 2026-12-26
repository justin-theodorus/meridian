#pragma once

// Order commands on the Tape; src/meridian/simulator/tape_codec.py documents the record layouts.

#include <cstdint>

#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

enum class OrderRecordType : std::uint16_t {
    Submit = 256,
    Cancel = 257,
};

[[nodiscard]] bool is_order_record(const tape::TapeRecordView& record) noexcept;

// Throws tape::TapeCorruptError when the payload does
// not fit its layout exactly and std::runtime_error for an order the engine cannot match yet.
[[nodiscard]] Command decode_order_command(const tape::TapeRecordView& record);

}  // namespace meridian::engine
