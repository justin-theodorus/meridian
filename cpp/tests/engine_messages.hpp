#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <vector>

#include "meridian/engine/engine.hpp"

// Short builders for the engine's commands and events.
namespace meridian::engine::testing {

inline const std::string kBtc = "BTCUSDT";
inline const std::string kEth = "ETHUSDT";

inline PriceLevel bid(std::int64_t price, std::int64_t size) {
    return {Side::Buy, Price{price}, Quantity{size}};
}

inline PriceLevel ask(std::int64_t price, std::int64_t size) {
    return {Side::Sell, Price{price}, Quantity{size}};
}

inline Command submit(std::uint64_t offset, Side side, std::int64_t price, std::int64_t quantity,
                      const std::string& symbol = kBtc) {
    return {offset, SubmitOrder{symbol, side, Price{price}, Quantity{quantity}}};
}

inline Command ioc(std::uint64_t offset, Side side, std::int64_t price, std::int64_t quantity) {
    return {offset, SubmitOrder{kBtc, side, Price{price}, Quantity{quantity},
                                TimeInForce::ImmediateOrCancel}};
}

inline Command market(std::uint64_t offset, Side side, std::int64_t quantity) {
    return {offset, SubmitOrder{kBtc, side, std::nullopt, Quantity{quantity},
                                TimeInForce::ImmediateOrCancel}};
}

inline Command cancel(std::uint64_t offset, std::uint64_t order, const std::string& symbol = kBtc) {
    return {offset, CancelOrder{symbol, OrderId{order}}};
}

inline Event canceled(std::uint64_t order, std::int64_t remaining,
                      const std::string& symbol = kBtc) {
    return OrderCanceled{OrderId{order}, symbol, Quantity{remaining}};
}

inline Event cancel_rejected(std::uint64_t order, const std::string& symbol = kBtc) {
    return CancelRejected{OrderId{order}, symbol, RejectReason::OrderNotOpen};
}

inline Event accepted(std::uint64_t order, Side side, std::int64_t price, std::int64_t quantity,
                      const std::string& symbol = kBtc,
                      QueueModel queue_model = QueueModel::Proportional) {
    return OrderAccepted{OrderId{order}, symbol, side, Price{price}, Quantity{quantity},
                         TimeInForce::GoodTillCanceled, queue_model};
}

// A market order has no price.
inline Event accepted_ioc(std::uint64_t order, Side side, std::optional<std::int64_t> price,
                          std::int64_t quantity) {
    return OrderAccepted{OrderId{order},
                         kBtc,
                         side,
                         price ? std::optional(Price{*price}) : std::nullopt,
                         Quantity{quantity},
                         TimeInForce::ImmediateOrCancel,
                         QueueModel::Proportional};
}

inline Event expired(std::uint64_t order, std::int64_t remaining) {
    return OrderExpired{OrderId{order}, kBtc, Quantity{remaining}};
}

inline Event rejected(std::uint64_t order, RejectReason reason) {
    return OrderRejected{OrderId{order}, kBtc, reason};
}

struct Fill {
    std::int64_t price;
    std::int64_t quantity;
    std::int64_t remaining;
};

inline Event filled(FillId id, std::uint64_t order, Side side, Fill fill,
                    const std::string& symbol = kBtc) {
    return OrderFilled{id,
                       OrderId{order},
                       symbol,
                       side,
                       Price{fill.price},
                       Quantity{fill.quantity},
                       Quantity{fill.remaining}};
}

inline Event top_of_book(std::optional<PriceLevel> best_bid, std::optional<PriceLevel> best_ask,
                         const std::string& symbol = kBtc) {
    return TopOfBookChanged{symbol, best_bid, best_ask};
}

inline std::vector<Event> process(Engine& engine, const Command& command) {
    const auto events = engine.process(command);
    return {events.begin(), events.end()};
}

inline std::vector<Event> process_all(Engine& engine, const std::vector<Command>& commands) {
    std::vector<Event> all;
    for (const auto& command : commands) {
        const auto events = engine.process(command);
        all.insert(all.end(), events.begin(), events.end());
    }
    return all;
}

}  // namespace meridian::engine::testing
