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

// One symbol's book: at each price, the Market liquidity the Tape shows and the Participant orders
// resting beside it. Every method appends the events it causes.
class Book {
public:
    // Matches the order against the other side, then rests any remainder.
    void submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events);

    void cancel(const CancelOrder& cancel, std::vector<Event>& events);

    void apply(const BookSnapshot& snapshot, std::vector<Event>& events);
    void apply(const BookUpdate& update, std::vector<Event>& events);
    void apply(std::uint64_t tape_offset, const Trade& trade, std::vector<Event>& events);

private:
    struct RestingOrder {
        OrderId id;
        Quantity remaining;
        // Never decreases from one order to the next at a price, because a newer order joins behind
        // everything there.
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
        // Oldest first.
        std::list<RestingOrder> orders;

        void set_market_size(Quantity size);
        [[nodiscard]] bool empty() const;
    };

    void emit_top_change(const std::string& symbol, std::vector<Event>& events);
    void forget_filled(const std::vector<Event>& events);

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
