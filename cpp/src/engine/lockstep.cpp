#include "meridian/engine/lockstep.hpp"

#include <stdexcept>
#include <utility>

namespace meridian::engine {
namespace {

template <typename Field>
auto get(const std::variant<ReplayStep, ReplayGap>& pending, Field field) {
    return std::visit(field, pending);
}

constexpr auto kIsWarmUp = [](const auto& pending) { return pending.is_warm_up; };
constexpr auto kTimestamp = [](const auto& pending) { return pending.timestamp_ns; };

}  // namespace

LockstepReplay::LockstepReplay(const std::filesystem::path& directory,
                               const std::set<std::string>& symbols, const TapeRange& range,
                               Subscription subscription, QueueModel queue_model,
                               FeeRates fee_rates)
    : replay_(directory, symbols, range), engine_(queue_model, fee_rates), subscription_(subscription) {
    for (const auto& symbol : symbols) {
        symbols_[symbol].top_of_book.symbol = symbol;
    }
    pending_ = replay_.next_or_gap();
    while (pending_ && get(*pending_, kIsWarmUp)) {
        process_pending();
    }
    record_count_ = 0;
    gap_count_ = 0;
}

std::optional<LockstepUpdate> LockstepReplay::advance(std::int64_t deadline_ns) {
    while (pending_ && get(*pending_, kTimestamp) < deadline_ns) {
        auto update = process_pending();
        if (!update.fills.empty() || !std::holds_alternative<std::monostate>(update.tick)) {
            return update;
        }
    }
    return std::nullopt;
}

std::vector<Event> LockstepReplay::submit(const SubmitOrder& order) {
    if (!is_synced(order.symbol)) {
        throw std::invalid_argument("The book of " + order.symbol + " is out of sync");
    }
    const auto events = engine_.process({last_number_ + 1, order});
    ++last_number_;
    return {events.begin(), events.end()};
}

bool LockstepReplay::is_synced(const std::string& symbol) const {
    return state(symbol).is_synced;
}

std::int64_t LockstepReplay::book_timestamp_ns(const std::string& symbol) const {
    return state(symbol).book_timestamp_ns;
}

const TopOfBookChanged& LockstepReplay::top_of_book(const std::string& symbol) const {
    return state(symbol).top_of_book;
}

std::optional<std::int64_t> LockstepReplay::next_timestamp_ns() const {
    if (!pending_) {
        return std::nullopt;
    }
    return get(*pending_, kTimestamp);
}

const LockstepReplay::SymbolState& LockstepReplay::state(const std::string& symbol) const {
    const auto found = symbols_.find(symbol);
    if (found == symbols_.end()) {
        throw std::invalid_argument(symbol + " is not replayed");
    }
    return found->second;
}

LockstepUpdate LockstepReplay::process_pending() {
    // Taken out first, so that a record the engine refuses ends the replay.
    auto pending = std::move(*pending_);
    pending_.reset();
    ++record_count_;
    last_timestamp_ns_ = get(pending, kTimestamp);
    LockstepUpdate update{last_timestamp_ns_, {}, {}};
    if (const auto* gap = std::get_if<ReplayGap>(&pending)) {
        symbols_.at(gap->symbol).is_synced = false;
        ++gap_count_;
        last_tape_offset_ = gap->tape_offset;
        pending_ = replay_.next_or_gap();
        return update;
    }

    auto& step = std::get<ReplayStep>(pending);
    last_tape_offset_ = step.command.tape_offset;
    step.command.tape_offset = ++last_number_;
    for (const auto& event : engine_.process(step.command)) {
        if (const auto* fill = std::get_if<OrderFilled>(&event)) {
            update.fills.push_back(*fill);
        } else if (const auto* top = std::get_if<TopOfBookChanged>(&event)) {
            symbols_.at(top->symbol).top_of_book = *top;
            if (subscription_.top_of_book) {
                update.tick = *top;
            }
        }
    }
    if (const auto* snapshot = std::get_if<BookSnapshot>(&step.command.action)) {
        auto& state = symbols_.at(snapshot->symbol);
        state.is_synced = true;
        state.book_timestamp_ns = last_timestamp_ns_;
    } else if (const auto* book_update = std::get_if<BookUpdate>(&step.command.action)) {
        symbols_.at(book_update->symbol).book_timestamp_ns = last_timestamp_ns_;
    } else if (auto* trade = std::get_if<Trade>(&step.command.action);
               trade != nullptr && subscription_.trades) {
        update.tick = std::move(*trade);
    }
    pending_ = replay_.next_or_gap();
    return update;
}

}  // namespace meridian::engine
