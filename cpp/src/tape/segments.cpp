#include "tape/segments.hpp"

#include <algorithm>
#include <charconv>
#include <limits>
#include <map>
#include <optional>
#include <string>
#include <string_view>

#include "meridian/tape/reader.hpp"

namespace meridian::tape {
namespace {

constexpr std::string_view kSegmentSuffix = ".tape";
constexpr std::size_t kOffsetDigits = 20;
constexpr std::size_t kTimestampDigits = 19;
constexpr std::size_t kTimestampSignAt = kOffsetDigits + 1;
constexpr std::size_t kStemSize = kTimestampSignAt + 1 + kTimestampDigits;

bool is_digits(std::string_view text) {
    return std::ranges::all_of(text, [](char c) { return c >= '0' && c <= '9'; });
}

TapeCorruptError name_out_of_range(std::string_view name) {
    return TapeCorruptError("Segment name " + std::string(name) + " is out of range");
}

std::uint64_t parse_digits(std::string_view digits, std::string_view name) {
    std::uint64_t value = 0;
    const auto [end, error] = std::from_chars(digits.data(), digits.data() + digits.size(), value);
    if (error != std::errc{} || end != digits.data() + digits.size()) {
        throw name_out_of_range(name);
    }
    return value;
}

std::int64_t parse_timestamp(char sign, std::string_view digits, std::string_view name) {
    const std::uint64_t magnitude = parse_digits(digits, name);
    constexpr auto kMax = static_cast<std::uint64_t>(std::numeric_limits<std::int64_t>::max());
    if (sign == '+' && magnitude <= kMax) {
        return static_cast<std::int64_t>(magnitude);
    }
    if (sign == '-' && magnitude <= kMax + 1) {
        // Negate in unsigned arithmetic so the minimum i64 does not overflow.
        return static_cast<std::int64_t>(std::uint64_t{0} - magnitude);
    }
    throw name_out_of_range(name);
}

std::optional<TapeSegment> parse_segment(const std::filesystem::path& path) {
    const std::string name = path.filename().string();
    std::string_view stem = name;
    const bool is_compressed = stem.ends_with(kCompressedSuffix);
    if (is_compressed) {
        stem.remove_suffix(kCompressedSuffix.size());
    }
    if (!stem.ends_with(kSegmentSuffix)) {
        return std::nullopt;
    }
    stem.remove_suffix(kSegmentSuffix.size());
    if (stem.size() != kStemSize) {
        return std::nullopt;
    }
    const auto offset_digits = stem.substr(0, kOffsetDigits);
    const char sign = stem[kTimestampSignAt];
    const auto timestamp_digits = stem.substr(kTimestampSignAt + 1);
    if (!is_digits(offset_digits) || stem[kOffsetDigits] != '_' || (sign != '+' && sign != '-') ||
        !is_digits(timestamp_digits)) {
        return std::nullopt;
    }
    return TapeSegment{
        .first_offset = parse_digits(offset_digits, name),
        .first_timestamp_ns = parse_timestamp(sign, timestamp_digits, name),
        .path = path,
        .is_compressed = is_compressed,
    };
}

}  // namespace

std::vector<TapeSegment> list_segments(const std::filesystem::path& directory) {
    // Ordered, so the listing never depends on directory or hash iteration order.
    std::map<std::uint64_t, TapeSegment> by_offset;
    for (const auto& entry : std::filesystem::directory_iterator(directory)) {
        auto segment = parse_segment(entry.path());
        if (!segment) {
            continue;
        }
        const auto other = by_offset.find(segment->first_offset);
        if (other == by_offset.end()) {
            by_offset.emplace(segment->first_offset, std::move(*segment));
            continue;
        }
        if (other->second.first_timestamp_ns != segment->first_timestamp_ns) {
            throw TapeCorruptError(other->second.path.filename().string() + " and " +
                                   segment->path.filename().string() +
                                   " start at one Tape offset");
        }
        if (segment->is_compressed) {
            other->second = std::move(*segment);
        }
    }
    std::vector<TapeSegment> segments;
    segments.reserve(by_offset.size());
    for (auto& [offset, segment] : by_offset) {
        segments.push_back(std::move(segment));
    }
    return segments;
}

}  // namespace meridian::tape
