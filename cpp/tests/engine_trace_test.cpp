// The C++ half of the parity check with the Python bindings. The test runs random commands through
// the engine and expects the committed trace, tests/engine_trace.txt, which
// tests/test_engine_bindings.py replays from Python.
//
// Each command's line is followed by one line per event it caused. Fields are in declaration order
// and a book level is SIDE:price:size; a top-of-book change has price:size or none per side. The last line is the output hash. After a deliberate engine
// change, write a new trace with
//   MERIDIAN_UPDATE_TRACE=1 uv run ctest --preset dev -R EngineTrace

#include <gtest/gtest.h>

#include <cstdint>
#include <cstdlib>
#include <fstream>
#include <iomanip>
#include <limits>
#include <optional>
#include <ostream>
#include <random>
#include <sstream>
#include <string>
#include <variant>
#include <vector>

#include "meridian/engine/engine.hpp"

namespace {

using namespace meridian::engine;

constexpr std::uint32_t kSeed = 15;
constexpr std::uint64_t kCommandCount = 600;

// Crowds a few prices on two symbols so that matches, partial fills and queues are all common, and
// ends on the largest values each field can hold.
std::vector<Command> trace_commands() {
    std::mt19937 random(kSeed);
    const auto pick = [&random](std::uint32_t choices) {
        return static_cast<std::int64_t>(random() % choices);
    };
    const auto pick_side = [&pick] { return pick(2) == 0 ? Side::Buy : Side::Sell; };
    // Buy levels sit below sell levels, so that Market liquidity never crosses itself.
    const auto pick_levels = [&](std::int64_t count) {
        std::vector<PriceLevel> levels;
        for (std::int64_t i = 0; i < count; ++i) {
            const auto side = pick_side();
            const Price price{(side == Side::Buy ? 100 : 105) + pick(5)};
            levels.push_back({side, price, Quantity{pick(30)}});
        }
        return levels;
    };

    std::vector<Command> commands;
    std::vector<CancelOrder> submits;
    std::uint64_t offset = 0;
    for (std::uint64_t i = 0; i < kCommandCount; ++i) {
        offset += 1 + static_cast<std::uint64_t>(pick(3));
        const std::string symbol = pick(2) == 0 ? "BTCUSDT" : "ETHUSDT";
        const auto kind = pick(20);
        if (kind == 0) {
            commands.push_back({offset, BookSnapshot{symbol, pick_levels(6)}});
        } else if (kind < 6) {
            commands.push_back({offset, BookUpdate{symbol, pick_levels(pick(4))}});
        } else {
            const auto side = pick_side();
            const Price price{100 + pick(10)};
            const Quantity quantity{1 + pick(20)};
            if (kind == 11 && !submits.empty()) {
                // Mostly the newest submit, which is the likeliest to be open still.
                const auto age = static_cast<std::size_t>(pick(3)) % submits.size();
                const auto& target = submits[submits.size() - 1 - age];
                commands.push_back({offset, CancelOrder{target.symbol, target.order_id}});
            } else if (kind < 11) {
                commands.push_back({offset, Trade{symbol, side, price, quantity}});
            } else {
                commands.push_back({offset, SubmitOrder{symbol, side, price, quantity}});
                submits.push_back({symbol, OrderId{offset}});
            }
        }
    }

    constexpr auto kLastOffset = std::numeric_limits<std::uint64_t>::max();
    constexpr Price kHighestPrice{std::numeric_limits<std::int64_t>::max()};
    constexpr Quantity kLargest{std::numeric_limits<std::int64_t>::max()};
    commands.push_back(
        {kLastOffset - 1, SubmitOrder{"LARGEST", Side::Sell, kHighestPrice, kLargest}});
    commands.push_back({kLastOffset, SubmitOrder{"LARGEST", Side::Buy, kHighestPrice, kLargest}});
    return commands;
}

const char* name(Side side) {
    return side == Side::Buy ? "BUY" : "SELL";
}

const char* name(QueueModel queue_model) {
    return queue_model == QueueModel::Proportional ? "PROPORTIONAL" : "PESSIMISTIC";
}

class TraceWriter {
public:
    TraceWriter(std::ostream& stream, std::uint64_t offset)
        : out_(stream), command_offset_(offset) {}

    void operator()(const SubmitOrder& order) const {
        out_ << "submit " << command_offset_ << ' ' << order.symbol << ' ' << name(order.side)
             << ' ' << order.price.units << ' ' << order.quantity.units << '\n';
    }

    void operator()(const BookSnapshot& snapshot) const {
        out_ << "snapshot " << command_offset_ << ' ' << snapshot.symbol;
        write_levels(snapshot.levels);
    }

    void operator()(const BookUpdate& update) const {
        out_ << "update " << command_offset_ << ' ' << update.symbol;
        write_levels(update.levels);
    }

    void operator()(const Trade& trade) const {
        out_ << "trade " << command_offset_ << ' ' << trade.symbol << ' ' << name(trade.aggressor)
            << ' ' << trade.price.units << ' ' << trade.size.units << '\n';
    }

    void operator()(const CancelOrder& cancel) const {
        out_ << "cancel " << command_offset_ << ' ' << cancel.symbol << ' '
             << cancel.order_id.tape_offset << '\n';
    }

    void operator()(const OrderCanceled& event) const {
        out_ << "canceled " << event.order_id.tape_offset << ' ' << event.symbol << ' '
             << event.remaining.units << '\n';
    }

    void operator()(const CancelRejected& event) const {
        out_ << "cancel_rejected " << event.order_id.tape_offset << ' ' << event.symbol << '\n';
    }

    void operator()(const OrderAccepted& event) const {
        out_ << "accepted " << event.order_id.tape_offset << ' ' << event.symbol << ' '
            << name(event.side) << ' ' << event.price.units << ' ' << event.quantity.units << ' '
             << name(event.queue_model) << '\n';
    }

    void operator()(const OrderFilled& event) const {
        out_ << "filled " << event.fill_id.tape_offset << ' ' << event.fill_id.index << ' '
            << event.order_id.tape_offset << ' ' << event.symbol << ' ' << name(event.side) << ' '
            << event.price.units << ' ' << event.quantity.units << ' ' << event.remaining.units
            << '\n';
    }

    void operator()(const TopOfBookChanged& event) const {
        out_ << "top " << event.symbol;
        write_best(event.bid);
        write_best(event.ask);
        out_ << '\n';
    }

private:
    void write_best(const std::optional<PriceLevel>& level) const {
        if (level) {
            out_ << ' ' << level->price.units << ':' << level->size.units;
        } else {
            out_ << " none";
        }
    }

    void write_levels(const std::vector<PriceLevel>& levels) const {
        for (const auto& level : levels) {
            out_ << ' ' << name(level.side) << ':' << level.price.units << ':' << level.size.units;
        }
        out_ << '\n';
    }

    std::ostream& out_;
    std::uint64_t command_offset_;
};

std::string trace() {
    std::ostringstream out;
    Engine engine;
    for (const auto& command : trace_commands()) {
        const TraceWriter writer(out, command.tape_offset);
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
