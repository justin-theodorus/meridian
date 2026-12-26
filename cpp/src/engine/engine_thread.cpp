#include "engine/engine_thread.hpp"

#include <algorithm>
#include <cstddef>
#include <iterator>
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

EngineThread::EngineThread(QueueModel queue_model, std::uint64_t first_offset,
                           std::function<void(bool)> on_matched)
    : engine_(queue_model),
      ring_(kRingCapacity),
      on_matched_(std::move(on_matched)),
      reported_matched_to_(first_offset) {
    progress_.output_hash = engine_.output_hash();
}

EngineThread::~EngineThread() {
    stop();
}

void EngineThread::replay(const tape::TapeRecordView& record) {
    process(record);
    pushed_end_ = record.offset + 1;
}

void EngineThread::start() {
    thread_ = std::thread([this] { run(); });
}

void EngineThread::push(LiveRecord record) {
    pushed_end_ = record.tape_offset + 1;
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

std::uint64_t EngineThread::take_events(std::vector<OrderEvent>& events, std::uint64_t tape_end) {
    const std::scoped_lock lock(mutex_);
    if (failure_) {
        std::rethrow_exception(failure_);
    }
    events.insert(events.end(), std::make_move_iterator(events_.begin()),
                  std::make_move_iterator(events_.end()));
    events_.clear();
    return report_matched_to(progress_.matched_to, tape_end);
}

std::optional<TopOfBookChanged> EngineThread::top_of_book() const {
    const std::scoped_lock lock(mutex_);
    return top_;
}

EngineProgress EngineThread::progress(std::uint64_t tape_end) {
    const std::scoped_lock lock(mutex_);
    return {report_matched_to(progress_.matched_to, tape_end), progress_.output_hash};
}

std::uint64_t EngineThread::report_matched_to(std::uint64_t last_matched_end,
                                              std::uint64_t tape_end) {
    // An idle engine is as far as the Tape. The next record does not take that back.
    const auto known = last_matched_end == pushed_end_ ? tape_end : last_matched_end;
    reported_matched_to_ = std::max(reported_matched_to_, known);
    return reported_matched_to_;
}

void EngineThread::stop() {
    if (!thread_.joinable()) {
        return;
    }
    is_stopping_.store(true, std::memory_order_release);
    wake();
    thread_.join();
}

void EngineThread::wake() {
    wake_ups_.fetch_add(1, std::memory_order_release);
    wake_ups_.notify_one();
}

void EngineThread::run() {
    try {
        while (true) {
            // Both are read before looking at the ring, so that a push in between is never missed.
            const auto seen = wake_ups_.load(std::memory_order_acquire);
            const bool is_stopping = is_stopping_.load(std::memory_order_acquire);
            if (const auto record = ring_.try_pop()) {
                on_matched_(process(record->view()));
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
        on_matched_(true);
    }
}

bool EngineThread::process(const tape::TapeRecordView& record) {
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
        top_ = std::move(top);
    }
    events_.insert(events_.end(), std::make_move_iterator(events.begin()),
                   std::make_move_iterator(events.end()));
    return !events.empty();
}

}  // namespace meridian::engine
