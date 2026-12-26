#pragma once

// Order commands and the Queue model on the live Simulator's Tape;
// src/meridian/simulator/tape_codec.py documents the record layouts.

#include <cstdint>
#include <string_view>

#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

enum class OrderRecordType : std::uint16_t {
    Submit = 256,
    Cancel = 257,
};

inline constexpr std::uint16_t kQueueModelRecordType = 258;

[[nodiscard]] bool is_order_record(const tape::TapeRecordView& record) noexcept;

// The symbol of an order record, borrowed from it, without a look at what follows. Throws
// tape::TapeCorruptError when the payload ends before it.
[[nodiscard]] std::string_view view_order_symbol(const tape::TapeRecordView& record);

// Throws tape::TapeCorruptError when the payload does not fit its layout exactly or has a code the
// layout does not know.
[[nodiscard]] Command decode_order_command(const tape::TapeRecordView& record);

[[nodiscard]] bool is_queue_model_record(const tape::TapeRecordView& record) noexcept;

// Throws tape::TapeCorruptError when the payload is not a known Queue model.
[[nodiscard]] QueueModel decode_queue_model(const tape::TapeRecordView& record);

}  // namespace meridian::engine
