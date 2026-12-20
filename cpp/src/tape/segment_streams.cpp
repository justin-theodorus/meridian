#include <zlib.h>

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdio>
#include <limits>
#include <stdexcept>
#include <string>
#include <system_error>

#include "meridian/tape/reader.hpp"
#include "tape/segments.hpp"

namespace meridian::tape {
namespace {

constexpr std::size_t kStreamBufferBytes = std::size_t{1} << 16U;
// 16 above the maximum window bits accepts only the gzip wrapper, never raw zlib data.
constexpr int kGzipWindowBits = MAX_WBITS + 16;

std::filesystem::filesystem_error cannot_open(const std::filesystem::path& path) {
    return {"Cannot open", path, std::error_code(errno, std::generic_category())};
}

std::filesystem::filesystem_error cannot_read(const std::filesystem::path& path) {
    return {"Cannot read", path, std::make_error_code(std::errc::io_error)};
}

class File {
public:
    explicit File(const std::filesystem::path& path)
        : file_(std::fopen(path.c_str(), "rb")), path_(path) {
        if (file_ == nullptr) {
            throw cannot_open(path);
        }
    }
    File(const File&) = delete;
    File& operator=(const File&) = delete;
    ~File() { std::fclose(file_); }

    [[nodiscard]] const std::filesystem::path& path() const noexcept { return path_; }

    // Fills `size` bytes and returns how many it read; fewer means the file ended.
    std::size_t read(void* out, std::size_t size) {
        const std::size_t count = std::fread(out, 1, size, file_);
        if (count < size && std::ferror(file_) != 0) {
            throw cannot_read(path_);
        }
        return count;
    }

private:
    std::FILE* file_;
    std::filesystem::path path_;
};

class PlainStream final : public SegmentStream {
public:
    explicit PlainStream(const std::filesystem::path& path) : file_(path) {}

    std::size_t read(std::byte* out, std::size_t size) override { return file_.read(out, size); }

private:
    File file_;
};

// Inflates a gzip file the way Python's gzip module reads it, so both readers accept and
// reject the same segments: members may follow one another and zero padding may follow a
// member, but anything else is damage. zlib's gzread would silently ignore trailing junk.
class GzipStream final : public SegmentStream {
public:
    explicit GzipStream(const std::filesystem::path& path) : file_(path) {
        if (inflateInit2(&stream_, kGzipWindowBits) != Z_OK) {
            throw std::runtime_error("Cannot start inflating " + path.string());
        }
    }
    GzipStream(const GzipStream&) = delete;
    GzipStream& operator=(const GzipStream&) = delete;
    ~GzipStream() override { inflateEnd(&stream_); }

    std::size_t read(std::byte* out, std::size_t size) override {
        std::size_t total = 0;
        while (total < size) {
            if (!is_in_member_ && !start_member()) {
                break;
            }
            total += inflate_into(out + total, size - total);
        }
        return total;
    }

private:
    // Returns false at a clean end of the file between members.
    bool start_member() {
        if (has_read_member_) {
            skip_zero_padding();
        }
        if (!fill_input()) {
            return false;
        }
        if (has_read_member_) {
            inflateReset(&stream_);
        }
        is_in_member_ = true;
        return true;
    }

    void skip_zero_padding() {
        while (fill_input()) {
            while (stream_.avail_in > 0 && *stream_.next_in == 0) {
                ++stream_.next_in;
                --stream_.avail_in;
            }
            if (stream_.avail_in > 0) {
                return;
            }
        }
    }

    std::size_t inflate_into(std::byte* out, std::size_t size) {
        const auto capacity =
            static_cast<uInt>(std::min<std::size_t>(size, std::numeric_limits<uInt>::max()));
        stream_.next_out = reinterpret_cast<Bytef*>(out);
        stream_.avail_out = capacity;
        while (stream_.avail_out > 0) {
            const bool has_input = fill_input();
            const int status = inflate(&stream_, Z_NO_FLUSH);
            if (status == Z_STREAM_END) {
                is_in_member_ = false;
                has_read_member_ = true;
                break;
            }
            if (status == Z_BUF_ERROR && !has_input) {
                throw corrupt("the file ends inside a gzip member");
            }
            if (status != Z_OK && status != Z_BUF_ERROR) {
                throw corrupt(stream_.msg != nullptr ? stream_.msg : "invalid gzip data");
            }
        }
        return capacity - stream_.avail_out;
    }

    // Returns whether input is available, reading more from the file once it runs out.
    bool fill_input() {
        if (stream_.avail_in == 0 && !is_file_done_) {
            const std::size_t count = file_.read(input_.data(), input_.size());
            is_file_done_ = count < input_.size();
            stream_.next_in = reinterpret_cast<Bytef*>(input_.data());
            stream_.avail_in = static_cast<uInt>(count);
        }
        return stream_.avail_in > 0;
    }

    [[nodiscard]] TapeCorruptError corrupt(const std::string& reason) const {
        return TapeCorruptError(file_.path().string() + " cannot be decompressed: " + reason);
    }

    File file_;
    z_stream stream_{};
    std::array<std::byte, kStreamBufferBytes> input_{};
    bool is_file_done_ = false;
    bool is_in_member_ = false;
    bool has_read_member_ = false;
};

}  // namespace

std::unique_ptr<SegmentStream> open_segment(const TapeSegment& segment) {
    if (segment.is_compressed) {
        return std::make_unique<GzipStream>(segment.path);
    }
    try {
        return std::make_unique<PlainStream>(segment.path);
    } catch (const std::filesystem::filesystem_error& error) {
        if (error.code() != std::errc::no_such_file_or_directory) {
            throw;
        }
    }
    // A writer compressed it after it was listed.
    auto compressed = segment.path;
    compressed += kCompressedSuffix;
    return std::make_unique<GzipStream>(compressed);
}

}  // namespace meridian::tape
