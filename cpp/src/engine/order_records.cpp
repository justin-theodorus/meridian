#include "engine/order_records.hpp"

#include <cstddef>
#include <stdexcept>
#include <string>
#include <utility>

#include "engine/field_reader.hpp"

namespace meridian::engine {
namespace {

constexpr std::size_t kAccountIdSize = 16;
constexpr std::uint8_t kLimitCode = 1;
constexpr std::uint8_t kGoodTillCanceledCode = 1;

std::string read_symbol(FieldReader& fields) {
    return std::string(fields.read_text(fields.read<std::uint8_t>()));
}

}  // namespace

bool is_order_record(const tape::TapeRecordView& record) noexcept {
    const auto type = static_cast<OrderRecordType>(record.record_type);
    return type == OrderRecordType::Submit || type == OrderRecordType::Cancel;
}

Command decode_order_command(const tape::TapeRecordView& record) {
    FieldReader fields(record.offset, record.payload);
    switch (static_cast<OrderRecordType>(record.record_type)) {
        case OrderRecordType::Submit: {
            // Whose order it is matters to the service, not to matching.
            fields.read_text(kAccountIdSize);
            fields.read_text(fields.read<std::uint8_t>());  // Venue client order ID.
            auto symbol = read_symbol(fields);
            const Side side = fields.read_side();
            const auto type = fields.read<std::uint8_t>();
            const auto time_in_force = fields.read<std::uint8_t>();
            const Price price{fields.read<std::int64_t>()};
            const Quantity quantity{fields.read<std::int64_t>()};
            fields.finish();
            if (type != kLimitCode || time_in_force != kGoodTillCanceledCode) {
                throw std::runtime_error("The order at Tape offset " +
                                         std::to_string(record.offset) +
                                         " is not a limit GTC order");
            }
            return Command{record.offset, SubmitOrder{std::move(symbol), side, price, quantity}};
        }
        case OrderRecordType::Cancel: {
            auto symbol = read_symbol(fields);
            const OrderId order_id{fields.read<std::uint64_t>()};
            fields.finish();
            return Command{record.offset, CancelOrder{std::move(symbol), order_id}};
        }
    }
    throw std::logic_error("A market event is not an order command");
}

bool is_queue_model_record(const tape::TapeRecordView& record) noexcept {
    return record.record_type == kQueueModelRecordType;
}

QueueModel decode_queue_model(const tape::TapeRecordView& record) {
    FieldReader fields(record.offset, record.payload);
    const auto queue_model = fields.read_queue_model();
    fields.finish();
    return queue_model;
}

}  // namespace meridian::engine
