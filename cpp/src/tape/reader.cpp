#include "meridian/tape/reader.hpp"

#include <algorithm>
#include <string>
#include <utility>
#include <vector>

#include "tape/format.hpp"
#include "tape/segments.hpp"

namespace meridian::tape {
namespace {

// Payloads are read in chunks so a corrupt length never triggers a huge allocation.
constexpr std::size_t kReadChunkBytes = std::size_t{1} << 20U;

// Written as a subtraction so the largest Tape offset cannot wrap around to 0.
bool is_next_offset(std::uint64_t offset, std::uint64_t previous) noexcept {
    return offset != 0 && offset - 1 == previous;
}

class SegmentScanner {
public:
    SegmentScanner(const TapeSegment& segment, bool is_strict)
        : segment_(&segment), stream_(open_segment(segment)), is_strict_(is_strict) {}

    // Reads the next record's payload into `payload`; nullopt once the segment ends.
    //
    // The first incomplete or CRC-failing record ends the segment silently, as a torn tail;
    // when strict it throws instead, for segments that were closed whole.
    std::optional<RecordHeader> next(std::vector<std::byte>& payload) {
        if (is_done_) {
            return std::nullopt;
        }
        HeaderBytes header_bytes{};
        const std::size_t header_size = stream_->read(header_bytes.data(), kHeaderSize);
        if (header_size == 0) {
            finish();
            if (is_strict_ && position_ == 0) {
                throw TapeCorruptError(segment_->path.string() + " holds no records");
            }
            return std::nullopt;
        }
        auto header = header_size == kHeaderSize ? read_record(header_bytes, payload)
                                                 : std::nullopt;
        if (!header) {
            finish();
            if (is_strict_) {
                throw TapeCorruptError(segment_->path.string() +
                                       " has a torn or corrupt record at " +
                                       std::to_string(position_));
            }
            return std::nullopt;
        }
        check_order(*header);
        position_ += kHeaderSize + header->length;
        previous_ = header;
        return header;
    }

private:
    void check_order(const RecordHeader& record) const {
        const std::string path = segment_->path.string();
        if (!previous_) {
            if (record.offset != segment_->first_offset ||
                record.timestamp_ns != segment_->first_timestamp_ns) {
                throw TapeCorruptError(path + " starts with Tape offset " +
                                       std::to_string(record.offset) + " at timestamp_ns " +
                                       std::to_string(record.timestamp_ns) +
                                       ", not what its name says");
            }
            return;
        }
        if (!is_next_offset(record.offset, previous_->offset)) {
            throw TapeCorruptError("Tape offset " + std::to_string(record.offset) + " at byte " +
                                   std::to_string(position_) + " of " + path +
                                   " follows Tape offset " + std::to_string(previous_->offset));
        }
        if (record.timestamp_ns < previous_->timestamp_ns) {
            throw TapeCorruptError("Tape offset " + std::to_string(record.offset) + " in " + path +
                                   " is stamped before Tape offset " +
                                   std::to_string(previous_->offset));
        }
    }

    void finish() {
        is_done_ = true;
        stream_.reset();
    }

    std::optional<RecordHeader> read_record(const HeaderBytes& header_bytes,
                                            std::vector<std::byte>& payload) {
        const RecordHeader header = decode_header(header_bytes);
        read_payload(header.length, payload);
        if (payload.size() != header.length || !crc_matches(header_bytes, header.crc32, payload)) {
            return std::nullopt;
        }
        return header;
    }

    void read_payload(std::size_t length, std::vector<std::byte>& payload) {
        payload.clear();
        while (payload.size() < length) {
            const std::size_t start = payload.size();
            const std::size_t chunk = std::min(length - start, kReadChunkBytes);
            payload.resize(start + chunk);
            const std::size_t count = stream_->read(payload.data() + start, chunk);
            if (count < chunk) {
                payload.resize(start + count);
                return;
            }
        }
    }

