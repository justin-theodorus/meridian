#pragma once

#include <cstdint>
#include <memory>
#include <span>

#include "meridian/engine/messages.hpp"

namespace meridian::engine {

// The Simulator's matching core: commands in, events out, with one book per symbol.
//
// Deterministic: the same commands always produce the same events and output hash.
class Engine {
public:
    // Both hold for the engine's whole life. Every accepted event names the Queue model, and every
    // fill has its fee. Throws std::invalid_argument for a fee rate below 0 or above 1.
    explicit Engine(QueueModel queue_model = QueueModel::Proportional, FeeRates fee_rates = {});
    Engine(Engine&&) noexcept;
    Engine& operator=(Engine&&) noexcept;
    Engine(const Engine&) = delete;
    Engine& operator=(const Engine&) = delete;
    ~Engine();

    // Applies one command and returns the events it caused, borrowed until the next call.
    //
    // A submit emits an accepted event first. The order then matches the other side best price
    // first and, at one price, in queue order: the Market liquidity ahead of a resting Participant
    // order is taken before that order. Each match emits the incoming order's fill, followed by the
    // resting order's when it was a Participant order, both at the resting price.
    // A limit order stops at its price, a market order only at the end of the book. What is left
    // rests when the order is GTC and emits an expired event when it is IOC.
    //
    // Each fill is charged price times quantity times its rate in the Quote asset, rounded up to a
    // whole unit and capped at the largest Amount. The incoming order pays the taker rate, a
    // resting one the maker rate.
    //
    // A cancel emits a canceled event.
    //
    // An invalid submit, and a cancel of an order that is not open, emit only a rejection that
    // names the reason, and leave the book as it was.
    //
    // A resting order starts with a Queue estimate of the Market liquidity at its price. A market
    // event moves it and can fill the order, always at the order's own price:
    // - A trade at the price that took the order's side lowers the estimate, and only what the
    //   trade has left beyond it fills the order. Orders at one price share that, oldest first.
    // - A trade at a worse price for the order went through it and fills it in full.
    // - A snapshot or update that shrinks the level by more than the trades since the last one
    //   shrinks the estimate in proportion under the proportional Queue model, and leaves it alone
    //   under the pessimistic one. It never fills an order. Under the proportional model a trade
    //   must come before the update that shows it, or its size counts twice.
    //
    // A snapshot or update that moves the best bid or ask emits one top-of-book change.
    //
    // Participant orders never change Market liquidity: Queue estimates and the top of book go by
    // the size the Tape shows. What an incoming order takes is Consumed liquidity, held back from
    // later orders until the next snapshot or update of that level. That one leaves the smaller of
    // its size and what was left, and the one after it counts in full again.
    //
    // Throws std::invalid_argument, leaving the engine unchanged, when the Tape offset does not
    // increase (fill IDs would repeat), or a market event has a price or trade size that is not
    // positive or a negative level size.
    std::span<const Event> process(const Command& command);

    [[nodiscard]] QueueModel queue_model() const noexcept;

    // Hash of every event emitted so far, in order. Equal on every platform.
    [[nodiscard]] std::uint64_t output_hash() const noexcept;

private:
    struct State;
    std::unique_ptr<State> state_;
};

}  // namespace meridian::engine
