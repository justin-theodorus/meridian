#pragma once

// Segment files of a Tape directory; src/meridian/tape/_segments.py documents the naming.

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <memory>
#include <string_view>
#include <vector>

namespace meridian::tape {

inline constexpr std::string_view kCompressedSuffix = ".gz";

struct TapeSegment {
    std::uint64_t first_offset;
    std::int64_t first_timestamp_ns;
    std::filesystem::path path;
    bool is_compressed;
};

// The Tape's segments ordered by first Tape offset. When a crash during compression left both
// copies of a segment, the compressed one wins: it is renamed into place only once complete.
[[nodiscard]] std::vector<TapeSegment> list_segments(const std::filesystem::path& directory);

// A segment's bytes, decompressed if need be.
class SegmentStream {
public:
    virtual ~SegmentStream() = default;
    // Fills `size` bytes and returns how many it read; fewer means the segment ended.
    [[nodiscard]] virtual std::size_t read(std::byte* out, std::size_t size) = 0;
};

[[nodiscard]] std::unique_ptr<SegmentStream> open_segment(const TapeSegment& segment);

}  // namespace meridian::tape
