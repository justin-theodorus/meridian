#pragma once

#include <atomic>
#include <cstdint>
#include <exception>
#include <filesystem>
#include <functional>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/messages.hpp"
#include "meridian/engine/spsc_ring.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

// A Tape record that owns its payload, so that it can change threads.
struct LiveRecord {
    std::uint64_t tape_offset;
    std::int64_t timestamp_ns;
    std::uint16_t record_type;
    std::string payload;
};

// What a record did to an order, with the record's own Tape offset and timestamp.
struct OrderEvent {
    std::uint64_t tape_offset;
    std::int64_t timestamp_ns;
    Event event;
};

// How far an engine got through the Tape, and the hash of every event it emitted on the way.
struct EngineProgress {
    // Every record below this Tape offset is matched.
    std::uint64_t matched_to = 0;
    std::uint64_t output_hash = 0;
    friend bool operator==(const EngineProgress&, const EngineProgress&) = default;
};

// The live Simulator's engine on its own thread, fed Tape records through an SpscRing.
//
// The caller appends each record to the Tape before it pushes it (ADR 0008), so the engine never
// matches anything a restart would not replay. Construction replays the Tape through that same
// engine, and so repeats every event the Simulator ever emitted. The Queue model comes from the Tape
// too: the first record names it, or it is proportional.
//
// One thread may call this class at a time; only on_events runs on the engine's thread.
class LiveEngine {
public:
    // on_events is called when take_events has something new: events, or the failure that stopped
    // the engine. It must not throw. Throws what tape::TapeReader and Engine::process throw.
    LiveEngine(const std::filesystem::path& directory, std::function<void()> on_events);
    LiveEngine(const LiveEngine&) = delete;
    LiveEngine& operator=(const LiveEngine&) = delete;
    ~LiveEngine();

    // The order commands found on the Tape, for the caller to learn whose order each ID is.
    [[nodiscard]] const std::vector<LiveRecord>& recovered_orders() const noexcept {
        return recovered_orders_;
    }

    [[nodiscard]] QueueModel queue_model() const;

    // Hands over the record that follows the last one on the Tape. Waits while the ring is full.
    // Throws std::runtime_error when the engine has stopped.
    void push(LiveRecord record);

    // Everything that happened to orders since the last call, in order. The events of one record
    // are never split between two calls. Rethrows the failure that stopped the engine.
    [[nodiscard]] std::vector<OrderEvent> take_events();

    // The best bid and ask of Market liquidity as last known, both nullopt before there are any.
    // It keeps no history, so a caller that asks now and then sees only the latest.
    [[nodiscard]] TopOfBookChanged top_of_book(const std::string& symbol) const;

    // Two engines that got equally far through one Tape report the same, however often either one
    // restarted.
    [[nodiscard]] EngineProgress progress() const;

    // Processes what was pushed and ends the thread. Safe to repeat.
    void stop();

private:
    void run();
    // Returns whether the record did anything to an order.
    bool process(const tape::TapeRecordView& record);
    void wake();

    Engine engine_;
    SpscRing<LiveRecord> ring_;
    std::function<void()> on_events_;
    std::vector<LiveRecord> recovered_orders_;

    // Changes on every push and on stop, so that an idle engine thread can sleep on it.
    std::atomic<std::uint32_t> wake_ups_{0};
    std::atomic<bool> is_stopping_{false};
    std::atomic<bool> has_failed_{false};

    mutable std::mutex mutex_;
    QueueModel queue_model_ = QueueModel::Proportional;
    EngineProgress progress_;
    std::vector<OrderEvent> events_;
    std::map<std::string, TopOfBookChanged> tops_;
    std::exception_ptr failure_;

    std::thread thread_;
};

}  // namespace meridian::engine
