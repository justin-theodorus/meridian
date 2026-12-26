#pragma once

#include <cstdint>
#include <functional>
#include <list>
#include <map>
#include <optional>
#include <unordered_map>
#include <vector>

#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// How many units of 1e-8 make one.
inline constexpr std::int64_t kUnitsPerOne = 100'000'000;

// One symbol's book: at each price, the Market liquidity the Tape shows and the Participant orders
// resting beside it. Every method appends the events it causes.
class Book {
public:
    Book(QueueModel queue_model, FeeRates fee_rates)
        : queue_model_(queue_model), fee_rates_(fee_rates) {}

    // Matches a valid order against the other side, then rests or expires any remainder.
    void submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events);

    void cancel(const CancelOrder& cancel, std::vector<Event>& events);

    void apply(const BookSnapshot& snapshot, std::vector<Event>& events);
    void apply(const BookUpdate& update, std::vector<Event>& events);
    void apply(std::uint64_t tape_offset, const Trade& trade, std::vector<Event>& events);

private:
    struct RestingOrder {
        OrderId id;
        Quantity remaining;
        // Under the pessimistic Queue model it can exceed the level's size, and so be larger than a
        // newer order's.
        Quantity queue_estimate;
    };

    struct RestingAt {
        Side side;
        Price price;
    };

    struct Level {
        // As the Tape last showed it.
        Quantity market_size{};
        // market_size less the trades since, so the update that shows those trades is not mistaken
        // for cancels.
        Quantity untraded{};
        // The part of market_size that incoming orders can still take.
        Quantity available{};
        // What they took from the front of the queue since the Tape last showed the level.
        Quantity consumed{};
        // Oldest first.
        std::list<RestingOrder> orders;

        void set_market_size(Quantity size, QueueModel queue_model);
        // What incoming orders can take before they reach an order with this Queue estimate.
        [[nodiscard]] Quantity available_ahead_of(Quantity queue_estimate) const;
        void consume(Quantity quantity);
        [[nodiscard]] bool empty() const;
    };

    void emit_top_change(const std::string& symbol, std::vector<Event>& events);
    void forget_filled(const std::vector<Event>& events);

    QueueModel queue_model_;
    FeeRates fee_rates_;
    // Both maps run from best price to worst.
    std::map<Price, Level, std::greater<>> bids_;
    std::map<Price, Level, std::less<>> asks_;
    // Of Market liquidity only, as last emitted.
    std::optional<PriceLevel> best_bid_;
    std::optional<PriceLevel> best_ask_;
    // Where each resting order is, by its ID. Only ever looked up.
    std::unordered_map<std::uint64_t, RestingAt> resting_;
};

}  // namespace meridian::engine
