#include "tape_files.hpp"

#include <gtest/gtest.h>
#include <zlib.h>

#include <array>
#include <atomic>
#include <cstdio>
#include <format>
#include <fstream>
#include <iterator>
#include <stdexcept>

namespace meridian::tape::testing {
namespace {

// Byte range of the CRC field within the record header.
constexpr std::size_t kCrcStart = 4;
constexpr std::size_t kCrcSize = 4;
constexpr int kGzipWindowBits = 15 + 16;  // 16 above the window bits selects the gzip wrapper.
constexpr int kDeflateMemLevel = 8;
constexpr std::size_t kGunzipBufferBytes = 4096;

template <typename T>
void append_le(std::string& out, T value) {
    auto bits = static_cast<std::uint64_t>(value);
    for (std::size_t i = 0; i < sizeof(T); ++i) {
        out.push_back(static_cast<char>(bits & 0xFFU));
        bits >>= 8U;
    }
}

uLong crc(uLong running, const std::string& bytes, std::size_t from, std::size_t to) {
    const auto* data = reinterpret_cast<const Bytef*>(bytes.data() + from);
    return crc32(running, data, static_cast<uInt>(to - from));
}

}  // namespace

void PrintTo(const Record& record, std::ostream* out) {
    *out << std::format("{{offset={} timestamp_ns={} type={} payload_bytes={}}}", record.offset,
                        record.timestamp_ns, record.record_type, record.payload.size());
}

std::string encode(const Record& record) {
    std::string out;
    append_le(out, static_cast<std::uint32_t>(record.payload.size()));
    append_le(out, std::uint32_t{0});
    append_le(out, record.offset);
    append_le(out, record.timestamp_ns);
    append_le(out, record.record_type);
    out += record.payload;
    auto checksum = crc(crc32(0, nullptr, 0), out, 0, kCrcStart);
    checksum = crc(checksum, out, kCrcStart + kCrcSize, out.size());
    std::string crc_bytes;
    append_le(crc_bytes, static_cast<std::uint32_t>(checksum));
    out.replace(kCrcStart, kCrcSize, crc_bytes);
    return out;
}

TapeDirectory::TapeDirectory() {
    static std::atomic<int> counter{0};
    const auto* test = ::testing::UnitTest::GetInstance()->current_test_info();
    path_ = std::filesystem::path(::testing::TempDir()) /
            std::format("meridian-{}-{}-{}", test->test_suite_name(), test->name(), counter++);
    std::filesystem::remove_all(path_);
    std::filesystem::create_directories(path_);
}

TapeDirectory::~TapeDirectory() {
    std::error_code ignored;
    std::filesystem::remove_all(path_, ignored);
}

std::filesystem::path TapeDirectory::write_segment(const std::vector<Record>& records,
                                                   bool is_compressed) const {
    const auto& first = records.at(0);
    auto name = std::format("{:020}_{:+020}.tape", first.offset, first.timestamp_ns);
    std::string data;
    for (const auto& record : records) {
        data += encode(record);
    }
    if (is_compressed) {
        name += ".gz";
        data = gzip(data);
    }
    auto path = path_ / name;
    write_file(path, data);
    return path;
}

std::string read_file(const std::filesystem::path& path) {
    std::ifstream in(path, std::ios::binary);
    if (!in) {
        throw std::runtime_error("cannot read " + path.string());
    }
    return {std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>()};
}

void write_file(const std::filesystem::path& path, const std::string& data) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    out.write(data.data(), static_cast<std::streamsize>(data.size()));
    if (!out) {
        throw std::runtime_error("cannot write " + path.string());
    }
}

std::string gzip(const std::string& data) {
    z_stream stream{};
    if (deflateInit2(&stream, Z_DEFAULT_COMPRESSION, Z_DEFLATED, kGzipWindowBits,
                     kDeflateMemLevel, Z_DEFAULT_STRATEGY) != Z_OK) {
        throw std::runtime_error("deflateInit2 failed");
    }
    std::string out(deflateBound(&stream, static_cast<uLong>(data.size())), '\0');
    stream.next_in = reinterpret_cast<Bytef*>(const_cast<char*>(data.data()));
    stream.avail_in = static_cast<uInt>(data.size());
    stream.next_out = reinterpret_cast<Bytef*>(out.data());
    stream.avail_out = static_cast<uInt>(out.size());
    const int status = deflate(&stream, Z_FINISH);
    deflateEnd(&stream);
    if (status != Z_STREAM_END) {
        throw std::runtime_error("deflate failed");
    }
    out.resize(stream.total_out);
    return out;
}

std::string gunzip(const std::filesystem::path& path) {
    gzFile file = gzopen(path.c_str(), "rb");
    if (file == nullptr) {
        throw std::runtime_error("cannot open " + path.string());
    }
    std::string out;
    std::array<char, kGunzipBufferBytes> buffer{};
    int read = 0;
    while ((read = gzread(file, buffer.data(), static_cast<unsigned>(buffer.size()))) > 0) {
        out.append(buffer.data(), static_cast<std::size_t>(read));
    }
    if (gzclose(file) != Z_OK || read < 0) {
        throw std::runtime_error("cannot decompress " + path.string());
    }
    return out;
}

}  // namespace meridian::tape::testing
