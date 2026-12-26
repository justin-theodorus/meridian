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
    Engine();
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
    //
    // A cancel emits a canceled event, or a rejection when the order is not open.
    //
    // A resting order starts with a Queue estimate of the Market liquidity at its price. A market
    // event moves it and can fill the order, always at the order's own price:
    // - A trade at the price that took the order's side lowers the estimate, and only what the
    //   trade has left beyond it fills the order. Orders at one price share that, oldest first.
    // - A trade at a worse price for the order went through it and fills it in full.
    // - A snapshot or update that shrinks the level by more than the trades since the last one
    //   shrinks the estimate in proportion (the proportional Queue model). It never fills an order.
    //   A trade must come before the update that shows it, or its size counts twice.
    //
    // A snapshot or update that moves the best bid or ask emits one top-of-book change.
    //
    // Participant orders never change Market liquidity, so until Consumed liquidity is modeled two
    // orders in a row can fill against the same recorded size.
    //
    // Throws std::invalid_argument, leaving the engine unchanged, when the Tape offset does not
    // increase (fill IDs would repeat), a price, order quantity or trade size is not positive, or a
    // level's size is negative.
    std::span<const Event> process(const Command& command);

    // Hash of every event emitted so far, in order. Equal on every platform.
    [[nodiscard]] std::uint64_t output_hash() const noexcept;

private:
    struct State;
    std::unique_ptr<State> state_;
};

}  // namespace meridian::engine
