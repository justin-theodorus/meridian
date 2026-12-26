#pragma once

#include <cstddef>
#include <cstdint>
#include <span>
#include <string>
#include <string_view>
#include <vector>

#include "little_endian.hpp"
#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

// Reads a Tape payload's fields in order. Throws tape::TapeCorruptError when they do not fit.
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
        constexpr std::uint8_t kBuyCode = 1;
        constexpr std::uint8_t kSellCode = 2;
        const auto code = read<std::uint8_t>();
        if (code != kBuyCode && code != kSellCode) {
            fail("has an unknown side");
        }
        return code == kBuyCode ? Side::Buy : Side::Sell;
    }

    bool read_is_market_order() {
        constexpr std::uint8_t kLimitCode = 1;
        constexpr std::uint8_t kMarketCode = 2;
        const auto code = read<std::uint8_t>();
        if (code != kLimitCode && code != kMarketCode) {
            fail("has an unknown order type");
        }
        return code == kMarketCode;
    }

    TimeInForce read_time_in_force() {
        constexpr std::uint8_t kGoodTillCanceledCode = 1;
        constexpr std::uint8_t kImmediateOrCancelCode = 2;
        const auto code = read<std::uint8_t>();
        if (code != kGoodTillCanceledCode && code != kImmediateOrCancelCode) {
            fail("has an unknown time in force");
        }
        return code == kGoodTillCanceledCode ? TimeInForce::GoodTillCanceled
                                             : TimeInForce::ImmediateOrCancel;
    }

    QueueModel read_queue_model() {
        constexpr std::uint8_t kProportionalCode = 1;
        constexpr std::uint8_t kPessimisticCode = 2;
        const auto code = read<std::uint8_t>();
        if (code != kProportionalCode && code != kPessimisticCode) {
            fail("has an unknown Queue model");
        }
        return code == kProportionalCode ? QueueModel::Proportional : QueueModel::Pessimistic;
    }

    std::vector<PriceLevel> read_levels() {
        constexpr std::size_t kLevelSize = sizeof(std::uint8_t) + 2 * sizeof(std::int64_t);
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
        throw tape::TapeCorruptError("The record at Tape offset " +
                                     std::to_string(tape_offset_) + " " + problem);
    }

    std::uint64_t tape_offset_;
    std::span<const std::byte> bytes_;
};

}  // namespace meridian::engine