    const TapeSegment* segment_;
    std::unique_ptr<SegmentStream> stream_;
    bool is_strict_;
    bool is_done_ = false;
    std::uint64_t position_ = 0;
    std::optional<RecordHeader> previous_;
};

void check_follows(const RecordHeader& previous, const TapeSegment& segment) {
    if (!is_next_offset(segment.first_offset, previous.offset)) {
        throw TapeCorruptError(segment.path.string() + " starts at Tape offset " +
                               std::to_string(segment.first_offset) +
                               ", but the previous segment ends at Tape offset " +
                               std::to_string(previous.offset));
    }
    if (segment.first_timestamp_ns < previous.timestamp_ns) {
        throw TapeCorruptError(segment.path.string() +
                               " starts before the previous segment's last record was stamped");
    }
}

std::size_t index_before(const std::vector<TapeSegment>& segments,
                         std::vector<TapeSegment>::const_iterator it) {
    const auto index = static_cast<std::size_t>(it - segments.begin());
    return index == 0 ? 0 : index - 1;
}

}  // namespace

struct TapeReader::State {
    std::vector<TapeSegment> segments;
    std::size_t next_segment = 0;
    std::optional<SegmentScanner> scanner;
    // The last record read, skipped or not, so the next segment can be checked against it.
    std::optional<RecordHeader> previous;
    // Reused for every record so streaming does not allocate per record (TP-5).
    std::vector<std::byte> payload;
    std::optional<std::uint64_t> from_offset;
    std::optional<std::int64_t> from_timestamp_ns;

    [[nodiscard]] std::optional<TapeRecordView> next();

    [[nodiscard]] bool is_before_target(const RecordHeader& record) const noexcept {
        return (from_offset && record.offset < *from_offset) ||
               (from_timestamp_ns && record.timestamp_ns < *from_timestamp_ns);
    }
};

TapeReader::TapeReader(std::unique_ptr<State> state) : state_(std::move(state)) {}
TapeReader::TapeReader(TapeReader&&) noexcept = default;
TapeReader& TapeReader::operator=(TapeReader&&) noexcept = default;
TapeReader::~TapeReader() = default;

std::unique_ptr<TapeReader::State> TapeReader::open(const std::filesystem::path& directory) {
    auto state = std::make_unique<State>();
    state->segments = list_segments(directory);
    return state;
}

TapeReader TapeReader::from_start(const std::filesystem::path& directory) {
    return TapeReader(open(directory));
}

TapeReader TapeReader::from_offset(const std::filesystem::path& directory, std::uint64_t offset) {
    auto state = open(directory);
    // The last segment starting at or before the target holds it.
    const auto after = std::ranges::upper_bound(state->segments, offset, {},
                                                &TapeSegment::first_offset);
    state->next_segment = index_before(state->segments, after);
    state->from_offset = offset;
    return TapeReader(std::move(state));
}

TapeReader TapeReader::from_timestamp(const std::filesystem::path& directory,
                                      std::int64_t timestamp_ns) {
    auto state = open(directory);
    // Records stamped at the target may end the segment before the first one named with it.
    const auto named_at = std::ranges::lower_bound(state->segments, timestamp_ns, {},
                                                   &TapeSegment::first_timestamp_ns);
    state->next_segment = index_before(state->segments, named_at);
    state->from_timestamp_ns = timestamp_ns;
    return TapeReader(std::move(state));
}

std::optional<TapeRecordView> TapeReader::next() {
    try {
        return state_->next();
    } catch (...) {
        // Like a Python generator, end for good: resuming would skip past the damage.
        state_->next_segment = state_->segments.size();
        state_->scanner.reset();
        throw;
    }
}

std::optional<TapeRecordView> TapeReader::State::next() {
    while (true) {
        if (!scanner) {
            if (next_segment == segments.size()) {
                return std::nullopt;
            }
            const auto& segment = segments[next_segment++];
            if (previous) {
                check_follows(*previous, segment);
            }
            const bool is_active = next_segment == segments.size() && !segment.is_compressed;
            scanner.emplace(segment, !is_active);
        }
        const auto header = scanner->next(payload);
        if (!header) {
            scanner.reset();
            continue;
        }
        previous = header;
        if (is_before_target(*header)) {
            continue;
        }
        return TapeRecordView{
            .offset = header->offset,
            .timestamp_ns = header->timestamp_ns,
            .record_type = header->record_type,
            .crc32 = header->crc32,
            .payload = payload,
        };
    }
}

}  // namespace meridian::tape
