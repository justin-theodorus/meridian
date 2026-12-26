#include "engine/market_records.hpp"

#include <stdexcept>
#include <string>

#include "engine/field_reader.hpp"

namespace meridian::engine {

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
