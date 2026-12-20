#pragma once

// On-disk layout of a Tape record; src/meridian/tape/_format.py documents it.

#include <array>
#include <cstddef>
#include <cstdint>
#include <span>

namespace meridian::tape {

inline constexpr std::size_t kHeaderSize = 26;

using HeaderBytes = std::array<std::byte, kHeaderSize>;

struct RecordHeader {
    std::uint32_t length;
    std::uint32_t crc32;
    std::uint64_t offset;
    std::int64_t timestamp_ns;
    std::uint16_t record_type;
};

[[nodiscard]] RecordHeader decode_header(const HeaderBytes& bytes) noexcept;

// The CRC32 covers every byte of the record except the CRC field itself.
[[nodiscard]] bool crc_matches(const HeaderBytes& header_bytes, std::uint32_t stored_crc,
                               std::span<const std::byte> payload) noexcept;

}  // namespace meridian::tape
