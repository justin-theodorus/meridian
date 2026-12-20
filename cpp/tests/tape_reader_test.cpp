#include "meridian/tape/reader.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <algorithm>
#include <iterator>
#include <limits>
#include <string>
#include <vector>

#include "tape_files.hpp"

namespace meridian::tape {
namespace {

using testing::Record;
using testing::TapeDirectory;

constexpr std::uint16_t kMarketEvent = 1;
constexpr std::uint16_t kOrderCommand = 2;

std::vector<Record> drain(TapeReader reader) {
    std::vector<Record> records;
    while (auto record = reader.next()) {
        records.push_back({record->offset, record->timestamp_ns, record->record_type,
                           std::string(reinterpret_cast<const char*>(record->payload.data()),
                                       record->payload.size())});
    }
    return records;
}

TEST(TapeReader, ReadsEveryRecordOfTheActiveSegmentInOrder) {
    const TapeDirectory tape;
    const std::vector<Record> records = {
        {0, 1'700'000'000'000'000'000, kMarketEvent, "depth"},
        {1, 1'700'000'000'000'000'500, kOrderCommand, ""},
        {2, 1'700'000'000'000'001'000, kMarketEvent, std::string("\0\xff", 2) + "trade"},
    };
    tape.write_segment(records);

    EXPECT_EQ(drain(TapeReader::from_start(tape.path())), records);
}

const std::vector<Record> kRecords = {
    {0, 100, kMarketEvent, ""},
    {1, 200, kOrderCommand, "x"},
    {2, 300, kMarketEvent, std::string(50, 'd')},
    {3, 400, kMarketEvent, std::string(256, '\xab')},
    {4, 500, kOrderCommand, "zzz"},
};

// The records of kRecords that end at or before `position` bytes into their segment.
std::vector<Record> intact_before(std::size_t position) {
    std::vector<Record> intact;
    std::size_t end = 0;
    for (const auto& record : kRecords) {
        end += testing::encode(record).size();
        if (end > position) {
            break;
        }
        intact.push_back(record);
    }
    return intact;
}

TEST(TapeReader, StopsQuietlyWhereTheActiveSegmentIsTruncated) {
    const TapeDirectory tape;
    const auto segment = tape.write_segment(kRecords);
    const auto data = testing::read_file(segment);

    for (std::size_t position = 0; position <= data.size(); ++position) {
        testing::write_file(segment, data.substr(0, position));

        EXPECT_EQ(drain(TapeReader::from_start(tape.path())), intact_before(position))
            << "truncated at " << position;
    }
}

TEST(TapeReader, StopsQuietlyAtTheFirstRecordOfTheActiveSegmentThatFailsItsCrc) {
    const TapeDirectory tape;
    const auto segment = tape.write_segment(kRecords);
    const auto data = testing::read_file(segment);

    for (std::size_t position = 0; position < data.size(); ++position) {
        auto damaged = data;
        damaged[position] = static_cast<char>(damaged[position] ^ '\xff');
        testing::write_file(segment, damaged);

        EXPECT_EQ(drain(TapeReader::from_start(tape.path())), intact_before(position))
            << "flipped byte " << position;
    }
}

TEST(TapeReader, ReadsCompressedClosedSegmentsThenTheActiveOne) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    tape.write_segment({kRecords[2], kRecords[3]}, true);
    tape.write_segment({kRecords[4]});

