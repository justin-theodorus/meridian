// Measures the engine alone and behind each SpscQueue. README.md explains the numbers.

#include <benchmark/benchmark.h>
#include <hdr/hdr_histogram.h>

#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <exception>
#include <filesystem>
#include <iostream>
#include <map>
#include <memory>
#include <new>
#include <stdexcept>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>
#include <variant>
#include <vector>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/live_engine.hpp"
#include "meridian/engine/mutex_queue.hpp"
#include "meridian/engine/replay.hpp"
#include "meridian/engine/spsc_queue.hpp"
#include "meridian/engine/spsc_ring.hpp"
#include "run_environment.hpp"
#include "workload.hpp"

namespace {

using namespace meridian::engine;
using meridian::benchmarks::LiveWorkload;
using meridian::benchmarks::Workload;
using Clock = std::chrono::steady_clock;

constexpr std::size_t kQueueCapacity = 4096;

struct Options {
    std::filesystem::path tape;
    std::size_t max_records = 1'000'000;
    std::int64_t commands_per_second = 100'000;
};

// Both queues wait the same way, so a difference between them comes from the queue itself.
void spin_once() {
#if defined(__aarch64__)
    __asm__ __volatile__("yield");
#elif defined(__x86_64__)
    __builtin_ia32_pause();
#endif
}

// Sends the commands through a queue to an engine thread and returns once all are processed. Before
// each push it calls wait_until_due(index) on this thread; process(index, command) runs on the
// engine thread.
template <SpscQueue Queue, typename WaitUntilDue, typename Process>
void run_pipeline(std::vector<Command>& commands, WaitUntilDue wait_until_due, Process process) {
    Queue queue(kQueueCapacity);
    std::thread engine_thread([&queue, &process, count = commands.size()] {
        for (std::size_t i = 0; i < count; ++i) {
            auto command = queue.try_pop();
            while (!command) {
                spin_once();
                command = queue.try_pop();
            }
            process(i, *command);
        }
    });
    for (std::size_t i = 0; i < commands.size(); ++i) {
        wait_until_due(i);
        while (!queue.try_push(std::move(commands[i]))) {
            spin_once();
        }
    }
    engine_thread.join();
}

double seconds_since(Clock::time_point start) {
    return std::chrono::duration<double>(Clock::now() - start).count();
}

void check_output(benchmark::State& state, const Engine& engine, const Workload& workload) {
    if (engine.output_hash() != workload.output_hash) {
        state.SkipWithError("The output hash differs from the single-threaded replay");
    }
}

void report_throughput(benchmark::State& state, std::size_t records) {
    state.counters["records_per_second"] =
        benchmark::Counter(static_cast<double>(records), benchmark::Counter::kIsRate);
}

template <SpscQueue Queue>
void queue_throughput(benchmark::State& state, const Workload& workload) {
    std::size_t records = 0;
    for (auto _ : state) {
        auto commands = workload.commands;
        Engine engine;
        const auto start = Clock::now();
        run_pipeline<Queue>(
            commands, [](std::size_t) {},
            [&engine](std::size_t, const Command& command) { engine.process(command); });
        state.SetIterationTime(seconds_since(start));
        check_output(state, engine, workload);
        records += commands.size();
    }
    report_throughput(state, records);
}

void one_thread_throughput(benchmark::State& state, const Workload& workload) {
    std::size_t records = 0;
    for (auto _ : state) {
        Engine engine;
        const auto start = Clock::now();
        for (const auto& command : workload.commands) {
            engine.process(command);
        }
        state.SetIterationTime(seconds_since(start));
        check_output(state, engine, workload);
        records += workload.commands.size();
    }
    report_throughput(state, records);
}

// The live Simulator's engines, from the first record handed over until the last one is matched.
void live_throughput(benchmark::State& state, const LiveWorkload& workload) {
    const auto empty_tape = std::filesystem::temp_directory_path() / "meridian-benchmark-tape";
    std::filesystem::create_directory(empty_tape);
    std::size_t records = 0;
    for (auto _ : state) {
        auto unmatched = workload.records;
        LiveEngine engine(empty_tape, [] {});
        const auto start = Clock::now();
        for (auto& record : unmatched) {
            engine.push(std::move(record));
        }
        engine.stop();
        state.SetIterationTime(seconds_since(start));
        for (const auto& [symbol, progress] : engine.progress()) {
            if (progress.output_hash != workload.output_hashes.at(symbol)) {
                state.SkipWithError("The output hash differs from the single-threaded replay");
            }
        }
        records += unmatched.size();
    }
    report_throughput(state, records);
}

// Reads the same records from disk instead of memory.
void tape_throughput(benchmark::State& state, const std::filesystem::path& tape,
                     const Workload& workload) {
    std::size_t records = 0;
    for (auto _ : state) {
        Engine engine;
        const auto start = Clock::now();
        TapeReplay replay(tape, meridian::benchmarks::kSymbols);
        for (std::size_t i = 0; i < workload.commands.size(); ++i) {
            const auto step = replay.next();
            if (!step) {
                state.SkipWithError("The Tape became shorter during the run");
                return;
            }
            engine.process(step->command);
        }
        state.SetIterationTime(seconds_since(start));
        check_output(state, engine, workload);
        records += workload.commands.size();
    }
    report_throughput(state, records);
}

class LatencyHistogram {
public:
    LatencyHistogram() {
        constexpr std::int64_t kHourNs = 3'600'000'000'000;
        constexpr int kSignificantDigits = 3;
        hdr_histogram* histogram = nullptr;
        if (hdr_init(1, kHourNs, kSignificantDigits, &histogram) != 0) {
            throw std::bad_alloc();
        }
        histogram_.reset(histogram);
    }

