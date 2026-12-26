#pragma once

#include <compare>
#include <cstdint>
#include <optional>
#include <string>
#include <variant>
#include <vector>

namespace meridian::engine {

// Prices and quantities are fixed-point integers in units of 1e-8, the finest step Binance quotes,
// so matching never rounds.
struct Price {
    std::int64_t units;
    friend auto operator<=>(const Price&, const Price&) = default;
};

struct Quantity {
    std::int64_t units;
    friend auto operator<=>(const Quantity&, const Quantity&) = default;
};

enum class Side : std::uint8_t { Buy, Sell };

// How a price level that shrinks without a trade moves the Queue estimates there (ADR 0009).
enum class QueueModel : std::uint8_t {
    // The cancels came from ahead of and behind each order in proportion to the size there.
    Proportional,
    // The cancels all came from behind, so only trades move an estimate.
    Pessimistic,
};

// A Participant order is identified by the Tape offset of the command that submitted it.
struct OrderId {
    std::uint64_t tape_offset;
    friend auto operator<=>(const OrderId&, const OrderId&) = default;
};

// Stable across replays, so a fill re-emitted during recovery carries the ID it had before.
struct FillId {
    std::uint64_t tape_offset;
    // Position among the fills the same command caused.
    std::uint32_t index;
    friend auto operator<=>(const FillId&, const FillId&) = default;
};

// A limit order that rests until filled (GTC).
struct SubmitOrder {
    std::string symbol;
    Side side;
    Price price;
    Quantity quantity;
};

// Takes what is left of a resting order out of the book.
struct CancelOrder {
    std::string symbol;
    OrderId order_id;
};

// Market liquidity at one price.
struct PriceLevel {
    Side side;
    Price price;
    // The absolute size resting there; zero removes the level.
    Quantity size;
    friend bool operator==(const PriceLevel&, const PriceLevel&) = default;
};

// The whole of a symbol's Market liquidity, replacing whatever was known before.
struct BookSnapshot {
    std::string symbol;
    std::vector<PriceLevel> levels;
};

// The levels of a symbol's Market liquidity that changed.
struct BookUpdate {
    std::string symbol;
    std::vector<PriceLevel> levels;
};

// A trade the Venue reported. It moves Queue estimates; the size it took leaves Market liquidity
// with the next update of that price.
struct Trade {
    std::string symbol;
    Side aggressor;
    Price price;
    Quantity size;
};

// Every command needs its own, increasing Tape offset. A caller that mixes a recorded Tape with
// orders that are not on it, as a Backtest does, numbers the merged stream itself.
struct Command {
    std::uint64_t tape_offset;
    std::variant<SubmitOrder, BookSnapshot, BookUpdate, Trade, CancelOrder> action;
};

struct OrderAccepted {
    OrderId order_id;
    std::string symbol;
    Side side;
    Price price;
    Quantity quantity;
    // The run's, which decides when Market liquidity fills the order.
    QueueModel queue_model;
    friend bool operator==(const OrderAccepted&, const OrderAccepted&) = default;
};

// One order's side of a match. A match between two Participant orders emits one per order, each
// with its own ID, because the two may belong to different Accounts. A match against Market
// liquidity emits only the Participant order's.
struct OrderFilled {
    FillId fill_id;
    OrderId order_id;
    std::string symbol;
    Side side;
    Price price;
    Quantity quantity;
    // What the order still has open after this fill; zero once it is complete.
    Quantity remaining;
    friend bool operator==(const OrderFilled&, const OrderFilled&) = default;
};

// The best bid or ask of a symbol's Market liquidity changed its price or size. Participant orders
// are not part of it. A side without Market liquidity is nullopt.
struct TopOfBookChanged {
    std::string symbol;
    std::optional<PriceLevel> bid;
    std::optional<PriceLevel> ask;
    friend bool operator==(const TopOfBookChanged&, const TopOfBookChanged&) = default;
};

struct OrderCanceled {
    OrderId order_id;
    std::string symbol;
    // What was still open.
    Quantity remaining;
    friend bool operator==(const OrderCanceled&, const OrderCanceled&) = default;
};

// The order to cancel is not open: it filled first, was canceled before or never existed.
struct CancelRejected {
    OrderId order_id;
    std::string symbol;
    friend bool operator==(const CancelRejected&, const CancelRejected&) = default;
};

using Event =
    std::variant<OrderAccepted, OrderFilled, TopOfBookChanged, OrderCanceled, CancelRejected>;

}  // namespace meridian::engine
