#pragma once

#include <atomic>
#include <cstdint>
#include <exception>
#include <filesystem>
#include <functional>
#include <map>
#include <memory>
#include <string>
#include <vector>

#include "meridian/engine/messages.hpp"
#include "meridian/tape/reader.hpp"

namespace meridian::engine {

// A Tape record that owns its payload, so that it can change threads.
struct LiveRecord {
    std::uint64_t tape_offset;
    std::int64_t timestamp_ns;
    std::uint16_t record_type;
    std::string payload;

    // Borrows the payload. Its CRC32 is not set.
    [[nodiscard]] tape::TapeRecordView view() const;
};

// What a record did to an order, with the record's own Tape offset and timestamp.
struct OrderEvent {
    std::uint64_t tape_offset;
    std::int64_t timestamp_ns;
    Event event;
};

// How far one symbol's engine got through the Tape, and the hash of every event it emitted on the way.
struct EngineProgress {
    // Every record of the symbol below this Tape offset is matched.
    std::uint64_t matched_to = 0;
    std::uint64_t output_hash = 0;
    friend bool operator==(const EngineProgress&, const EngineProgress&) = default;
};

class EngineThread;

// The live Simulator's engines, one per symbol on a thread of its own, each fed the Tape records of
// its symbol through an SpscRing (ADR 0017).
//
// The caller appends each record to the Tape before it pushes it (ADR 0008), so an engine never
// matches anything a restart would not replay. Construction replays the Tape through the same
// engines, and so repeats every event the Simulator ever emitted. The Queue model comes from the Tape
// too: the first record names it, or it is proportional.
//
// A symbol gets its engine with its first record. All symbols share one Tape, so order and fill IDs
// are unique across them, and what an engine emits does not depend on which other symbols there are.
//
// One thread may call this class at a time; only on_events runs on the engines' threads.
class LiveEngine {
public:
    // on_events is called when take_events has something new: events, or the failure that stopped
    // an engine. Several engines may call it at once, and it must not throw. Throws what
    // tape::TapeReader and Engine::process throw.
    LiveEngine(const std::filesystem::path& directory, std::function<void()> on_events);
    LiveEngine(const LiveEngine&) = delete;
    LiveEngine& operator=(const LiveEngine&) = delete;
    ~LiveEngine();

    // The order commands found on the Tape, for the caller to learn whose order each ID is.
    [[nodiscard]] const std::vector<LiveRecord>& recovered_orders() const noexcept {
        return recovered_orders_;
    }

    [[nodiscard]] QueueModel queue_model() const noexcept { return queue_model_; }

    // Hands the record that follows the last one on the Tape to its symbol's engine. Waits while
    // that engine's ring is full. Throws std::runtime_error when the engine has stopped. A record
    // whose symbol it cannot read, or with a Tape offset that does not increase, stops it for good
    // and throws what the constructor would.
    void push(LiveRecord record);

    // Everything that happened to orders since the last call, in Tape order. An event is held back
    // until every engine has matched the records before it, so none ever comes with a lower Tape
    // offset than one already returned. Rethrows the failure that stopped an engine.
    [[nodiscard]] std::vector<OrderEvent> take_events();

    // The best bid and ask of Market liquidity as last known, both nullopt before there are any.
    // It keeps no history, so a caller that asks now and then sees only the latest.
    [[nodiscard]] TopOfBookChanged top_of_book(const std::string& symbol) const;

    // Every record below this Tape offset is matched, whatever its symbol.
    [[nodiscard]] std::uint64_t matched_to() const;

    // By symbol, for each that has had a record. Two engines that got equally far through one Tape
    // report the same, however often either one restarted.
    [[nodiscard]] std::map<std::string, EngineProgress> progress() const;

    // Processes what was pushed and ends the threads. Safe to repeat.
    void stop();

private:
    // The engine that matches the record, or nullptr when there is nothing to match.
    EngineThread* engine_for(const tape::TapeRecordView& record);
    void take_matched(std::vector<OrderEvent>& matched);
    void on_record_matched(bool has_events);

    std::function<void()> on_events_;
    std::vector<LiveRecord> recovered_orders_;
    QueueModel queue_model_ = QueueModel::Proportional;
    // The Tape offset after the last record handed over.
    std::uint64_t tape_end_ = 0;
    // In Tape order, waiting for an engine that is behind.
    std::vector<OrderEvent> held_events_;
    // Asks the engines to call on_events_ also after a record without events.
    std::atomic<bool> is_holding_events_{false};
    std::exception_ptr failure_;
    bool is_running_ = false;

    // Last, so that the threads end before anything they use is gone.
    std::map<std::string, std::unique_ptr<EngineThread>, std::less<>> engines_;
};

}  // namespace meridian::engine
