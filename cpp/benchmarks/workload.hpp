#pragma once

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <set>
#include <string>
#include <vector>

#include "meridian/engine/messages.hpp"

namespace meridian::benchmarks {

inline const std::set<std::string> kSymbols{"BTCUSDT", "ETHUSDT"};

// Commands held in memory, so that neither disk nor decoding is measured.
struct Workload {
    std::vector<engine::Command> commands;
    // What one thread gets from them. Every queue must reproduce it.
    std::uint64_t output_hash;
};

// The Tape's first market events, at most max_records of them. Throws what TapeReplay and Engine
// throw, and std::runtime_error when the Tape has none.
[[nodiscard]] Workload market_workload(const std::filesystem::path& tape, std::size_t max_records);

// The market events with a Participant order after every kCommandsPerOrder of them. The Tape holds
// no orders, and without any the engine has nothing to match. Throws std::runtime_error when there
// are too few market events for a single order.
inline constexpr std::size_t kCommandsPerOrder = 10;
[[nodiscard]] Workload with_orders(const Workload& market);

}  // namespace meridian::benchmarks
