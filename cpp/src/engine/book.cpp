#include "engine/book.hpp"

#include <algorithm>
#include <cstdint>
#include <iterator>
#include <limits>
#include <string>
#include <variant>

namespace meridian::engine {
namespace {

// The product of two sizes does not fit in 64 bits.
__extension__ using Int128 = __int128;

Side opposite(Side side) {
    return side == Side::Buy ? Side::Sell : Side::Buy;
}

Quantity operator+(Quantity left, Quantity right) {
    return {left.units + right.units};
}

Quantity operator-(Quantity left, Quantity right) {
    return {left.units - right.units};
}

// Rounds up, so a Queue estimate only reaches zero here when the level itself does.
Quantity scale_up(Quantity value, Quantity numerator, Quantity denominator) {
    const Int128 product = Int128{value.units} * numerator.units;
    return {static_cast<std::int64_t>((product + denominator.units - 1) / denominator.units)};
}

// Rounds up, so that many small fills never cost less than one large one.
Amount fee_on(Price price, Quantity quantity, std::int64_t rate) {
    constexpr Int128 kScale = Int128{kUnitsPerOne} * kUnitsPerOne;
    const Int128 value = Int128{price.units} * quantity.units;
    // Split, because the value times the rate does not always fit in 128 bits.
    const Int128 fee = value / kScale * rate + (value % kScale * rate + kScale - 1) / kScale;
    constexpr Int128 kLargest = std::numeric_limits<std::int64_t>::max();
    return {static_cast<std::int64_t>(std::min(fee, kLargest))};
}

// Appends the fills one command causes, numbering them in order.
class FillWriter {
public:
    FillWriter(std::uint64_t tape_offset, const std::string& symbol, FeeRates fee_rates,
               std::vector<Event>& events)
        : tape_offset_(tape_offset), symbol_(symbol), fee_rates_(fee_rates), events_(events) {}

    // The fill of the incoming order.
    void add_taker(OrderId order_id, Side side, Price price, Quantity quantity,
                   Quantity remaining) {
        add(order_id, side, price, quantity, remaining, fee_rates_.taker);
    }

    // The fill of a resting order.
    void add_maker(OrderId order_id, Side side, Price price, Quantity quantity,
                   Quantity remaining) {
        add(order_id, side, price, quantity, remaining, fee_rates_.maker);
    }

private:
    void add(OrderId order_id, Side side, Price price, Quantity quantity, Quantity remaining,
             std::int64_t fee_rate) {
        events_.emplace_back(OrderFilled{{tape_offset_, next_index_++},
                                         order_id,
                                         symbol_,
                                         side,
                                         price,
                                         quantity,
                                         remaining,
                                         fee_on(price, quantity, fee_rate)});
    }