    EXPECT_EQ(drain(TapeReader::from_start(tape.path())), kRecords);
}

struct ClosedSegmentDamage {
    const char* name;
    std::string (*damage)(const std::filesystem::path& segment);
};

void PrintTo(const ClosedSegmentDamage& damage, std::ostream* out) {
    *out << damage.name;
}

const ClosedSegmentDamage kClosedSegmentDamages[] = {
    {"TruncatedGzip",
     [](const auto& segment) {
         const auto data = testing::read_file(segment);
         return data.substr(0, data.size() / 2);
     }},
    {"FlippedGzipByte",
     [](const auto& segment) {
         auto data = testing::read_file(segment);
         data[data.size() / 2] = static_cast<char>(data[data.size() / 2] ^ '\xff');
         return data;
     }},
    {"TornLastRecord",
     [](const auto& segment) {
         const auto whole = testing::gunzip(segment);
         return testing::gzip(whole.substr(0, whole.size() - 1));
     }},
    {"NotGzip", [](const auto& segment) { return testing::gunzip(segment); }},
    {"Empty", [](const auto&) { return testing::gzip(""); }},
    {"TrailingJunk", [](const auto& segment) { return testing::read_file(segment) + "junk"; }},
};

class DamagedClosedSegment : public ::testing::TestWithParam<ClosedSegmentDamage> {};

TEST_P(DamagedClosedSegment, ThrowsInsteadOfEndingTheTape) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    const auto closed = tape.write_segment({kRecords[2], kRecords[3]}, true);
    tape.write_segment({kRecords[4]});
    testing::write_file(closed, GetParam().damage(closed));

    EXPECT_THROW((void)drain(TapeReader::from_start(tape.path())), TapeCorruptError);
}

TEST_P(DamagedClosedSegment, ThrowsEvenWhenItIsTheLastSegment) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    // A crash between a roll and the next append leaves a compressed segment last.
    const auto closed = tape.write_segment({kRecords[2], kRecords[3]}, true);
    testing::write_file(closed, GetParam().damage(closed));

    EXPECT_THROW((void)drain(TapeReader::from_start(tape.path())), TapeCorruptError);
}

TEST(TapeReader, ARecordAfterDamageIsNeverReturnedOnceTheReaderHasThrown) {
    const TapeDirectory tape;
    const auto closed = tape.write_segment({kRecords[0], kRecords[1]}, true);
    tape.write_segment({kRecords[2], kRecords[3], kRecords[4]});
    testing::write_file(closed, testing::gzip(testing::gunzip(closed).substr(0, 30)));
    auto reader = TapeReader::from_start(tape.path());

    ASSERT_EQ(reader.next()->offset, 0U);
    EXPECT_THROW((void)reader.next(), TapeCorruptError);
    EXPECT_EQ(reader.next(), std::nullopt);
}

INSTANTIATE_TEST_SUITE_P(TapeReader, DamagedClosedSegment,
                         ::testing::ValuesIn(kClosedSegmentDamages),
                         [](const auto& test) { return std::string(test.param.name); });

std::string corrupt_error(const TapeDirectory& tape) {
    try {
        (void)drain(TapeReader::from_start(tape.path()));
    } catch (const TapeCorruptError& error) {
        return error.what();
    }
    return "no error";
}

TEST(TapeReader, RefusesAnActiveSegmentWhoseTapeOffsetsAreNotConsecutive) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1], kRecords[3]});

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("Tape offset 3"));
}

TEST(TapeReader, RefusesATapeOffsetThatWrapsAround) {
    const TapeDirectory tape;
    constexpr auto kLastOffset = std::numeric_limits<std::uint64_t>::max();
    tape.write_segment({{kLastOffset, 1, kMarketEvent, ""}, {0, 2, kMarketEvent, ""}});

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("follows Tape offset"));
}

TEST(TapeReader, RefusesARecordStampedBeforeThePreviousOne) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], {1, 99, kMarketEvent, ""}});

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("stamped before"));
}

TEST(TapeReader, RefusesASegmentWhoseFirstRecordIsNotWhatItsNameSays) {
    const TapeDirectory tape;
    const auto segment = tape.write_segment({kRecords[1]});
    std::filesystem::rename(segment,
                            tape.path() / "00000000000000000001_+0000000000000000201.tape");

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("not what its name says"));
}

TEST(TapeReader, RefusesASegmentThatDoesNotStartAfterThePreviousOne) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    tape.write_segment({kRecords[3]});

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("previous segment ends"));
}

TEST(TapeReader, RefusesASegmentThatStartsBeforeThePreviousOneEnded) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    tape.write_segment({{2, 150, kMarketEvent, ""}});

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("starts before the previous segment"));
}

TEST(TapeReader, RefusesTwoSegmentsNamedWithOneTapeOffset) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0]});
    testing::write_file(tape.path() / "00000000000000000000_+0000000000000000001.tape", "");

    EXPECT_THAT(corrupt_error(tape), ::testing::HasSubstr("start at one Tape offset"));
}

