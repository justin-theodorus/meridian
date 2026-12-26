#include "meridian/engine/live_engine.hpp"

#include <algorithm>
#include <cstddef>
#include <iterator>
#include <optional>
#include <ranges>
#include <span>
#include <stdexcept>
#include <string>
#include <string_view>
#include <utility>

#include "engine/engine_thread.hpp"
#include "engine/market_records.hpp"
#include "engine/order_records.hpp"

namespace meridian::engine {
namespace {

// Returns nullopt for the raw Venue messages, which no engine matches.
std::optional<std::string_view> symbol_of(const tape::TapeRecordView& record) {
    if (is_order_record(record)) {
        return view_order_symbol(record);
    }
    const auto market_record = view_market_record(record);
    return market_record ? std::optional(market_record->symbol) : std::nullopt;
}

}  // namespace

tape::TapeRecordView LiveRecord::view() const {
    return {.offset = tape_offset,
            .timestamp_ns = timestamp_ns,
            .record_type = record_type,
            .crc32 = 0,  // Already checked, or never read from disk.
            .payload = std::as_bytes(std::span(payload))};
}

LiveEngine::LiveEngine(const std::filesystem::path& directory, std::function<void()> on_events)
    : on_events_(std::move(on_events)) {
    auto reader = tape::TapeReader::from_start(directory);
    while (const auto record = reader.next()) {
        if (auto* engine = engine_for(*record)) {
            engine->replay(*record);
        }
        tape_end_ = record->offset + 1;
        if (is_order_record(*record)) {
            recovered_orders_.push_back(
                {record->offset, record->timestamp_ns, record->record_type,
                 {reinterpret_cast<const char*>(record->payload.data()), record->payload.size()}});
        }
    }
    for (const auto& engine : engines_ | std::views::values) {
        engine->start();
    }
    is_running_ = true;
}

LiveEngine::~LiveEngine() = default;

void LiveEngine::push(LiveRecord record) {
    if (!is_running_ || failure_) {
        throw std::runtime_error("The engine has stopped");
    }
    EngineThread* engine = nullptr;
    try {
        if (record.tape_offset < tape_end_) {
            // Each engine checks only its own records, and two symbols could share a fill ID.
            throw std::invalid_argument("Tape offset " + std::to_string(record.tape_offset) +
                                        " was already handed over");
        }
        engine = engine_for(record.view());
    } catch (...) {
        failure_ = std::current_exception();
        throw;
    }
    const auto end = record.tape_offset + 1;
    if (engine != nullptr) {
        engine->push(std::move(record));
    }
    tape_end_ = end;
}

std::vector<OrderEvent> LiveEngine::take_events() {
    if (failure_) {
        std::rethrow_exception(failure_);
    }
    std::vector<OrderEvent> matched;
    take_matched(matched);
    if (!held_events_.empty()) {
        // An engine may have caught up before it could see the flag, so look once more.
        is_holding_events_.store(true, std::memory_order_release);
        take_matched(matched);
    }
    is_holding_events_.store(!held_events_.empty(), std::memory_order_release);
    return matched;
}

void LiveEngine::take_matched(std::vector<OrderEvent>& matched) {
    auto matched_to = tape_end_;
    for (const auto& engine : engines_ | std::views::values) {
        const auto held = static_cast<std::ptrdiff_t>(held_events_.size());
        matched_to = std::min(matched_to, engine->take_events(held_events_, tape_end_));
        std::ranges::inplace_merge(held_events_, held_events_.begin() + held, {},
                                   &OrderEvent::tape_offset);
    }
    const auto end =
        std::ranges::lower_bound(held_events_, matched_to, {}, &OrderEvent::tape_offset);
    matched.insert(matched.end(), std::make_move_iterator(held_events_.begin()),
                   std::make_move_iterator(end));
    held_events_.erase(held_events_.begin(), end);
}

TopOfBookChanged LiveEngine::top_of_book(const std::string& symbol) const {
    const auto found = engines_.find(symbol);
    const auto top = found == engines_.end() ? std::nullopt : found->second->top_of_book();
    return top.value_or(TopOfBookChanged{symbol, std::nullopt, std::nullopt});
}

std::uint64_t LiveEngine::matched_to() const {
    auto matched_to = tape_end_;
    for (const auto& engine : engines_ | std::views::values) {
        matched_to = std::min(matched_to, engine->progress(tape_end_).matched_to);
    }
    return matched_to;
}

std::map<std::string, EngineProgress> LiveEngine::progress() const {
    std::map<std::string, EngineProgress> progress;
    for (const auto& [symbol, engine] : engines_) {
        progress.emplace(symbol, engine->progress(tape_end_));
    }
    return progress;
}

void LiveEngine::stop() {
    is_running_ = false;
    for (const auto& engine : engines_ | std::views::values) {
        engine->stop();
    }
}

EngineThread* LiveEngine::engine_for(const tape::TapeRecordView& record) {
    if (record.offset == 0 && is_queue_model_record(record)) {
        queue_model_ = decode_queue_model(record);
        return nullptr;
    }
    const auto symbol = symbol_of(record);
    if (!symbol) {
        return nullptr;
    }
    const auto found = engines_.find(*symbol);
    if (found != engines_.end()) {
        return found->second.get();
    }
    auto engine = std::make_unique<EngineThread>(
        queue_model_, tape_end_, [this](bool has_events) { on_record_matched(has_events); });
    if (is_running_) {
        engine->start();
    }
    return engines_.emplace(*symbol, std::move(engine)).first->second.get();
}

void LiveEngine::on_record_matched(bool has_events) {
    // Read first, because writing a line that every engine reads on every record is slow.
    const bool is_waited_for = is_holding_events_.load(std::memory_order_acquire) &&
                               is_holding_events_.exchange(false, std::memory_order_acq_rel);
    if (has_events || is_waited_for) {
        on_events_();
    }
}

}  // namespace meridian::engine
