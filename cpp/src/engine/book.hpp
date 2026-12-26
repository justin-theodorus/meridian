#pragma once

#include <cstdint>
#include <functional>
#include <list>
#include <map>
#include <vector>

#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// One symbol's book: at each price, the Market liquidity the Tape shows and the Participant orders
// resting beside it. Every method appends the fills it causes to events.
class Book {
public:
    // Matches the order against the other side, then rests any remainder.
    void submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events);

    void apply(const BookSnapshot& snapshot);
    void apply(const BookUpdate& update);
    void apply(std::uint64_t tape_offset, const Trade& trade, std::vector<Event>& events);

private:
    struct RestingOrder {
        OrderId id;
        Quantity remaining;
        // The Queue estimate. Never decreases from one order to the next at a price, because a
        // newer order joins behind everything there.
        Quantity ahead;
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
        // Lowers the Queue estimates by a trade of this size.
        void take_from_queue(Quantity size);
        [[nodiscard]] bool empty() const;
    };

    // Both maps run from best price to worst.
    std::map<Price, Level, std::greater<>> bids_;
    std::map<Price, Level, std::less<>> asks_;
};

}  // namespace meridian::engine
