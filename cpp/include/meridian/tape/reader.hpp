#pragma once

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <memory>
#include <optional>
#include <span>
#include <stdexcept>

namespace meridian::tape {

// The Tape breaks its structure somewhere a torn tail cannot explain.
class TapeCorruptError : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

struct TapeRecordView {
    std::uint64_t offset;
    std::int64_t timestamp_ns;
    std::uint16_t record_type;
    // As stored, covering every other byte of the record.
    std::uint32_t crc32;
    // Borrowed from the reader: valid until its next call to next().
    std::span<const std::byte> payload;
};

// Streams a Tape directory's records in order, from plain and gzip-compressed segments alike.
//
// Mirrors meridian.tape.read_tape: a torn tail in the active segment ends the Tape quietly,
// while damage anywhere else throws TapeCorruptError. A seek opens only the segment holding
// the target record and the ones after it.
class TapeReader {
public:
    [[nodiscard]] static TapeReader from_start(const std::filesystem::path& directory);
    [[nodiscard]] static TapeReader from_offset(const std::filesystem::path& directory,
                                                std::uint64_t offset);
    // Starts at the first record stamped at or after timestamp_ns.
    [[nodiscard]] static TapeReader from_timestamp(const std::filesystem::path& directory,
                                                   std::int64_t timestamp_ns);

    TapeReader(TapeReader&&) noexcept;
    TapeReader& operator=(TapeReader&&) noexcept;
    TapeReader(const TapeReader&) = delete;
    TapeReader& operator=(const TapeReader&) = delete;
    ~TapeReader();

    // The next record, or nullopt once the Tape ends.
    [[nodiscard]] std::optional<TapeRecordView> next();

private:
    struct State;
    [[nodiscard]] static std::unique_ptr<State> open(const std::filesystem::path& directory);
    explicit TapeReader(std::unique_ptr<State> state);
    std::unique_ptr<State> state_;
};

}  // namespace meridian::tape
