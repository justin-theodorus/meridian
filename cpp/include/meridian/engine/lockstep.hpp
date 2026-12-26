#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <optional>
#include <set>
#include <string>
#include <variant>
#include <vector>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/messages.hpp"
#include "meridian/engine/replay.hpp"

namespace meridian::engine {

// The kinds of tick a strategy wants to be stopped for.
struct Subscription {
    bool trades = true;
    bool top_of_book = true;
};

// What one Tape record did that the strategy has to react to.
struct LockstepUpdate {
    std::int64_t timestamp_ns;
    // The strategy's own orders that the record filled.
    std::vector<OrderFilled> fills;
    // Empty when the record caused fills but is of a kind the strategy did not subscribe to.
    std::variant<std::monostate, Trade, TopOfBookChanged> tick;
};

// Replays a Tape range through an engine one strategy trades on, on one thread (ADR 0003).
//
// It stops only at records the strategy has to react to, always before reading further into the
// engine, so an order submitted between two advances meets the book as those records left it. All
// records and orders are renumbered into one stream, so an order ID here is not a Tape offset.
class LockstepReplay {
public:
    // Processes the range's warm-up. Throws what TapeReplay's constructor and next() throw, and
    // what Engine throws for its arguments and for a record it refuses.
    LockstepReplay(const std::filesystem::path& directory, const std::set<std::string>& symbols,
                   const TapeRange& range, Subscription subscription,
                   QueueModel queue_model = QueueModel::Proportional, FeeRates fee_rates = {});

    // Processes records up to and including the next one the strategy has to react to. Returns
    // nullopt when only records stamped at or after the deadline are left, or none at all.
    // Throws as the constructor does.
    [[nodiscard]] std::optional<LockstepUpdate> advance(std::int64_t deadline_ns);

    // Submits an order right after the last processed record and returns its events, which for an
    // invalid order is a rejection.
    //
    // Throws std::invalid_argument when the symbol is not replayed, or when its book is out of sync
    // because the order would match Market liquidity that may be long gone.
    std::vector<Event> submit(const SubmitOrder& order);

    // False before the symbol's first snapshot and from a Gap to the next one. Orders already
    // resting keep filling from the trades the Tape has in the meantime.
    [[nodiscard]] bool is_synced(const std::string& symbol) const;

    // When the symbol's book was last updated, or 0 before that. A recorder outage puts no Gap on
    // the Tape until it is over, so until then only the book's age gives it away.
    [[nodiscard]] std::int64_t book_timestamp_ns(const std::string& symbol) const;

    // The best bid and ask as last known, also while the book is out of sync.
    [[nodiscard]] const TopOfBookChanged& top_of_book(const std::string& symbol) const;

    // The timestamp of the next record to process, or nullopt once the range is through.
    [[nodiscard]] std::optional<std::int64_t> next_timestamp_ns() const;

    // The Tape offset and timestamp of the last processed record, warm-up included; 0 before it.
    [[nodiscard]] std::uint64_t last_tape_offset() const noexcept { return last_tape_offset_; }
    [[nodiscard]] std::int64_t last_timestamp_ns() const noexcept { return last_timestamp_ns_; }

    // Market records processed inside the range, so without the warm-up.
    [[nodiscard]] std::uint64_t record_count() const noexcept { return record_count_; }
    // Gaps inside the range, over all symbols.
    [[nodiscard]] std::uint64_t gap_count() const noexcept { return gap_count_; }
    // Both are final once the range is through.
    [[nodiscard]] std::uint64_t tape_hash() const noexcept { return replay_.tape_hash(); }
    [[nodiscard]] std::uint64_t output_hash() const noexcept { return engine_.output_hash(); }

private:
    struct SymbolState {
        bool is_synced = false;
        std::int64_t book_timestamp_ns = 0;
        TopOfBookChanged top_of_book;
    };

    [[nodiscard]] const SymbolState& state(const std::string& symbol) const;
    // Applies the pending record and reads the next one.
    LockstepUpdate process_pending();

    TapeReplay replay_;
    Engine engine_;
    Subscription subscription_;
    std::map<std::string, SymbolState> symbols_;
    std::optional<std::variant<ReplayStep, ReplayGap>> pending_;
    // The last number in the merged stream of records and orders.
    std::uint64_t last_number_ = 0;
    std::uint64_t last_tape_offset_ = 0;
    std::int64_t last_timestamp_ns_ = 0;
    std::uint64_t record_count_ = 0;
    std::uint64_t gap_count_ = 0;
};

}  // namespace meridian::engine
