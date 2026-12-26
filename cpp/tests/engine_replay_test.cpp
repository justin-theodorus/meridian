#include "meridian/engine/replay.hpp"

#include <gmock/gmock.h>
#include <gtest/gtest.h>

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <ostream>
#include <random>
#include <stdexcept>
#include <string>
#include <variant>
#include <vector>

#include "engine_messages.hpp"
#include "tape_files.hpp"

namespace {

using namespace meridian::engine;
using namespace meridian::engine::testing;
using meridian::tape::TapeCorruptError;
using meridian::tape::testing::append_le;
using meridian::tape::testing::Record;
using meridian::tape::testing::TapeDirectory;
using ::testing::ElementsAre;

// Record types and layouts as src/meridian/marketdata/tape_codec.py documents them.
constexpr std::uint16_t kRawMessage = 1;
constexpr std::uint16_t kRawSnapshot = 2;
constexpr std::uint16_t kBookSnapshot = 16;
constexpr std::uint16_t kBookUpdate = 17;
constexpr std::uint16_t kTrade = 18;
constexpr std::uint16_t kGap = 19;
constexpr std::uint16_t kFirstOrderCommand = 256;

constexpr std::int64_t kNsPerRecord = 10;

struct Content {
    std::uint16_t record_type;
    std::string payload;
};

std::string prefix(const std::string& symbol) {
    std::string out;
    append_le(out, std::int64_t{6});
    append_le(out, static_cast<std::uint8_t>(symbol.size()));
    return out + symbol;
}

void append_side(std::string& out, Side side) {
    append_le(out, static_cast<std::uint8_t>(side == Side::Buy ? 1 : 2));
}

void append_levels(std::string& out, const std::vector<PriceLevel>& levels) {
    append_le(out, static_cast<std::uint32_t>(levels.size()));
    for (const auto& level : levels) {
        append_side(out, level.side);
        append_le(out, level.price.units);
        append_le(out, level.size.units);
    }
}

Content snapshot(const std::vector<PriceLevel>& levels, const std::string& symbol = kBtc) {
    auto payload = prefix(symbol);
    append_le(payload, std::uint64_t{1});
    append_levels(payload, levels);
    return {kBookSnapshot, payload};
}

Content update(const std::vector<PriceLevel>& levels, const std::string& symbol = kBtc) {
    auto payload = prefix(symbol);
    append_le(payload, std::int64_t{5});
    append_le(payload, std::uint64_t{10});
    append_le(payload, std::uint64_t{12});
    append_levels(payload, levels);
    return {kBookUpdate, payload};
}

Content trade(Side aggressor, std::int64_t price, std::int64_t size,
              const std::string& symbol = kBtc) {
    auto payload = prefix(symbol);
    append_le(payload, std::int64_t{5});
    append_le(payload, std::uint64_t{7});
    append_side(payload, aggressor);
    append_le(payload, price);
    append_le(payload, size);
    return {kTrade, payload};
}

Content gap(const std::string& symbol = kBtc) {
    auto payload = prefix(symbol);
    append_le(payload, std::uint64_t{13});
    append_le(payload, std::uint64_t{19});
    return {kGap, payload};
}

std::int64_t timestamp_of(std::uint64_t offset) {
    return static_cast<std::int64_t>(offset) * kNsPerRecord;
}

// Writes one record per content, in segments of records_per_segment, all but the last compressed.
void write_tape(const TapeDirectory& tape, const std::vector<Content>& contents,
                std::size_t records_per_segment = 1000, std::uint64_t first_offset = 0) {
    std::vector<Record> segment;
    for (std::size_t i = 0; i < contents.size(); ++i) {
        const auto offset = first_offset + i;
        segment.push_back(
            {offset, timestamp_of(offset), contents[i].record_type, contents[i].payload});
        const bool is_last = i + 1 == contents.size();
        if (is_last || segment.size() == records_per_segment) {
            tape.write_segment(segment, !is_last);
            segment.clear();
        }
    }
}

struct SeenStep {
    std::uint64_t offset;
    bool is_warm_up;
    bool operator==(const SeenStep&) const = default;
};

void PrintTo(const SeenStep& step, std::ostream* out) {
    *out << step.offset << (step.is_warm_up ? " (warm-up)" : "");
}

std::vector<SeenStep> steps(TapeReplay replay) {
    std::vector<SeenStep> seen;
    while (const auto step = replay.next()) {
        seen.push_back({step->command.tape_offset, step->is_warm_up});
    }
    return seen;
}

struct Run {
    std::vector<Event> events;
    std::uint64_t output_hash;
};

// Replays the range with an order after every third record from first_order_offset on, priced from
// the offset alone. The merged stream leaves an odd number free after every record. Events caused
// before first_order_offset are left out, because they depend on how far back the replay began.
Run run_with_orders(TapeReplay replay, std::uint64_t first_order_offset) {
    Engine engine;
    std::vector<Event> events;
    const auto process = [&](const Command& command) {
        const auto caused = engine.process(command);
        if (command.tape_offset >= 2 * first_order_offset) {
            events.insert(events.end(), caused.begin(), caused.end());
        }
    };
    while (auto step = replay.next()) {
        const auto offset = step->command.tape_offset;
        step->command.tape_offset = 2 * offset;
        process(step->command);
        if (offset >= first_order_offset && offset % 3 == 0) {
            const auto side = offset % 2 == 0 ? Side::Buy : Side::Sell;
            const auto price = 98 + static_cast<std::int64_t>(offset % 5);
            process(submit(2 * offset + 1, side, price, 4, offset % 4 == 0 ? kEth : kBtc));
        }
    }
    return {events, engine.output_hash()};
}

// A busy Tape of two symbols whose only snapshots are near its start and after its one Gap.
std::vector<Content> recorded_session() {
    std::mt19937 random(16);
    const auto pick = [&random](std::uint32_t choices) {
        return static_cast<std::int64_t>(random() % choices);
    };
    std::vector<Content> contents = {
        {kRawSnapshot, prefix(kBtc) + "{}"},
        snapshot({bid(99, 10), bid(98, 8), ask(101, 10), ask(102, 8)}),
        snapshot({bid(99, 6), ask(101, 6)}, kEth),
    };
    while (contents.size() < 300) {
        const auto& symbol = pick(2) == 0 ? kBtc : kEth;
        const auto size = pick(12);
        switch (pick(4)) {
            case 0:
                contents.push_back(update({bid(97 + pick(3), size)}, symbol));
                break;
            case 1:
                contents.push_back(update({ask(101 + pick(3), size)}, symbol));
                break;
            case 2:
                contents.push_back(trade(pick(2) == 0 ? Side::Buy : Side::Sell, 98 + pick(5),
                                         size + 1, symbol));
                break;
            default:
                contents.push_back({kRawMessage, prefix("") + "{}"});
        }
        if (contents.size() == 200) {
            contents.push_back(gap());
            contents.push_back(update({bid(99, 500)}));
            contents.push_back(snapshot({bid(99, 7), ask(101, 7)}));
        }
    }
    return contents;
}

TEST(TapeReplay, FillsARestingOrderFromTheTapesMarketEvents) {
    const TapeDirectory tape;
    write_tape(tape,
               {snapshot({bid(100, 5), ask(101, 5)}), update({bid(100, 0), ask(102, 3)}),
                trade(Side::Sell, 100, 2), trade(Side::Buy, 101, 9)},
               1000, 10);
    Engine engine;
    engine.process(submit(1, Side::Buy, 100, 5));
    TapeReplay replay(tape.path(), {kBtc});

    replay.run(engine);

    // The sell trade at 100 fills 2 of the order; the ask levels are what the Tape last showed.
    EXPECT_THAT(process(engine, submit(20, Side::Sell, 100, 5)),
                ElementsAre(accepted(20, Side::Sell, 100, 5),
                            filled({20, 0}, 20, Side::Sell, {100, 3, 2}),
                            filled({20, 1}, 1, Side::Buy, {100, 3, 0})));
    EXPECT_THAT(process(engine, submit(21, Side::Buy, 102, 10)),
                ElementsAre(accepted(21, Side::Buy, 102, 10),
                            filled({21, 0}, 21, Side::Buy, {100, 2, 8}),
                            filled({21, 1}, 20, Side::Sell, {100, 2, 0}),
                            filled({21, 2}, 21, Side::Buy, {101, 5, 3}),
                            filled({21, 3}, 21, Side::Buy, {102, 3, 0})));
}

TEST(TapeReplay, GivesTheSameOutputHashEveryTime) {
    const TapeDirectory tape;
    write_tape(tape, recorded_session(), 40);
    const TapeRange range{TapeOffset{50}, TapeOffset{280}};

    const auto first = run_with_orders({tape.path(), {kBtc, kEth}, range}, 50);
    const auto second = run_with_orders({tape.path(), {kBtc, kEth}, range}, 50);
    const auto shorter =
        run_with_orders({tape.path(), {kBtc, kEth}, {TapeOffset{50}, TapeOffset{200}}}, 50);

    EXPECT_GT(first.events.size(), 100U);
    EXPECT_EQ(first.events, second.events);
    EXPECT_EQ(first.output_hash, second.output_hash);
    EXPECT_NE(first.output_hash, shorter.output_hash);
}

TEST(TapeReplay, SeeksToTheBookAReplayOfTheWholeTapeWouldHave) {
    const TapeDirectory tape;
    const auto contents = recorded_session();
    write_tape(tape, contents, 40);

    for (std::uint64_t start = 0; start <= contents.size(); start += 7) {
        const auto whole = run_with_orders({tape.path(), {kBtc, kEth}}, start);
        const auto by_offset =
            run_with_orders({tape.path(), {kBtc, kEth}, {TapeOffset{start}, {}}}, start);
        const auto by_timestamp = run_with_orders(
            {tape.path(), {kBtc, kEth}, {TapeTimestamp{timestamp_of(start) - 1}, {}}}, start);

        EXPECT_EQ(by_offset.events, whole.events) << start;
        EXPECT_EQ(by_timestamp.events, whole.events) << start;
    }
}

TEST(TapeReplay, WarmsUpFromTheLastSnapshotBeforeTheRange) {
    const TapeDirectory tape;
    write_tape(tape,
               {snapshot({bid(100, 1)}), update({bid(100, 2)}), snapshot({bid(100, 3)}),
                update({bid(100, 4)}), update({bid(100, 5)}), update({bid(100, 6)})},
               2);
    const std::vector<SeenStep> expected = {{2, true}, {3, true}, {4, false}, {5, false}};

    EXPECT_EQ(steps({tape.path(), {kBtc}, {TapeOffset{4}, {}}}), expected);
    EXPECT_EQ(steps({tape.path(), {kBtc}, {TapeTimestamp{timestamp_of(4)}, {}}}), expected);
}

TEST(TapeReplay, LeavesOlderSegmentsUnopenedWhenItNeedNotReadThem) {
    const TapeDirectory tape;
    write_tape(tape,
               {snapshot({bid(100, 1)}), update({bid(100, 2)}), snapshot({bid(100, 3)}),
                update({bid(100, 4)}), update({bid(100, 5)})},
               2);
    for (const auto& entry : std::filesystem::directory_iterator(tape.path())) {
        if (entry.path().filename().string().starts_with("00000000000000000000_")) {
            meridian::tape::testing::write_file(entry.path(), "damaged");
        }
    }

    EXPECT_THAT(steps({tape.path(), {kBtc}, {TapeOffset{4}, {}}}),
                ElementsAre(SeenStep{2, true}, SeenStep{3, true}, SeenStep{4, false}));
    EXPECT_THROW(steps({tape.path(), {kBtc}}), TapeCorruptError);
}

TEST(TapeReplay, StopsBeforeTheEndOfTheRange) {
    const TapeDirectory tape;
    write_tape(tape, {snapshot({}), update({}), update({}), update({})});

    EXPECT_THAT(steps({tape.path(), {kBtc}, {{}, TapeOffset{2}}}),
                ElementsAre(SeenStep{0, false}, SeenStep{1, false}));
    EXPECT_THAT(steps({tape.path(), {kBtc}, {{}, TapeTimestamp{timestamp_of(2)}}}),
                ElementsAre(SeenStep{0, false}, SeenStep{1, false}));
}

TEST(TapeReplay, YieldsOnlyTheWarmUpForARangePastTheEndOfTheTape) {
    const TapeDirectory tape;
    write_tape(tape, {trade(Side::Buy, 100, 1)});

    EXPECT_THAT(steps({tape.path(), {kBtc}, {TapeOffset{9}, {}}}),
                ElementsAre(SeenStep{0, true}));
    EXPECT_THAT(steps({tape.path(), {kBtc}, {TapeTimestamp{timestamp_of(9)}, {}}}),
                ElementsAre(SeenStep{0, true}));
}

TEST(TapeReplay, SkipsBookUpdatesButNotTradesWhileTheBookIsOutOfSync) {
    const TapeDirectory tape;
    write_tape(tape, {update({bid(100, 1)}), trade(Side::Buy, 100, 1), snapshot({}), update({}),
                      snapshot({}, kEth), gap(), update({}), update({}, kEth),
                      trade(Side::Buy, 100, 1), snapshot({}), update({})});

    EXPECT_THAT(steps({tape.path(), {kBtc, kEth}}),
                ElementsAre(SeenStep{1, false}, SeenStep{2, false}, SeenStep{3, false},
                            SeenStep{4, false}, SeenStep{7, false}, SeenStep{8, false},
                            SeenStep{9, false}, SeenStep{10, false}));
}

TEST(TapeReplay, ReportsTheReplayedSymbolsGaps) {
    const TapeDirectory tape;
    write_tape(tape, {snapshot({}), gap(), gap(kEth), trade(Side::Buy, 100, 1), gap()});
    TapeReplay replay(tape.path(), {kBtc}, {TapeOffset{3}, {}});

    std::vector<std::string> seen;
    while (const auto next = replay.next_or_gap()) {
        const auto* found = std::get_if<ReplayGap>(&*next);
        seen.push_back(found ? found->symbol + " " + std::to_string(found->timestamp_ns) +
                                   (found->is_warm_up ? " (warm-up)" : "")
                             : "step");
    }

    EXPECT_THAT(seen, ElementsAre("step", "BTCUSDT 10 (warm-up)", "step", "BTCUSDT 40"));
}

TEST(TapeReplay, StampsEachStepWithItsRecordsTimestamp) {
    const TapeDirectory tape;
    write_tape(tape, {snapshot({}), trade(Side::Buy, 100, 1)}, 1000, 7);
    TapeReplay replay(tape.path(), {kBtc});

    EXPECT_EQ(replay.next()->timestamp_ns, timestamp_of(7));
    EXPECT_EQ(replay.next()->timestamp_ns, timestamp_of(8));
}

TEST(TapeReplay, HashesTheRecordsItReplays) {
    const auto hash_of = [](const std::vector<Content>& contents, const TapeRange& range = {},
                            std::size_t records_per_segment = 1000) {
        const TapeDirectory tape;
        write_tape(tape, contents, records_per_segment);
        TapeReplay replay(tape.path(), {kBtc}, range);
        while (replay.next()) {
        }
        return replay.tape_hash();
    };
    const std::vector<Content> contents = {snapshot({bid(100, 5)}), trade(Side::Buy, 100, 1, kEth),
                                           trade(Side::Buy, 100, 1), gap()};
    const auto expected = hash_of(contents);

    EXPECT_EQ(hash_of(contents, {}, 1), expected);
    EXPECT_EQ(hash_of({contents[0], trade(Side::Buy, 100, 2, kEth), contents[2], contents[3]}),
              expected);
    EXPECT_NE(hash_of({contents[0], contents[1], trade(Side::Buy, 100, 2), contents[3]}), expected);
    EXPECT_NE(hash_of(contents, {{}, TapeOffset{3}}), expected);
}

TEST(TapeReplay, ReplaysOnlyTheNamedSymbols) {
    const TapeDirectory tape;
    write_tape(tape, {snapshot({}), snapshot({}, kEth), trade(Side::Buy, 100, 1),
                      trade(Side::Buy, 100, 1, kEth)});

    EXPECT_THAT(steps({tape.path(), {kEth}}),
                ElementsAre(SeenStep{1, false}, SeenStep{3, false}));
    EXPECT_THROW(TapeReplay(tape.path(), {}), std::invalid_argument);
}

TEST(TapeReplay, EndsForGoodAtAMalformedRecord) {
    const auto shortened = [](Content content) {
        content.payload.pop_back();
        return content;
    };
    const auto lengthened = [](Content content) {
        content.payload.push_back('\1');
        return content;
    };
    auto unknown_side = trade(Side::Buy, 100, 1);
    unknown_side.payload[prefix(kBtc).size() + 16] = '\3';
    const std::vector<Content> malformed = {
        shortened(snapshot({bid(100, 1)})), lengthened(snapshot({bid(100, 1)})),
        shortened(update({bid(100, 1)})),   lengthened(update({bid(100, 1)})),
        shortened(trade(Side::Buy, 100, 1)), lengthened(trade(Side::Buy, 100, 1)),
        shortened(gap()),                   lengthened(gap()),
        unknown_side,                       {kTrade, ""},
        {kTrade, prefix(kBtc).substr(0, 12)},
    };

    for (std::size_t i = 0; i < malformed.size(); ++i) {
        const TapeDirectory tape;
        write_tape(tape, {snapshot({}), malformed[i], trade(Side::Buy, 100, 1)});
        TapeReplay replay(tape.path(), {kBtc});

        EXPECT_TRUE(replay.next().has_value()) << i;
        EXPECT_THROW((void)replay.next(), TapeCorruptError) << i;
        EXPECT_FALSE(replay.next().has_value()) << i;
    }
}

TEST(TapeReplay, EndsForGoodAtARecordTheEngineRefuses) {
    const TapeDirectory tape;
    write_tape(tape, {trade(Side::Buy, 100, 0), trade(Side::Buy, 100, 1)});
    TapeReplay replay(tape.path(), {kBtc});
    Engine engine;

    EXPECT_THROW(replay.run(engine), std::invalid_argument);
    EXPECT_FALSE(replay.next().has_value());
}

TEST(TapeReplay, RefusesARecordTypeItCannotReplay) {
    const TapeDirectory tape;
    write_tape(tape, {{kFirstOrderCommand, ""}});

    EXPECT_THROW(steps({tape.path(), {kBtc}}), std::runtime_error);
}

}  // namespace
