#include "engine/book.hpp"

#include <algorithm>
#include <cstdint>

namespace meridian::engine {
namespace {

Side opposite(Side side) {
    return side == Side::Buy ? Side::Sell : Side::Buy;
}

Quantity operator-(Quantity left, Quantity right) {
    return {left.units - right.units};
}

// Returns what is left of the incoming order.
template <typename Levels>
Quantity match(OrderId order_id, const SubmitOrder& order, Levels& levels,
               std::vector<Event>& events) {
    Quantity remaining = order.quantity;
    std::uint32_t fill_index = 0;
    const auto emit_fill = [&](OrderId filled_order_id, Side side, Price price, Quantity quantity,
                               Quantity left_open) {
        events.emplace_back(OrderFilled{{order_id.tape_offset, fill_index++}, filled_order_id,
                                        order.symbol, side, price, quantity, left_open});
    };

    while (remaining.units > 0 && !levels.empty()) {
        const auto best = levels.begin();
        auto& [price, level] = *best;
        // The map orders prices best first, so a limit ahead of the best price does not reach it.
        if (levels.key_comp()(order.price, price)) {
            break;
        }
        auto& resting = level.front();
        const Quantity quantity = std::min(remaining, resting.remaining);
        remaining = remaining - quantity;
        resting.remaining = resting.remaining - quantity;
        emit_fill(order_id, order.side, price, quantity, remaining);
        emit_fill(resting.id, opposite(order.side), price, quantity, resting.remaining);

        if (resting.remaining.units == 0) {
            level.pop_front();
        }
        if (level.empty()) {
            levels.erase(best);
        }
    }
    return remaining;
}

}  // namespace

void Book::submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events) {
    const bool is_buy = order.side == Side::Buy;
    const Quantity remaining = is_buy ? match(order_id, order, asks_, events)
                                      : match(order_id, order, bids_, events);
    if (remaining.units == 0) {
        return;
    }
    auto& level = is_buy ? bids_[order.price] : asks_[order.price];
    level.push_back({order_id, remaining});
}

}  // namespace meridian::engine
