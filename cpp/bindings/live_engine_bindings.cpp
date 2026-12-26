#include "engine_bindings.hpp"

#include <nanobind/stl/filesystem.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/variant.h>

#include <unistd.h>

#include <cstdint>
#include <filesystem>
#include <string>
#include <utility>

#include "meridian/engine/live_engine.hpp"

namespace nb = nanobind;

namespace meridian::bindings {
namespace {

using engine::LiveEngine;

nb::list recovered_orders(const LiveEngine& live_engine) {
    nb::list records;
    for (const auto& record : live_engine.recovered_orders()) {
        records.append(nb::make_tuple(record.tape_offset, record.record_type,
                                      nb::bytes(record.payload.data(), record.payload.size())));
    }
    return records;
}

nb::list take_events(LiveEngine& live_engine) {
    nb::list events;
    for (auto& event : live_engine.take_events()) {
        events.append(
            nb::make_tuple(event.tape_offset, event.timestamp_ns, std::move(event.event)));
    }
    return events;
}

nb::dict progress(const LiveEngine& live_engine) {
    nb::dict by_symbol;
    for (const auto& [symbol, progress] : live_engine.progress()) {
        by_symbol[symbol.c_str()] = nb::make_tuple(progress.matched_to, progress.output_hash);
    }
    return by_symbol;
}

}  // namespace

void bind_live_engine(nb::module_& m) {
    nb::class_<LiveEngine>(
        m, "LiveEngine",
        "The live Simulator's engines, one per symbol on its own thread, each fed Tape records "
        "through a lock-free ring.\n\n"
        "Starts by replaying the Tape in directory, which repeats every event it ever emitted. "
        "Append each record to the Tape before pushing it. Call it from one thread.")
        .def(
            "__init__",
            [](LiveEngine* self, const std::filesystem::path& directory, int wake_fd) {
                const nb::gil_scoped_release released;
                new (self) LiveEngine(directory, [wake_fd] {
                    // A full pipe already has a wake-up in it, so a failed write loses nothing.
                    [[maybe_unused]] const auto written = ::write(wake_fd, "", 1);
                });
            },
            nb::arg("directory"), nb::arg("wake_fd"),
            nb::sig("def __init__(self, directory: str | os.PathLike[str], wake_fd: int) -> None"),
            "wake_fd is a non-blocking file descriptor that gets a byte whenever take_events has "
            "something new. Keep it open until stop() returns.")
        .def_prop_ro("recovered_orders", &recovered_orders,
                     nb::sig("def recovered_orders(self) -> list[tuple[int, int, bytes]]"),
                     "The order commands found on the Tape, as (offset, record_type, payload).")
        .def_prop_ro("queue_model", &LiveEngine::queue_model,
                     "The Queue model the Tape names in its first record, or PROPORTIONAL.")
        .def(
            "push",
            [](LiveEngine& self, std::uint64_t offset, std::int64_t timestamp_ns,
               std::uint16_t record_type, const nb::bytes& payload) {
                engine::LiveRecord record{offset, timestamp_ns, record_type,
                                          std::string(payload.c_str(), payload.size())};
                const nb::gil_scoped_release released;
                self.push(std::move(record));
            },
            nb::arg("offset"), nb::arg("timestamp_ns"), nb::arg("record_type"), nb::arg("payload"),
            "Hand the record after the last one on the Tape to its symbol's engine, waiting while "
            "that engine's ring is full.")
        .def("take_events", &take_events,
             nb::sig("def take_events(self) -> list[tuple[int, int, OrderAccepted | OrderFilled | "
                     "OrderCanceled | CancelRejected | OrderExpired | OrderRejected]]"),
             "Everything that happened to orders since the last call, as (offset, timestamp_ns, "
             "event) with the offset and timestamp of the record that caused it.\n\n"
             "In Tape order across all symbols, so an event waits until every engine has matched "
             "the records before it. Raises the failure that stopped an engine, if one did.")
        .def("top_of_book", &LiveEngine::top_of_book, nb::arg("symbol"),
             "The best bid and ask of Market liquidity as last known, both None before there are "
             "any.")
        .def_prop_ro("matched_to", &LiveEngine::matched_to,
                     "The Tape offset below which every record is matched, whatever its symbol.")
        .def_prop_ro("progress", &progress,
                     nb::sig("def progress(self) -> dict[str, tuple[int, int]]"),
                     "For each symbol that has had a record, the Tape offset below which every "
                     "record of it is matched, and the hash of every event its engine emitted.")
        .def("stop", &LiveEngine::stop, nb::call_guard<nb::gil_scoped_release>(),
             "Process what was pushed and end the threads. Safe to repeat.");
}

}  // namespace meridian::bindings