    void record(Clock::duration latency) {
        const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(latency).count();
        hdr_record_value_capped(histogram_.get(), ns);
    }

    void report(benchmark::State& state, const std::string& name) const {
        const auto at = [this](double percentile) {
            return static_cast<double>(hdr_value_at_percentile(histogram_.get(), percentile));
        };
        state.counters[name + "_p50_ns"] = at(50.0);
        state.counters[name + "_p99_ns"] = at(99.0);
        state.counters[name + "_p99.9_ns"] = at(99.9);
    }

private:
    struct Close {
        void operator()(hdr_histogram* histogram) const { hdr_close(histogram); }
    };
    std::unique_ptr<hdr_histogram, Close> histogram_;
};

// Commands are due at a fixed rate whether or not the engine keeps up, and latency counts from the
// moment one was due. Counting from the push would hide the wait a slow command causes behind it.
template <SpscQueue Queue>
void match_latency(benchmark::State& state, const Workload& workload,
                   std::int64_t commands_per_second) {
    // Time for the engine thread to start before the first command is due.
    constexpr auto kLeadTime = std::chrono::milliseconds(10);
    LatencyHistogram match;
    LatencyHistogram engine_only;
    for (auto _ : state) {
        auto commands = workload.commands;
        Engine engine;
        const auto start = Clock::now() + kLeadTime;
        const auto due = [start, commands_per_second](std::size_t index) {
            constexpr std::int64_t kSecondNs = 1'000'000'000;
            return start + std::chrono::nanoseconds(static_cast<std::int64_t>(index) * kSecondNs /
                                                    commands_per_second);
        };
        run_pipeline<Queue>(
            commands,
            [&due](std::size_t index) {
                while (Clock::now() < due(index)) {
                    spin_once();
                }
            },
            [&](std::size_t index, const Command& command) {
                const auto popped = Clock::now();
                engine.process(command);
                const auto done = Clock::now();
                if (std::holds_alternative<SubmitOrder>(command.action)) {
                    match.record(done - due(index));
                    engine_only.record(done - popped);
                }
            });
        state.SetIterationTime(seconds_since(start));
        check_output(state, engine, workload);
    }
    match.report(state, "match");
    engine_only.report(state, "engine");
}

template <typename Number>
Number parse_positive(std::string_view flag, std::string_view text) {
    Number value{};
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size() || value <= 0) {
        throw std::invalid_argument(std::string(flag) + " needs a positive whole number");
    }
    return value;
}

