#pragma once

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <ostream>
#include <string>
#include <vector>

namespace meridian::tape::testing {

struct Record {
    std::uint64_t offset;
    std::int64_t timestamp_ns;
    std::uint16_t record_type;
    std::string payload;

    bool operator==(const Record&) const = default;
};

// Lets GoogleTest print mismatched records readably.
void PrintTo(const Record& record, std::ostream* out);

// Appends an integer in the little-endian order every Tape layout uses.
template <typename T>
void append_le(std::string& out, T value) {
    auto bits = static_cast<std::uint64_t>(value);
    for (std::size_t i = 0; i < sizeof(T); ++i) {
        out.push_back(static_cast<char>(bits & 0xFFU));
        bits >>= 8U;
    }
}

// Encodes a record in the documented on-disk layout, independently of the reader under test.
[[nodiscard]] std::string encode(const Record& record);

// A fresh directory under the test temp dir, removed when it goes out of scope.
class TapeDirectory {
public:
    TapeDirectory();
    TapeDirectory(const TapeDirectory&) = delete;
    TapeDirectory& operator=(const TapeDirectory&) = delete;
    ~TapeDirectory();

    [[nodiscard]] const std::filesystem::path& path() const noexcept { return path_; }

    // Writes the records as one segment named after the first of them and returns its path.
    std::filesystem::path write_segment(const std::vector<Record>& records,
                                        bool is_compressed = false) const;

private:
    std::filesystem::path path_;
};

[[nodiscard]] std::string read_file(const std::filesystem::path& path);
void write_file(const std::filesystem::path& path, const std::string& data);
[[nodiscard]] std::string gzip(const std::string& data);
[[nodiscard]] std::string gunzip(const std::filesystem::path& path);

}  // namespace meridian::tape::testing
