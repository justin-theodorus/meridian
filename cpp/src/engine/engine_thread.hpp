#pragma once

#include <atomic>
#include <cstdint>
#include <exception>
#include <functional>
#include <mutex>
#include <optional>
#include <thread>
#include <vector>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/live_engine.hpp"
#include "meridian/engine/messages.hpp"
#include "meridian/engine/spsc_ring.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

// One symbol's engine in the live Simulator, on its own thread.
//
// One thread may call this class at a time, the one that pushes; only on_matched runs on the engine's
// thread.
class EngineThread {
public:
    // on_matched is called after each record, once its results can be read, with whether it did
    // anything to an order. It is called with true for the failure that stopped the engine.
    // The symbol has no records before first_offset.
    EngineThread(QueueModel queue_model, std::uint64_t first_offset,
                 std::function<void(bool has_events)> on_matched);
    EngineThread(const EngineThread&) = delete;
    EngineThread& operator=(const EngineThread&) = delete;
    ~EngineThread();

    // Matches a record on the calling thread. Only before start(). Throws what decoding and
    // Engine::process throw.
    void replay(const tape::TapeRecordView& record);

    void start();

    // Hands over the symbol's next record. Waits while the ring is full. Throws std::runtime_error
    // when the engine has stopped.
    void push(LiveRecord record);

    // Moves what happened to orders since the last call to the end of events, and returns the
    // matched_to that goes with them. Rethrows the failure that stopped the engine.
    [[nodiscard]] std::uint64_t take_events(std::vector<OrderEvent>& events,
                                            std::uint64_t tape_end);

    [[nodiscard]] std::optional<TopOfBookChanged> top_of_book() const;

    // tape_end is the Tape offset up to which this engine was handed every record of its symbol.
    [[nodiscard]] EngineProgress progress(std::uint64_t tape_end);

    // Processes what was pushed and ends the thread. Safe to repeat.
    void stop();

private:
    void run();
    // Returns whether the record did anything to an order.
    bool process(const tape::TapeRecordView& record);
    std::uint64_t report_matched_to(std::uint64_t last_matched_end, std::uint64_t tape_end);
    void wake();

    Engine engine_;
    SpscRing<LiveRecord> ring_;
    std::function<void(bool)> on_matched_;

    // Used by the pushing thread only.
    std::uint64_t pushed_end_ = 0;
    std::uint64_t reported_matched_to_;

    // Changes on every push and on stop, so that an idle engine thread can sleep on it.
    std::atomic<std::uint32_t> wake_ups_{0};
    std::atomic<bool> is_stopping_{false};
    std::atomic<bool> has_failed_{false};

    mutable std::mutex mutex_;
    // Its matched_to is the end of the last record matched, not yet of the other symbols' after it.
    EngineProgress progress_;
    std::vector<OrderEvent> events_;
    std::optional<TopOfBookChanged> top_;
    std::exception_ptr failure_;

    std::thread thread_;
};

}  // namespace meridian::engine