// Reads what is left of the arguments once Google Benchmark has taken its own.
Options parse_options(int argc, char** argv) {
    constexpr std::string_view kRecords = "--records=";
    constexpr std::string_view kRate = "--rate=";
    Options options;
    for (const std::string_view argument : std::vector<std::string_view>(argv + 1, argv + argc)) {
        if (argument.starts_with(kRecords)) {
            options.max_records =
                parse_positive<std::size_t>(kRecords, argument.substr(kRecords.size()));
        } else if (argument.starts_with(kRate)) {
            options.commands_per_second =
                parse_positive<std::int64_t>(kRate, argument.substr(kRate.size()));
        } else if (argument.starts_with("-") || !options.tape.empty()) {
            throw std::invalid_argument("Unexpected argument " + std::string(argument));
        } else {
            options.tape = argument;
        }
    }
    if (options.tape.empty()) {
        throw std::invalid_argument("Name the Tape directory to replay");
    }
    return options;
}

void describe_run(const Options& options, const Workload& market, const Workload& orders) {
    for (const auto& [name, value] : meridian::benchmarks::run_environment()) {
        benchmark::AddCustomContext(name, value);
    }
    benchmark::AddCustomContext("tape", options.tape.lexically_normal().string());
    benchmark::AddCustomContext("records", std::to_string(market.commands.size()));
    benchmark::AddCustomContext("latency_orders",
                                std::to_string(orders.commands.size() - market.commands.size()));
    benchmark::AddCustomContext("latency_commands_per_second",
                                std::to_string(options.commands_per_second));
    benchmark::AddCustomContext("queue_capacity", std::to_string(kQueueCapacity));
}

void run(const Options& options) {
    const auto market = meridian::benchmarks::market_workload(options.tape, options.max_records);
    const auto orders = meridian::benchmarks::with_orders(market);
    describe_run(options, market, orders);

    const auto add = [](const std::string& name, auto function) {
        return benchmark::RegisterBenchmark(name, std::move(function))
            ->UseManualTime()
            ->Unit(benchmark::kMillisecond);
    };
    add("ReplayThroughput/SpscRing", [&](benchmark::State& state) {
        queue_throughput<SpscRing<Command>>(state, market);
    });
    add("ReplayThroughput/MutexQueue", [&](benchmark::State& state) {
        queue_throughput<MutexQueue<Command>>(state, market);
    });
    add("ReplayThroughput/OneThread",
        [&](benchmark::State& state) { one_thread_throughput(state, market); });
    add("ReplayThroughput/OneThreadFromTape",
        [&](benchmark::State& state) { tape_throughput(state, options.tape, market); });
    std::map<std::string, LiveWorkload> live;
    for (const auto& symbol : meridian::benchmarks::kSymbols) {
        live.emplace(symbol, meridian::benchmarks::live_workload(options.tape, market, {symbol}));
    }
    live.emplace("AllSymbols", meridian::benchmarks::live_workload(options.tape, market,
                                                                 meridian::benchmarks::kSymbols));
    for (const auto& [name, workload] : live) {
        add("LiveThroughput/" + name,
            [&workload](benchmark::State& state) { live_throughput(state, workload); });
    }
    add("MatchLatency/SpscRing", [&](benchmark::State& state) {
        match_latency<SpscRing<Command>>(state, orders, options.commands_per_second);
    })->Iterations(1);
    add("MatchLatency/MutexQueue", [&](benchmark::State& state) {
        match_latency<MutexQueue<Command>>(state, orders, options.commands_per_second);
    })->Iterations(1);
    benchmark::RunSpecifiedBenchmarks();
}

}  // namespace

int main(int argc, char** argv) {
    benchmark::Initialize(&argc, argv);
    try {
        run(parse_options(argc, argv));
    } catch (const std::exception& error) {
        std::cerr << "error: " << error.what()
                  << "\nusage: meridian_benchmarks <tape directory> [--records=N] [--rate=N]"
                     " [--benchmark_...]\n";
        return EXIT_FAILURE;
    }
    benchmark::Shutdown();
    return EXIT_SUCCESS;
}
