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
    // An accepted event comes first. Each match then emits the incoming order's fill followed by
    // the resting order's, both at the resting price.
    //
    // Throws std::invalid_argument, leaving the engine unchanged, when the Tape offset does not
    // increase (fill IDs would repeat) or the price or quantity is not positive.
    std::span<const Event> process(const Command& command);

    // Hash of every event emitted so far, in order. Equal on every platform.
    [[nodiscard]] std::uint64_t output_hash() const noexcept;

private:
    struct State;
    std::unique_ptr<State> state_;
};

}  // namespace meridian::engine
