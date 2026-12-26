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

// An amount of a symbol's Quote asset in units of 1e-8.
struct Amount {
    std::int64_t units;
    friend auto operator<=>(const Amount&, const Amount&) = default;
};

enum class Side : std::uint8_t { Buy, Sell };

// What happens to the part of an order that cannot fill on arrival.
enum class TimeInForce : std::uint8_t {
    // It rests until it fills or is canceled (GTC).
    GoodTillCanceled,
    // It expires (IOC).
    ImmediateOrCancel,
};

// How a price level that shrinks without a trade moves the Queue estimates there (ADR 0009).
enum class QueueModel : std::uint8_t {
    // The cancels came from ahead of and behind each order in proportion to the size there.
    Proportional,
    // The cancels all came from behind, so only trades move an estimate.
    Pessimistic,
};

// What a fill costs, as a share of its value in units of 1e-8: 100'000 is 0.1 percent.
struct FeeRates {
    // For an order that was resting when it filled.
    std::int64_t maker = 0;
    // For an order that filled on arrival.
    std::int64_t taker = 0;
    friend bool operator==(const FeeRates&, const FeeRates&) = default;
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

struct SubmitOrder {
    std::string symbol;
    Side side;
    // The worst price to fill at; nullopt is a market order, which takes any and must be IOC.
    std::optional<Price> price;
    Quantity quantity;
    TimeInForce time_in_force = TimeInForce::GoodTillCanceled;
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
    // nullopt for a market order.
    std::optional<Price> price;
    Quantity quantity;
    TimeInForce time_in_force;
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
    // Charged on top of the price, at the run's rate for this side of the match.
    Amount fee{};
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

// Someone asked for this. An IOC order's remainder expires instead.
struct OrderCanceled {
    OrderId order_id;
    std::string symbol;
    // What was still open.
    Quantity remaining;
    friend bool operator==(const OrderCanceled&, const OrderCanceled&) = default;
};

// What an IOC order could not fill on arrival ended. It never rested.
struct OrderExpired {
    OrderId order_id;
    std::string symbol;
    // Never zero: an order that filled does not expire.
    Quantity remaining;
    friend bool operator==(const OrderExpired&, const OrderExpired&) = default;
};

enum class RejectReason : std::uint8_t {
    PriceNotPositive,
    QuantityNotPositive,
    // A market order has no price to rest at.
    MarketOrderMustBeIoc,
    // The order to cancel finished before or never existed.
    OrderNotOpen,
};

// An invalid submit. Nothing else happened, and the ID names no order.
struct OrderRejected {
    OrderId order_id;
    std::string symbol;
    RejectReason reason;
    friend bool operator==(const OrderRejected&, const OrderRejected&) = default;
};

struct CancelRejected {
    // The order it was to cancel.
    OrderId order_id;
    std::string symbol;
    RejectReason reason;
    friend bool operator==(const CancelRejected&, const CancelRejected&) = default;
};

using Event = std::variant<OrderAccepted, OrderFilled, TopOfBookChanged, OrderCanceled,
                           CancelRejected, OrderExpired, OrderRejected>;

}  // namespace meridian::engine
