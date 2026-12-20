#include "tape/format.hpp"

#include <zlib.h>

namespace meridian::tape {
namespace {

constexpr std::size_t kCrcStart = 4;
constexpr std::size_t kCrcEnd = 8;
constexpr std::size_t kOffsetStart = 8;
constexpr std::size_t kTimestampStart = 16;
constexpr std::size_t kTypeStart = 24;

template <typename T>
T read_le(const HeaderBytes& bytes, std::size_t start) noexcept {
    std::uint64_t value = 0;
    for (std::size_t i = sizeof(T); i-- > 0;) {
        value = (value << 8U) | std::to_integer<std::uint64_t>(bytes[start + i]);
    }
    return static_cast<T>(value);
}

uLong crc_update(uLong crc, std::span<const std::byte> bytes) noexcept {
    // A null buffer, as an empty vector may give, makes crc32 return its initial value instead.
    if (bytes.empty()) {
        return crc;
    }
    // Payload lengths are u32 on disk, so every span fits in uInt.
    return crc32(crc, reinterpret_cast<const Bytef*>(bytes.data()),
                 static_cast<uInt>(bytes.size()));
}

}  // namespace

RecordHeader decode_header(const HeaderBytes& bytes) noexcept {
    return {
        .length = read_le<std::uint32_t>(bytes, 0),
        .crc32 = read_le<std::uint32_t>(bytes, kCrcStart),
        .offset = read_le<std::uint64_t>(bytes, kOffsetStart),
        .timestamp_ns = read_le<std::int64_t>(bytes, kTimestampStart),
        .record_type = read_le<std::uint16_t>(bytes, kTypeStart),
    };
}

bool crc_matches(const HeaderBytes& header_bytes, std::uint32_t stored_crc,
                 std::span<const std::byte> payload) noexcept {
    const std::span<const std::byte> header(header_bytes);
    uLong crc = crc32(0, nullptr, 0);
    crc = crc_update(crc, header.first(kCrcStart));
    crc = crc_update(crc, header.subspan(kCrcEnd));
    crc = crc_update(crc, payload);
    return crc == stored_crc;
}

}  // namespace meridian::tape
