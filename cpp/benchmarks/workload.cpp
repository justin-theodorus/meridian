#include "workload.hpp"

#include <map>
#include <optional>
#include <stdexcept>
#include <utility>
#include <variant>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/replay.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::benchmarks {
namespace {

Workload checked_workload(std::vector<engine::Command> commands) {
    engine::Engine engine;
    for (const auto& command : commands) {
        engine.process(command);
    }
    return {std::move(commands), engine.output_hash()};
}

}  // namespace

Workload market_workload(const std::filesystem::path& tape, std::size_t max_records) {
    engine::TapeReplay replay(tape, kSymbols);
    std::vector<engine::Command> commands;
    while (commands.size() < max_records) {
        auto step = replay.next();
        if (!step) {
            break;
        }
        commands.push_back(std::move(step->command));
    }
    if (commands.empty()) {
        throw std::runtime_error("No market events on the Tape at " + tape.string());
    }
    return checked_workload(std::move(commands));
}

// Orders repeat the last trade's price and size on alternating sides, so some match on arrival and
// the rest wait for later trades.
Workload with_orders(const Workload& market) {
    std::vector<engine::Command> merged;
    merged.reserve(market.commands.size() + market.commands.size() / kCommandsPerOrder);
    std::optional<engine::Trade> last_trade;
    std::map<std::string, engine::Side> next_sides;
    std::size_t since_order = 0;
    for (const auto& command : market.commands) {
        merged.push_back({merged.size(), command.action});
        if (const auto* trade = std::get_if<engine::Trade>(&command.action)) {
            last_trade = *trade;
        }
        if (++since_order < kCommandsPerOrder || !last_trade) {
            continue;
        }
        since_order = 0;
        auto& side = next_sides.try_emplace(last_trade->symbol, engine::Side::Buy).first->second;
        merged.push_back({merged.size(), engine::SubmitOrder{last_trade->symbol, side,
                                                             last_trade->price, last_trade->size}});
        side = side == engine::Side::Buy ? engine::Side::Sell : engine::Side::Buy;
    }
    if (merged.size() == market.commands.size()) {
        throw std::runtime_error("Too few records, or none with a trade, to add orders to");
    }
    return checked_workload(std::move(merged));
}

LiveWorkload live_workload(const std::filesystem::path& tape, const Workload& market,
                           const std::set<std::string>& symbols) {
    LiveWorkload live;
    std::map<std::string, engine::Engine> engines;
    auto reader = tape::TapeReader::from_start(tape);
    for (const auto& command : market.commands) {
        const auto& symbol = std::visit(
            [](const auto& action) -> const std::string& { return action.symbol; }, command.action);
        if (!symbols.contains(symbol)) {
            continue;
        }
        auto record = reader.next();
        while (record && record->offset < command.tape_offset) {
            record = reader.next();
        }
        if (!record) {
            throw std::runtime_error("The Tape became shorter during the run");
        }
        live.records.push_back(
            {record->offset, record->timestamp_ns, record->record_type,
             {reinterpret_cast<const char*>(record->payload.data()), record->payload.size()}});
        engines[symbol].process(command);
    }
    for (const auto& [symbol, engine] : engines) {
        live.output_hashes.emplace(symbol, engine.output_hash());
    }
    return live;
}

}  // namespace meridian::benchmarks
