#pragma once

// Order commands and the Queue model on the live Simulator's Tape;
// src/meridian/simulator/tape_codec.py documents the record layouts.

#include <cstdint>

#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

enum class OrderRecordType : std::uint16_t {
    Submit = 256,
    Cancel = 257,
};

inline constexpr std::uint16_t kQueueModelRecordType = 258;

[[nodiscard]] bool is_order_record(const tape::TapeRecordView& record) noexcept;

// Throws tape::TapeCorruptError when the payload does
// not fit its layout exactly and std::runtime_error for an order the engine cannot match yet.
[[nodiscard]] Command decode_order_command(const tape::TapeRecordView& record);

[[nodiscard]] bool is_queue_model_record(const tape::TapeRecordView& record) noexcept;

// Throws tape::TapeCorruptError when the payload is not a known Queue model.
[[nodiscard]] QueueModel decode_queue_model(const tape::TapeRecordView& record);

}  // namespace meridian::engine
