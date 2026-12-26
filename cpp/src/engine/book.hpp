#pragma once

#include <functional>
#include <list>
#include <map>
#include <vector>

#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// The Participant orders resting in one symbol's book, matched by price-time priority.
class Book {
public:
    // Matches the order against the other side, rests any remainder and appends the fills.
    void submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events);

private:
    struct RestingOrder {
        OrderId id;
        Quantity remaining;
    };
    // Oldest first.
    using Level = std::list<RestingOrder>;

    // Both maps run from best price to worst.
    std::map<Price, Level, std::greater<>> bids_;
    std::map<Price, Level, std::less<>> asks_;
};

}  // namespace meridian::engine