TEST(TapeReader, PrefersTheCompressedCopyWhenACrashLeftBoth) {
    const TapeDirectory tape;
    tape.write_segment({kRecords[0], kRecords[1]}, true);
    const auto original = tape.write_segment({kRecords[0], kRecords[1]});
    testing::write_file(original, "torn");
    tape.write_segment({kRecords[2]});

    const std::vector<Record> expected = {kRecords[0], kRecords[1], kRecords[2]};
    EXPECT_EQ(drain(TapeReader::from_start(tape.path())), expected);
}

TEST(TapeReader, IgnoresFilesThatAreNotSegments) {
    const TapeDirectory tape;
    const auto segment = tape.write_segment(kRecords);
    testing::write_file(tape.path() / (segment.filename().string() + ".torn-5-1"), "junk");
    testing::write_file(tape.path() / (segment.filename().string() + ".gz.partial"), "junk");
    testing::write_file(tape.path() / "README", "junk");

    EXPECT_EQ(drain(TapeReader::from_start(tape.path())), kRecords);
}

TEST(TapeReader, AnEmptyTapeHasNoRecords) {
    const TapeDirectory tape;

    EXPECT_EQ(drain(TapeReader::from_start(tape.path())), std::vector<Record>{});
}

// Equal timestamps straddle segment boundaries, so a seek must not start at the segment whose
// first timestamp matches.
class SeekableTape : public ::testing::Test {
protected:
    static constexpr std::int64_t kTimestamps[] = {10, 10, 20, 20, 20, 30, 40, 40, 40, 40, 50};
    static constexpr std::size_t kRecordsPerSegment = 2;

    void SetUp() override {
        for (std::size_t offset = 0; offset < std::size(kTimestamps); ++offset) {
            records_.push_back(
                {offset, kTimestamps[offset], kMarketEvent, std::string(offset, 'p')});
        }
        for (std::size_t start = 0; start < records_.size(); start += kRecordsPerSegment) {
            const auto end = std::min(start + kRecordsPerSegment, records_.size());
            const std::vector<Record> segment(records_.begin() + static_cast<std::ptrdiff_t>(start),
                                              records_.begin() + static_cast<std::ptrdiff_t>(end));
            segments_.push_back(tape_.write_segment(segment, end < records_.size()));
        }
    }

    [[nodiscard]] std::vector<Record> records_from(std::size_t index) const {
        return {records_.begin() + static_cast<std::ptrdiff_t>(std::min(index, records_.size())),
                records_.end()};
    }

    TapeDirectory tape_;
    std::vector<Record> records_;
    std::vector<std::filesystem::path> segments_;
};

TEST_F(SeekableTape, SeekingByTapeOffsetLandsOnThatRecord) {
    for (std::uint64_t offset = 0; offset < records_.size() + 2; ++offset) {
        EXPECT_EQ(drain(TapeReader::from_offset(tape_.path(), offset)), records_from(offset))
            << "offset " << offset;
    }
}

TEST_F(SeekableTape, SeekingByTimestampLandsOnTheFirstRecordAtOrAfterIt) {
    for (std::int64_t timestamp = -1; timestamp < 60; ++timestamp) {
        const auto first = std::ranges::find_if(records_, [timestamp](const Record& record) {
            return record.timestamp_ns >= timestamp;
        });
        EXPECT_EQ(drain(TapeReader::from_timestamp(tape_.path(), timestamp)),
                  records_from(static_cast<std::size_t>(first - records_.begin())))
            << "timestamp " << timestamp;
    }
}

TEST_F(SeekableTape, SeekingNeverReadsTheSegmentsBeforeTheTarget) {
    for (const auto& segment : {segments_[0], segments_[1]}) {
        testing::write_file(segment, "not a segment");
    }

    EXPECT_THROW((void)drain(TapeReader::from_start(tape_.path())), TapeCorruptError);
    EXPECT_EQ(drain(TapeReader::from_offset(tape_.path(), 4)), records_from(4));
    EXPECT_EQ(drain(TapeReader::from_timestamp(tape_.path(), 30)), records_from(5));
}

}  // namespace
}  // namespace meridian::tape
