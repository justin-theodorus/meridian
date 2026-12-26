// The C++ half of the parity check with the Python bindings. The test runs random commands through
// the engine and expects the committed trace, tests/engine_trace.txt, which
// tests/test_engine_bindings.py replays from Python.
//
// Each line is a command followed by the events it caused, fields in declaration order; the last
// line is the output hash. After a deliberate engine change, write a new trace with
//   MERIDIAN_UPDATE_TRACE=1 uv run ctest --preset dev -R EngineTrace

#include <gtest/gtest.h>

#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <random>
#include <sstream>
#include <string>
#include <variant>
#include <vector>

#include "meridian/engine/engine.hpp"

namespace {

using namespace meridian::engine;

constexpr std::uint32_t kSeed = 15;
constexpr std::uint64_t kCommandCount = 400;

// Crowds a few prices on two symbols so that matches, partial fills and queues are all common.
std::vector<Command> random_commands() {
    std::mt19937 random(kSeed);
    const auto pick = [&random](std::uint32_t choices) {
        return static_cast<std::int64_t>(random() % choices);
    };
    std::vector<Command> commands;
    std::uint64_t offset = 0;
    for (std::uint64_t count = 0; count < kCommandCount; ++count) {
        offset += 1 + static_cast<std::uint64_t>(pick(3));
        const std::string symbol = pick(2) == 0 ? "BTCUSDT" : "ETHUSDT";
        const auto side = pick(2) == 0 ? Side::Buy : Side::Sell;
        const Price price{100 + pick(10)};
        const Quantity quantity{1 + pick(20)};
        commands.push_back({offset, SubmitOrder{symbol, side, price, quantity}});
    }
    return commands;
}

const char* name(Side side) {
    return side == Side::Buy ? "BUY" : "SELL";
}

struct TraceWriter {
    std::ostream& out;
    std::uint64_t command_offset;

    void operator()(const SubmitOrder& order) const {
        out << "submit " << command_offset << ' ' << order.symbol << ' ' << name(order.side) << ' '
            << order.price.units << ' ' << order.quantity.units << '\n';
    }

    void operator()(const OrderAccepted& event) const {
        out << "accepted " << event.order_id.tape_offset << ' ' << event.symbol << ' '
            << name(event.side) << ' ' << event.price.units << ' ' << event.quantity.units << '\n';
    }

    void operator()(const OrderFilled& event) const {
        out << "filled " << event.fill_id.tape_offset << ' ' << event.fill_id.index << ' '
            << event.order_id.tape_offset << ' ' << event.symbol << ' ' << name(event.side) << ' '
            << event.price.units << ' ' << event.quantity.units << ' ' << event.remaining.units
            << '\n';
    }
};

std::string trace() {
    std::ostringstream out;
    Engine engine;
    for (const auto& command : random_commands()) {
        const TraceWriter writer{out, command.tape_offset};
        std::visit(writer, command.action);
        for (const auto& event : engine.process(command)) {
            std::visit(writer, event);
        }
    }
    out << "hash " << std::hex << std::setw(16) << std::setfill('0') << engine.output_hash()
        << '\n';
    return out.str();
}

TEST(EngineTrace, MatchesTheTraceThePythonTestsReplay) {
    const auto actual = trace();
    if (std::getenv("MERIDIAN_UPDATE_TRACE") != nullptr) {
        std::ofstream file(MERIDIAN_ENGINE_TRACE, std::ios::binary);
        file << actual;
        ASSERT_TRUE(file.flush());
    }

    std::ifstream file(MERIDIAN_ENGINE_TRACE, std::ios::binary);
    ASSERT_TRUE(file) << "Cannot read " << MERIDIAN_ENGINE_TRACE;
    std::ostringstream expected;
    expected << file.rdbuf();

    EXPECT_EQ(actual, expected.str());
}

}  // namespace
