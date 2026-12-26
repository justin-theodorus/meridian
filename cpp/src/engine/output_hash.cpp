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

class EventEncoder {
public:
    explicit EventEncoder(Fnv1a& hash) noexcept : hash_(hash) {}

    void operator()(const OrderAccepted& event) noexcept {
        add(kAcceptedTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.side);
        add(event.price.units);
        add(event.quantity.units);
        add(event.queue_model);
    }

    void operator()(const OrderFilled& event) noexcept {
        add(kFilledTag);
        add(event.fill_id.tape_offset);
        add(event.fill_id.index);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.side);
        add(event.price.units);
        add(event.quantity.units);
        add(event.remaining.units);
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
    }

private:
    template <std::integral Integer>
    void add(Integer value) noexcept {
        hash_.add(value);
    }

    void add(Side side) noexcept { hash_.add(static_cast<std::uint8_t>(side)); }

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
