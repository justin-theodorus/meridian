#include "meridian/engine/replay.hpp"

#include <algorithm>
#include <limits>
#include <ranges>
#include <stdexcept>
#include <utility>

#include "engine/market_records.hpp"
#include "fnv1a.hpp"
#include "tape/segments.hpp"

namespace meridian::engine {
namespace {

bool is_before(std::uint64_t offset, std::int64_t timestamp_ns, const TapePosition& position) {
    if (const auto* target = std::get_if<TapeOffset>(&position)) {
        return offset < target->value;
    }
    return timestamp_ns < std::get<TapeTimestamp>(position).ns;
}

std::map<std::string, bool, std::less<>> out_of_sync(const std::set<std::string>& symbols) {
    if (symbols.empty()) {
        throw std::invalid_argument("A replay needs at least one symbol");
    }
    std::map<std::string, bool, std::less<>> is_synced;
    for (const auto& symbol : symbols) {
        is_synced.emplace(symbol, false);
    }
    return is_synced;
}

// The Tape offset to read from so that every symbol's last snapshot before start is included, or 0
// when a symbol has none.
std::uint64_t warm_up_offset(const std::filesystem::path& directory,
                             const std::set<std::string>& symbols, const TapePosition& start) {
    std::map<std::string, std::uint64_t, std::less<>> last_snapshots;
    std::uint64_t segment_end = std::numeric_limits<std::uint64_t>::max();
    const auto segments = tape::list_segments(directory);
    for (const auto& segment : segments | std::views::reverse) {
        if (!is_before(segment.first_offset, segment.first_timestamp_ns, start)) {
            continue;
        }
        std::map<std::string, std::uint64_t, std::less<>> in_segment;
        auto reader = tape::TapeReader::from_offset(directory, segment.first_offset);
        while (const auto record = reader.next()) {
            if (record->offset >= segment_end ||
                !is_before(record->offset, record->timestamp_ns, start)) {
                break;
            }
            const auto market_record = view_market_record(*record);
            if (market_record && market_record->type == MarketRecordType::BookSnapshot &&
                symbols.contains(std::string(market_record->symbol))) {
                in_segment.insert_or_assign(std::string(market_record->symbol), record->offset);
            }
        }
        // Keeps what a newer segment already gave.
        last_snapshots.merge(in_segment);
        if (last_snapshots.size() == symbols.size()) {
            return std::ranges::min(last_snapshots | std::views::values);
        }
        segment_end = segment.first_offset;
    }
    return 0;
}

tape::TapeReader open_reader(const std::filesystem::path& directory,
                             const std::set<std::string>& symbols, const TapeRange& range) {
    if (!range.from) {
        return tape::TapeReader::from_start(directory);
    }
    const auto offset = warm_up_offset(directory, symbols, *range.from);
    return tape::TapeReader::from_offset(directory, offset);
}

}  // namespace

TapeReplay::TapeReplay(const std::filesystem::path& directory,
                       const std::set<std::string>& symbols, const TapeRange& range)
    : range_(range),
      is_synced_(out_of_sync(symbols)),
      reader_(open_reader(directory, symbols, range)),
      tape_hash_(Fnv1a().value()) {}

std::optional<ReplayStep> TapeReplay::next() {
    while (auto step_or_gap = next_or_gap()) {
        if (auto* step = std::get_if<ReplayStep>(&*step_or_gap)) {
            return std::move(*step);
        }
    }
    return std::nullopt;
}

std::optional<std::variant<ReplayStep, ReplayGap>> TapeReplay::next_or_gap() {
    if (is_done_) {
        return std::nullopt;
    }
    try {
        auto step = read_next();
        is_done_ = !step;
        return step;
    } catch (...) {
        is_done_ = true;
        throw;
    }
}

void TapeReplay::run(Engine& engine) {
    try {
        while (const auto step = next()) {
            engine.process(step->command);
        }
    } catch (...) {
        is_done_ = true;
        throw;
    }
}

std::optional<std::variant<ReplayStep, ReplayGap>> TapeReplay::read_next() {
    while (const auto record = reader_.next()) {
        if (range_.until && !is_before(record->offset, record->timestamp_ns, *range_.until)) {
            return std::nullopt;
        }
        const auto market_record = view_market_record(*record);
        if (!market_record) {
            continue;
        }
        const auto book = is_synced_.find(market_record->symbol);
        if (book == is_synced_.end()) {
            continue;
        }
        Fnv1a hash(tape_hash_);
        hash.add(record->crc32);
        tape_hash_ = hash.value();
        const bool is_warm_up =
            range_.from && is_before(record->offset, record->timestamp_ns, *range_.from);
        auto command = decode_command(*market_record);
        auto& is_synced = book->second;
        if (market_record->type == MarketRecordType::BookSnapshot) {
            is_synced = true;
        } else if (market_record->type == MarketRecordType::Gap) {
            is_synced = false;
            return ReplayGap{record->offset, book->first, record->timestamp_ns, is_warm_up};
        }
        const bool is_unusable_update =
            market_record->type == MarketRecordType::BookUpdate && !is_synced;
        if (!command || is_unusable_update) {
            continue;
        }
        return ReplayStep{std::move(*command), is_warm_up, record->timestamp_ns};
    }
    return std::nullopt;
}

}  // namespace meridian::engine
