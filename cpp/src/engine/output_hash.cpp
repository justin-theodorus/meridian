#include "engine/output_hash.hpp"

#include <concepts>
#include <cstddef>
#include <string_view>

namespace meridian::engine {
namespace {

constexpr std::uint64_t kFnvPrime = 0x100000001b3;

// Changing a tag changes the output hash of every recorded run.
constexpr std::uint8_t kAcceptedTag = 1;
constexpr std::uint8_t kFilledTag = 2;

class EventEncoder {
public:
    explicit EventEncoder(std::uint64_t seed) noexcept : hash_(seed) {}

    void operator()(const OrderAccepted& event) noexcept {
        add(kAcceptedTag);
        add(event.order_id.tape_offset);
        add(event.symbol);
        add(event.side);
        add(event.price.units);
        add(event.quantity.units);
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

    [[nodiscard]] std::uint64_t hash() const noexcept { return hash_; }

private:
    void add_byte(std::uint8_t byte) noexcept {
        hash_ = (hash_ ^ byte) * kFnvPrime;
    }

    template <std::integral Integer>
    void add(Integer value) noexcept {
        const auto bits = static_cast<std::uint64_t>(value);
        for (std::size_t byte = 0; byte < sizeof(Integer); ++byte) {
            add_byte(static_cast<std::uint8_t>(bits >> (8 * byte)));
        }
    }

    void add(Side side) noexcept { add(static_cast<std::uint8_t>(side)); }

    void add(std::string_view text) noexcept {
        add(std::uint64_t{text.size()});
        for (const char character : text) {
            add_byte(static_cast<std::uint8_t>(character));
        }
    }

    std::uint64_t hash_;
};

}  // namespace

void OutputHash::add(const Event& event) noexcept {
    EventEncoder encoder(value_);
    std::visit(encoder, event);
    value_ = encoder.hash();
}

}  // namespace meridian::engine
