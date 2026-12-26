#include "engine/output_hash.hpp"

#include <concepts>
#include <optional>
#include <string_view>
#include <variant>

namespace meridian::engine {
namespace {

// Changing a tag changes the output hash of every recorded run.
constexpr std::uint8_t kAcceptedTag = 1;
constexpr std::uint8_t kFilledTag = 2;
constexpr std::uint8_t kTopOfBookTag = 3;
constexpr std::uint8_t kCanceledTag = 4;
constexpr std::uint8_t kCancelRejectedTag = 5;
constexpr std::uint8_t kAcceptedIocTag = 6;
constexpr std::uint8_t kExpiredTag = 7;
constexpr std::uint8_t kRejectedTag = 8;
constexpr std::uint8_t kFilledWithFeeTag = 9;

class EventEncoder {
public:
    explicit EventEncoder(Fnv1a& hash) noexcept : hash_(hash) {}

    void operator()(const OrderAccepted& event) noexcept {
        add(event.time_in_force == TimeInForce::GoodTillCanceled ? kAcceptedTag : kAcceptedIocTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.side);
        add(event.price ? event.price->units : 0);
        add(event.quantity.units);
        add(event.queue_model);
    }

    void operator()(const OrderFilled& event) noexcept {
        const bool has_fee = event.fee.units != 0;
        add(has_fee ? kFilledWithFeeTag : kFilledTag);
        add(event.fill_id.tape_offset);
        add(event.fill_id.index);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.side);
        add(event.price.units);
        add(event.quantity.units);
        add(event.remaining.units);
        if (has_fee) {
            add(event.fee.units);
        }
    }

    void operator()(const TopOfBookChanged& event) noexcept {
        add(kTopOfBookTag);
        add(event.symbol);
        add(event.bid);
        add(event.ask);
    }

    void operator()(const OrderCanceled& event) noexcept {
        add(kCanceledTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.remaining.units);
    }

    void operator()(const CancelRejected& event) noexcept {
        add(kCancelRejectedTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.reason);
    }

    void operator()(const OrderExpired& event) noexcept {
        add(kExpiredTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.remaining.units);
    }

    void operator()(const OrderRejected& event) noexcept {
        add(kRejectedTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.reason);
    }

private:
    template <std::integral Integer>
    void add(Integer value) noexcept {
        hash_.add(value);
    }

    void add(Side side) noexcept { hash_.add(static_cast<std::uint8_t>(side)); }

    void add(RejectReason reason) noexcept { hash_.add(static_cast<std::uint8_t>(reason)); }

    void add(QueueModel model) noexcept { hash_.add(static_cast<std::uint8_t>(model)); }

    void add(std::string_view text) noexcept {
        hash_.add(std::uint64_t{text.size()});
        for (const char character : text) {
            hash_.add(static_cast<std::uint8_t>(character));
        }
    }

    void add(const std::optional<PriceLevel>& level) noexcept {
        hash_.add(static_cast<std::uint8_t>(level.has_value()));
        if (level) {
            add(level->side);
            add(level->price.units);
            add(level->size.units);
        }
    }

    Fnv1a& hash_;
};

}  // namespace

void OutputHash::add(const Event& event) noexcept {
    std::visit(EventEncoder(hash_), event);
}

}  // namespace meridian::engine
