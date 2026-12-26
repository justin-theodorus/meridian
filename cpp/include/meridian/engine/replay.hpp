#pragma once

#include <cstdint>
#include <filesystem>
#include <functional>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <variant>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

struct TapeOffset {
    std::uint64_t value;
};

// Names the first record stamped at or after it.
struct TapeTimestamp {
    std::int64_t ns;
};

using TapePosition = std::variant<TapeOffset, TapeTimestamp>;

// Includes from and excludes until. A missing end reaches to that end of the Tape.
struct TapeRange {
    std::optional<TapePosition> from;
    std::optional<TapePosition> until;
};

struct ReplayStep {
    // Carries the record's own Tape offset. A caller that adds orders renumbers the merged stream.
    Command command;
    // The record lies before the range and only rebuilds the book the range starts with.
    bool is_warm_up;
};

// Streams a Tape range's market events as engine commands, in Tape order.
//
// A book is only known from a snapshot onwards, so a replay that starts partway first yields the
// records since the last snapshot of each symbol as warm-up steps. Hold orders back until those are
// through. The range then goes on exactly as in a replay of the whole Tape. Finding that snapshot
// reads backwards from the start of the range, to the start of the Tape for a symbol without one.
//
// Book updates are skipped while a symbol's book is out of sync: before its first snapshot, and
// from a Gap to the next one. Until then the engine keeps the Market liquidity it last knew.
//
// Records are never reordered: recovery has to repeat the order the live Simulator matched them in
// (ADR 0008). So a trade recorded after the update that shows it does count twice against a Queue
// estimate, as Engine::process warns.
class TapeReplay {
public:
    // Replays only the named symbols. Throws std::invalid_argument when there are none, and what
    // next() throws when the search for their snapshots meets a record it cannot read.
    TapeReplay(const std::filesystem::path& directory, const std::set<std::string>& symbols,
               const TapeRange& range = {});

    // The next step, or nullopt once the range ends.
    //
    // Throws tape::TapeCorruptError for a damaged Tape or a malformed market record, and
    // std::runtime_error for a record type it cannot replay. The replay ends there for good.
    [[nodiscard]] std::optional<ReplayStep> next();

    // Processes every remaining step, warm-up included, so the engine should hold no orders at the
    // start of a replay with a warm-up. When the engine refuses a step, as it does a price that is
    // not positive, its exception ends the replay for good too.
    void run(Engine& engine);

private:
    // Whether each replayed symbol's book is in sync.
    using BookSync = std::map<std::string, bool, std::less<>>;

    [[nodiscard]] std::optional<ReplayStep> read_next();

    TapeRange range_;
    BookSync is_synced_;
    tape::TapeReader reader_;
    bool is_done_ = false;
};

}  // namespace meridian::engine
