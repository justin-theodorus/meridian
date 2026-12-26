#include "meridian/engine/live_engine.hpp"

#include <cstddef>
#include <iterator>
#include <optional>
#include <span>
#include <stdexcept>
#include <utility>
#include <variant>

#include "engine/market_records.hpp"
#include "engine/order_records.hpp"

namespace meridian::engine {
namespace {

// Several seconds of the busiest market data.
constexpr std::size_t kRingCapacity = 16'384;

std::optional<Command> decode(const tape::TapeRecordView& record) {
    if (is_order_record(record)) {
        return decode_order_command(record);
    }
    const auto market_record = view_market_record(record);
    return market_record ? decode_command(*market_record) : std::nullopt;
}

bool is_about_an_order(const Event& event) {
    return std::visit([](const auto& kind) { return requires { kind.order_id; }; }, event);
}

}  // namespace

LiveEngine::LiveEngine(const std::filesystem::path& directory, std::function<void()> on_events)
    : ring_(kRingCapacity), on_events_(std::move(on_events)) {
    progress_.output_hash = engine_.output_hash();
    auto reader = tape::TapeReader::from_start(directory);
    while (const auto record = reader.next()) {
        process(*record);
        if (is_order_record(*record)) {
            recovered_orders_.push_back(
                {record->offset, record->timestamp_ns, record->record_type,
                 {reinterpret_cast<const char*>(record->payload.data()), record->payload.size()}});
        }
    }
    thread_ = std::thread([this] { run(); });
}

LiveEngine::~LiveEngine() {
    stop();
}

void LiveEngine::push(LiveRecord record) {
    while (!ring_.try_push(std::move(record))) {
        if (has_failed_.load(std::memory_order_acquire)) {
            break;
        }
        std::this_thread::yield();
    }
    if (has_failed_.load(std::memory_order_acquire) || !thread_.joinable()) {
        throw std::runtime_error("The engine has stopped");
    }
    wake();
}

std::vector<OrderEvent> LiveEngine::take_events() {
    const std::scoped_lock lock(mutex_);
    if (failure_) {
        std::rethrow_exception(failure_);
    }
    return std::exchange(events_, {});
}

QueueModel LiveEngine::queue_model() const {
    const std::scoped_lock lock(mutex_);
    return queue_model_;
}

TopOfBookChanged LiveEngine::top_of_book(const std::string& symbol) const {
    const std::scoped_lock lock(mutex_);
    const auto found = tops_.find(symbol);
    return found == tops_.end() ? TopOfBookChanged{symbol, std::nullopt, std::nullopt}
                                : found->second;
}

EngineProgress LiveEngine::progress() const {
    const std::scoped_lock lock(mutex_);
    return progress_;
}

void LiveEngine::stop() {
    if (!thread_.joinable()) {
        return;
    }
    is_stopping_.store(true, std::memory_order_release);
    wake();
    thread_.join();
}

void LiveEngine::wake() {
    wake_ups_.fetch_add(1, std::memory_order_release);
    wake_ups_.notify_one();
}

void LiveEngine::run() {
    try {
        while (true) {
            // Both are read before looking at the ring, so that a push in between is never missed.
            const auto seen = wake_ups_.load(std::memory_order_acquire);
            const bool is_stopping = is_stopping_.load(std::memory_order_acquire);
            if (const auto record = ring_.try_pop()) {
                const bool has_events =
                    process({.offset = record->tape_offset,
                             .timestamp_ns = record->timestamp_ns,
                             .record_type = record->record_type,
                             .crc32 = 0,  // Already checked, or never read from disk.
                             .payload = std::as_bytes(std::span(record->payload))});
                if (has_events) {
                    on_events_();
                }
            } else if (is_stopping) {
                return;
            } else {
                wake_ups_.wait(seen, std::memory_order_acquire);
            }
        }
    } catch (...) {
        {
            const std::scoped_lock lock(mutex_);
            failure_ = std::current_exception();
        }
        has_failed_.store(true, std::memory_order_release);
        on_events_();
    }
}

bool LiveEngine::process(const tape::TapeRecordView& record) {
    if (record.offset == 0 && is_queue_model_record(record)) {
        engine_ = Engine(decode_queue_model(record));
        const std::scoped_lock lock(mutex_);
        queue_model_ = engine_.queue_model();
        progress_ = {record.offset + 1, engine_.output_hash()};
        return false;
    }
    std::vector<OrderEvent> events;
    std::optional<TopOfBookChanged> top;
    if (const auto command = decode(record)) {
        for (const auto& event : engine_.process(*command)) {
            if (is_about_an_order(event)) {
                events.push_back({record.offset, record.timestamp_ns, event});
            } else if (const auto* changed = std::get_if<TopOfBookChanged>(&event)) {
                top = *changed;
            }
        }
    }
    const std::scoped_lock lock(mutex_);
    progress_ = {record.offset + 1, engine_.output_hash()};
    if (top) {
        tops_.insert_or_assign(top->symbol, *top);
    }
    events_.insert(events_.end(), std::make_move_iterator(events.begin()),
                   std::make_move_iterator(events.end()));
    return !events.empty();
}

}  // namespace meridian::engine
