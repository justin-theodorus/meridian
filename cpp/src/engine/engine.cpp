#include "meridian/engine/engine.hpp"

#include <optional>
#include <stdexcept>
#include <string>
#include <unordered_map>
#include <variant>
#include <vector>

#include "engine/book.hpp"
#include "engine/output_hash.hpp"

namespace meridian::engine {

namespace {

std::optional<RejectReason> problem_with(const SubmitOrder& order) {
    if (order.price && order.price->units <= 0) {
        return RejectReason::PriceNotPositive;
    }
    if (order.quantity.units <= 0) {
        return RejectReason::QuantityNotPositive;
    }
    if (!order.price && order.time_in_force != TimeInForce::ImmediateOrCancel) {
        return RejectReason::MarketOrderMustBeIoc;
    }
    return std::nullopt;
}

FeeRates checked(FeeRates rates) {
    for (const auto rate : {rates.maker, rates.taker}) {
        if (rate < 0 || rate > kUnitsPerOne) {
            throw std::invalid_argument("A fee rate must be between 0 and 1");
        }
    }
    return rates;
}

}  // namespace

struct Engine::State {
    State(QueueModel model, FeeRates rates) : queue_model(model), fee_rates(checked(rates)) {}

    QueueModel queue_model;
    FeeRates fee_rates;
    // Only ever looked up: iterating an unordered map would make output depend on its layout.
    std::unordered_map<std::string, Book> books;
    std::optional<std::uint64_t> last_offset;
    std::vector<Event> events;
    OutputHash output_hash;

    Book& book(const std::string& symbol) {
        return books.try_emplace(symbol, queue_model, fee_rates).first->second;
    }

    void check_offset(std::uint64_t offset) const {
        if (last_offset && offset <= *last_offset) {
            throw std::invalid_argument("Tape offset " + std::to_string(offset) +
                                        " does not follow " + std::to_string(*last_offset));
        }
    }

    void apply(std::uint64_t offset, const SubmitOrder& order) {
        const OrderId order_id{offset};
        if (const auto reason = problem_with(order)) {
            events.emplace_back(OrderRejected{order_id, order.symbol, *reason});
            return;
        }
        events.emplace_back(OrderAccepted{order_id, order.symbol, order.side, order.price,
                                          order.quantity, order.time_in_force, queue_model});
        book(order.symbol).submit(order_id, order, events);
    }

    void apply(std::uint64_t, const BookSnapshot& snapshot) {
        book(snapshot.symbol).apply(snapshot, events);
    }

    void apply(std::uint64_t, const BookUpdate& update) {
        book(update.symbol).apply(update, events);
    }

    void apply(std::uint64_t offset, const Trade& trade) {
        book(trade.symbol).apply(offset, trade, events);
    }

    void apply(std::uint64_t, const CancelOrder& cancel) {
        book(cancel.symbol).cancel(cancel, events);
    }
};

namespace {

void check(const std::vector<PriceLevel>& levels) {
    for (const auto& level : levels) {
        if (level.price.units <= 0) {
            throw std::invalid_argument("Level price must be positive");
        }
        if (level.size.units < 0) {
            throw std::invalid_argument("Level size must not be negative");
        }
    }
}

void check(const BookSnapshot& snapshot) {
    check(snapshot.levels);
}

void check(const BookUpdate& update) {
    check(update.levels);
}

void check(const Trade& trade) {
    if (trade.price.units <= 0) {
        throw std::invalid_argument("Trade price must be positive");
    }
    if (trade.size.units <= 0) {
        throw std::invalid_argument("Trade size must be positive");
    }
}

// An invalid order command gets a rejection event, so that its sender hears of it.
void check(const SubmitOrder&) {}
void check(const CancelOrder&) {}

}  // namespace

Engine::Engine(QueueModel queue_model, FeeRates fee_rates)
    : state_(std::make_unique<State>(queue_model, fee_rates)) {}
Engine::Engine(Engine&&) noexcept = default;
Engine& Engine::operator=(Engine&&) noexcept = default;
Engine::~Engine() = default;

std::span<const Event> Engine::process(const Command& command) {
    state_->check_offset(command.tape_offset);
    std::visit([](const auto& action) { check(action); }, command.action);

    state_->last_offset = command.tape_offset;
    state_->events.clear();
    std::visit([&](const auto& action) { state_->apply(command.tape_offset, action); },
               command.action);
    for (const auto& event : state_->events) {
        state_->output_hash.add(event);
    }
    return state_->events;
}

QueueModel Engine::queue_model() const noexcept {
    return state_->queue_model;
}

std::uint64_t Engine::output_hash() const noexcept {
    return state_->output_hash.value();
}

}  // namespace meridian::engine