    std::uint64_t tape_offset_;
    const std::string& symbol_;
    FeeRates fee_rates_;
    std::vector<Event>& events_;
    std::uint32_t next_index_ = 0;
};

// Returns what is left of the incoming order.
template <typename Levels>
Quantity match(OrderId order_id, const SubmitOrder& order, Levels& levels, FillWriter& fills) {
    Quantity remaining = order.quantity;
    auto position = levels.begin();
    // The map orders prices best first, so a limit ahead of a level's price does not reach it.
    const auto is_in_reach = [&](Price price) {
        return !order.price || !levels.key_comp()(*order.price, price);
    };
    while (remaining.units > 0 && position != levels.end() && is_in_reach(position->first)) {
        const Price price = position->first;
        auto& level = position->second;
        const auto take_market = [&](Quantity available) {
            const Quantity quantity = std::min(remaining, available);
            if (quantity.units > 0) {
                level.consume(quantity);
                remaining = remaining - quantity;
                fills.add_taker(order_id, order.side, price, quantity, remaining);
            }
        };

        while (!level.orders.empty()) {
            auto& resting = level.orders.front();
            take_market(level.available_ahead_of(resting.queue_estimate));
            if (remaining.units == 0) {
                break;
            }
            const Quantity quantity = std::min(remaining, resting.remaining);
            remaining = remaining - quantity;
            resting.remaining = resting.remaining - quantity;
            fills.add_taker(order_id, order.side, price, quantity, remaining);
            fills.add_maker(resting.id, opposite(order.side), price, quantity, resting.remaining);
            if (resting.remaining.units == 0) {
                level.orders.pop_front();
            }
        }
        take_market(level.available);

        position = level.empty() ? levels.erase(position) : std::next(position);
    }
    return remaining;
}

template <typename Levels>
void set_market_size(Levels& levels, Price price, Quantity size, QueueModel queue_model) {
    const auto position = levels.try_emplace(price).first;
    position->second.set_market_size(size, queue_model);
    if (position->second.empty()) {
        levels.erase(position);
    }
}

template <typename Levels>
void replace_market(Levels& levels, Side side, const BookSnapshot& snapshot,
                    QueueModel queue_model) {
    std::map<Price, Quantity> sizes;
    for (const auto& [price, level] : levels) {
        sizes.emplace(price, Quantity{0});
    }
    for (const auto& level : snapshot.levels) {
        if (level.side == side) {
            sizes.insert_or_assign(level.price, level.size);
        }
    }
    for (const auto& [price, size] : sizes) {
        set_market_size(levels, price, size, queue_model);
    }
}

// Fills in full every order at a better price than the trade.
template <typename Levels>
void fill_traded_through(Levels& levels, Side side, Price trade_price, FillWriter& fills) {
    auto position = levels.begin();
    while (position != levels.end() && levels.key_comp()(position->first, trade_price)) {
        auto& [price, level] = *position;
        for (const auto& resting : level.orders) {
            fills.add_maker(resting.id, side, price, resting.remaining, Quantity{0});
        }
        level.orders.clear();
        position = level.empty() ? levels.erase(position) : std::next(position);
    }
}

// Runs the trade down the queue at its price: the Market liquidity ahead of each order, then the
// order. What fills one order never reaches the next.
template <typename Levels>
void fill_at_trade_price(Levels& levels, Side side, const Trade& trade, FillWriter& fills) {
    const auto position = levels.find(trade.price);
    if (position == levels.end()) {
        return;
    }
    auto& level = position->second;
    level.untraded = level.untraded - std::min(level.untraded, trade.size);

    Quantity unfilled = trade.size;
    // The largest estimate so far, because an order also waits for the queue ahead of older ones.
    Quantity queue_ahead{};
    for (auto resting = level.orders.begin(); resting != level.orders.end();) {
        queue_ahead = std::max(queue_ahead, resting->queue_estimate);
        const Quantity quantity =
            std::min(resting->remaining, unfilled - std::min(queue_ahead, unfilled));
        resting->queue_estimate =
            resting->queue_estimate - std::min(resting->queue_estimate, unfilled);
        if (quantity.units > 0) {
            unfilled = unfilled - quantity;
            resting->remaining = resting->remaining - quantity;
            fills.add_maker(resting->id, side, trade.price, quantity, resting->remaining);
        }
        resting = resting->remaining.units == 0 ? level.orders.erase(resting) : std::next(resting);
    }
    if (level.empty()) {
        levels.erase(position);
    }
}

// The best price with Market liquidity, past any that hold only Participant orders.
template <typename Levels>
std::optional<PriceLevel> best_market_level(const Levels& levels, Side side) {
    for (const auto& [price, level] : levels) {
        if (level.market_size.units > 0) {
            return PriceLevel{side, price, level.market_size};
        }
    }
    return std::nullopt;
}

// Returns what the order had left.
template <typename Levels>
Quantity remove_order(Levels& levels, Price price, OrderId order_id) {
    const auto position = levels.find(price);
    auto& level = position->second;
    const auto order = std::ranges::find_if(
        level.orders, [order_id](const auto& resting) { return resting.id == order_id; });
    const Quantity remaining = order->remaining;
    level.orders.erase(order);
    if (level.empty()) {
        levels.erase(position);
    }
    return remaining;
}

}  // namespace

void Book::Level::set_market_size(Quantity size, QueueModel queue_model) {
    if (queue_model == QueueModel::Proportional) {
        for (auto& order : orders) {
            order.queue_estimate =
                size < untraded ? scale_up(std::min(order.queue_estimate, untraded), size, untraded)
                                : std::min(order.queue_estimate, size);
        }
    }
    market_size = size;
    untraded = size;
    available = consumed.units > 0 ? std::min(size, available) : size;
    consumed = Quantity{0};
}

Quantity Book::Level::available_ahead_of(Quantity queue_estimate) const {
    const Quantity ahead = std::max(queue_estimate - consumed, Quantity{0});
    return std::min(ahead, available);
}

void Book::Level::consume(Quantity quantity) {
    available = available - quantity;
    consumed = consumed + quantity;
}

bool Book::Level::empty() const {
    return market_size.units == 0 && orders.empty();
}

void Book::submit(OrderId order_id, const SubmitOrder& order, std::vector<Event>& events) {
    const bool is_buy = order.side == Side::Buy;
    FillWriter fills(order_id.tape_offset, order.symbol, fee_rates_, events);
    const Quantity remaining =
        is_buy ? match(order_id, order, asks_, fills) : match(order_id, order, bids_, fills);
    forget_filled(events);
    if (remaining.units == 0) {
        return;
    }
    if (order.time_in_force == TimeInForce::ImmediateOrCancel) {
        events.emplace_back(OrderExpired{order_id, order.symbol, remaining});
        return;
    }
    const Price price = order.price.value();
    resting_.emplace(order_id.tape_offset, RestingAt{order.side, price});
    auto& level = is_buy ? bids_[price] : asks_[price];
    level.orders.push_back({order_id, remaining, level.market_size});
}

void Book::cancel(const CancelOrder& cancel, std::vector<Event>& events) {
    const auto found = resting_.find(cancel.order_id.tape_offset);
    if (found == resting_.end()) {
        events.emplace_back(
            CancelRejected{cancel.order_id, cancel.symbol, RejectReason::OrderNotOpen});
        return;
    }
    const auto [side, price] = found->second;
    resting_.erase(found);
    const Quantity remaining = side == Side::Buy ? remove_order(bids_, price, cancel.order_id)
                                                 : remove_order(asks_, price, cancel.order_id);
    events.emplace_back(OrderCanceled{cancel.order_id, cancel.symbol, remaining});
}

void Book::apply(const BookSnapshot& snapshot, std::vector<Event>& events) {
    replace_market(bids_, Side::Buy, snapshot, queue_model_);
    replace_market(asks_, Side::Sell, snapshot, queue_model_);
    emit_top_change(snapshot.symbol, events);
}

void Book::apply(const BookUpdate& update, std::vector<Event>& events) {
    for (const auto& level : update.levels) {
        if (level.side == Side::Buy) {
            set_market_size(bids_, level.price, level.size, queue_model_);
        } else {
            set_market_size(asks_, level.price, level.size, queue_model_);
        }
    }
    emit_top_change(update.symbol, events);
}

void Book::emit_top_change(const std::string& symbol, std::vector<Event>& events) {
    const auto bid = best_market_level(bids_, Side::Buy);
    const auto ask = best_market_level(asks_, Side::Sell);
    if (bid == best_bid_ && ask == best_ask_) {
        return;
    }
    best_bid_ = bid;
    best_ask_ = ask;
    events.emplace_back(TopOfBookChanged{symbol, bid, ask});
}

void Book::apply(std::uint64_t tape_offset, const Trade& trade, std::vector<Event>& events) {
    FillWriter fills(tape_offset, trade.symbol, fee_rates_, events);
    fill_traded_through(bids_, Side::Buy, trade.price, fills);
    fill_traded_through(asks_, Side::Sell, trade.price, fills);
    if (trade.aggressor == Side::Sell) {
        fill_at_trade_price(bids_, Side::Buy, trade, fills);
    } else {
        fill_at_trade_price(asks_, Side::Sell, trade, fills);
    }
    forget_filled(events);
}

void Book::forget_filled(const std::vector<Event>& events) {
    for (const auto& event : events) {
        const auto* fill = std::get_if<OrderFilled>(&event);
        if (fill != nullptr && fill->remaining.units == 0) {
            resting_.erase(fill->order_id.tape_offset);
        }
    }
}

}  // namespace meridian::engine
