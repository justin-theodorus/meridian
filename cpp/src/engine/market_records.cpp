#include "engine/market_records.hpp"

#include <stdexcept>
#include <string>
#include <vector>

#include "little_endian.hpp"

namespace meridian::engine {
namespace {

constexpr std::size_t kLevelSize = sizeof(std::uint8_t) + 2 * sizeof(std::int64_t);
constexpr std::uint8_t kBuyCode = 1;
constexpr std::uint8_t kSellCode = 2;

// Reads a payload's fields in order.
class FieldReader {
public:
    FieldReader(std::uint64_t tape_offset, std::span<const std::byte> bytes)
        : tape_offset_(tape_offset), bytes_(bytes) {}

    template <typename T>
    T read() {
        return read_le<T>(take(sizeof(T)), 0);
    }

    template <typename T>
    void skip() {
        take(sizeof(T));
    }

    std::string_view read_text(std::size_t size) {
        const auto text = take(size);
        return {reinterpret_cast<const char*>(text.data()), text.size()};
    }

    Side read_side() {
        const auto code = read<std::uint8_t>();
        if (code != kBuyCode && code != kSellCode) {
            fail("has an unknown side");
        }
        return code == kBuyCode ? Side::Buy : Side::Sell;
    }

    std::vector<PriceLevel> read_levels() {
        const std::size_t count = read<std::uint32_t>();
        // Checked before reserving, so a wrong count never triggers a huge allocation.
        if (bytes_.size() != count * kLevelSize) {
            fail("does not hold the number of levels it says");
        }
        std::vector<PriceLevel> levels;
        levels.reserve(count);
        for (std::size_t i = 0; i < count; ++i) {
            const Side side = read_side();
            const Price price{read<std::int64_t>()};
            const Quantity size{read<std::int64_t>()};
            levels.push_back({side, price, size});
        }
        return levels;
    }

    [[nodiscard]] std::span<const std::byte> rest() const noexcept { return bytes_; }

    void finish() const {
        if (!bytes_.empty()) {
            fail("is longer than its layout");
        }
    }

private:
    std::span<const std::byte> take(std::size_t size) {
        if (bytes_.size() < size) {
            fail("is shorter than its layout");
        }
        const auto taken = bytes_.first(size);
        bytes_ = bytes_.subspan(size);
        return taken;
    }

    [[noreturn]] void fail(const std::string& problem) const {
        throw tape::TapeCorruptError("The market record at Tape offset " +
                                     std::to_string(tape_offset_) + " " + problem);
    }

    std::uint64_t tape_offset_;
    std::span<const std::byte> bytes_;
};

}  // namespace

std::optional<MarketRecordView> view_market_record(const tape::TapeRecordView& record) {
    const auto type = static_cast<MarketRecordType>(record.record_type);
    switch (type) {
        case MarketRecordType::BinanceRawMessage:
        case MarketRecordType::BinanceRawSnapshot:
            return std::nullopt;
        case MarketRecordType::BookSnapshot:
        case MarketRecordType::BookUpdate:
        case MarketRecordType::Trade:
        case MarketRecordType::Gap: {
            FieldReader fields(record.offset, record.payload);
            fields.skip<std::int64_t>();  // Receive timestamp.
            const auto symbol = fields.read_text(fields.read<std::uint8_t>());
            return MarketRecordView{record.offset, type, symbol, fields.rest()};
        }
    }
    throw std::runtime_error("Cannot replay record type " + std::to_string(record.record_type) +
                             " at Tape offset " + std::to_string(record.offset));
}

std::optional<Command> decode_command(const MarketRecordView& record) {
    FieldReader fields(record.tape_offset, record.body);
    const std::string symbol(record.symbol);
    switch (record.type) {
        case MarketRecordType::BookSnapshot:
            fields.skip<std::uint64_t>();  // Venue sequence.
            return Command{record.tape_offset, BookSnapshot{symbol, fields.read_levels()}};
        case MarketRecordType::BookUpdate:
            fields.skip<std::int64_t>();   // Exchange timestamp.
            fields.skip<std::uint64_t>();  // First Venue sequence.
            fields.skip<std::uint64_t>();  // Last Venue sequence.
            return Command{record.tape_offset, BookUpdate{symbol, fields.read_levels()}};
        case MarketRecordType::Trade: {
            fields.skip<std::int64_t>();   // Exchange timestamp.
            fields.skip<std::uint64_t>();  // Venue sequence.
            const Side aggressor = fields.read_side();
            const Price price{fields.read<std::int64_t>()};
            const Quantity size{fields.read<std::int64_t>()};
            fields.finish();
            return Command{record.tape_offset, Trade{symbol, aggressor, price, size}};
        }
        case MarketRecordType::Gap:
            fields.skip<std::uint64_t>();  // First Venue sequence.
            fields.skip<std::uint64_t>();  // Last Venue sequence.
            fields.finish();
            return std::nullopt;
        case MarketRecordType::BinanceRawMessage:
        case MarketRecordType::BinanceRawSnapshot:
            break;
    }
    throw std::logic_error("A raw Venue message is not a market event");
}

}  // namespace meridian::engine
