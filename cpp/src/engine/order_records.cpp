#include "engine/order_records.hpp"

#include <cstddef>
#include <optional>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>

#include "engine/field_reader.hpp"

namespace meridian::engine {
namespace {

constexpr std::size_t kAccountIdSize = 16;

std::string_view read_symbol(FieldReader& fields) {
    return fields.read_text(fields.read<std::uint8_t>());
}

// Whose order it is matters to the service, not to matching.
void skip_owner(FieldReader& fields) {
    fields.read_text(kAccountIdSize);
    fields.read_text(fields.read<std::uint8_t>());  // Venue client order ID.
}

}  // namespace

bool is_order_record(const tape::TapeRecordView& record) noexcept {
    const auto type = static_cast<OrderRecordType>(record.record_type);
    return type == OrderRecordType::Submit || type == OrderRecordType::Cancel;
}

std::string_view view_order_symbol(const tape::TapeRecordView& record) {
    FieldReader fields(record.offset, record.payload);
    if (static_cast<OrderRecordType>(record.record_type) == OrderRecordType::Submit) {
        skip_owner(fields);
    }
    return read_symbol(fields);
}

Command decode_order_command(const tape::TapeRecordView& record) {
    FieldReader fields(record.offset, record.payload);
    switch (static_cast<OrderRecordType>(record.record_type)) {
        case OrderRecordType::Submit: {
            skip_owner(fields);
            std::string symbol(read_symbol(fields));
            const Side side = fields.read_side();
            const bool is_market = fields.read_is_market_order();
            const auto time_in_force = fields.read_time_in_force();
            const Price price{fields.read<std::int64_t>()};
            const Quantity quantity{fields.read<std::int64_t>()};
            fields.finish();
            return Command{record.offset,
                           SubmitOrder{std::move(symbol), side,
                                       is_market ? std::nullopt : std::optional(price), quantity,
                                       time_in_force}};
        }
        case OrderRecordType::Cancel: {
            std::string symbol(read_symbol(fields));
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
