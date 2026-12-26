#include "engine_bindings.hpp"

#include <nanobind/make_iterator.h>
#include <nanobind/operators.h>
#include <nanobind/stl/filesystem.h>
#include <nanobind/stl/optional.h>
#include <nanobind/stl/set.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/variant.h>
#include <nanobind/stl/vector.h>

#include <concepts>
#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <iterator>
#include <optional>
#include <set>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <utility>
#include <variant>
#include <vector>

#include "meridian/engine/engine.hpp"
#include "meridian/engine/lockstep.hpp"

namespace nb = nanobind;

namespace nanobind::detail {

// The engine's single-integer types are plain ints in Python, so reading a field makes no wrapper.
template <typename Strong, auto Member>
struct IntegerCaster {
    using Integer = std::remove_cvref_t<decltype(std::declval<Strong>().*Member)>;
    using Inner = make_caster<Integer>;
    NB_TYPE_CASTER(Strong, Inner::Name)

    bool from_python(handle source, std::uint32_t flags, cleanup_list* cleanup) noexcept {
        Inner inner;
        if (!inner.from_python(source, flags, cleanup)) {
            return false;
        }
        value.*Member = inner.value;
        return true;
    }

    static handle from_cpp(const Strong& source, rv_policy policy, cleanup_list* cleanup) noexcept {
        return Inner::from_cpp(source.*Member, policy, cleanup);
    }
};

template <>
struct type_caster<meridian::engine::Price>
    : IntegerCaster<meridian::engine::Price, &meridian::engine::Price::units> {};
template <>
struct type_caster<meridian::engine::Quantity>
    : IntegerCaster<meridian::engine::Quantity, &meridian::engine::Quantity::units> {};
template <>
struct type_caster<meridian::engine::Amount>
    : IntegerCaster<meridian::engine::Amount, &meridian::engine::Amount::units> {};
template <>
struct type_caster<meridian::engine::OrderId>
    : IntegerCaster<meridian::engine::OrderId, &meridian::engine::OrderId::tape_offset> {};

}  // namespace nanobind::detail

namespace meridian::bindings {
namespace {

using namespace meridian::engine;

template <typename Struct, typename Type>
struct Field {
    const char* name;
    Type Struct::* member;
};

// Binds a message like a frozen dataclass: read-only fields, a repr and, when the C++ type
// compares, equality with a matching hash.
template <typename Struct, typename... Types>
nb::class_<Struct> bind_struct(nb::module_& m, const char* name, const char* doc,
                               Field<Struct, Types>... fields) {
    nb::class_<Struct> cls(m, name, nb::is_final(), doc);
    (cls.def_ro(fields.name, fields.member), ...);
    cls.def("__repr__", [name, names = std::vector<const char*>{fields.name...}](nb::handle self) {
        std::string text = std::string(name) + "(";
        const char* separator = "";
        for (const char* field : names) {
            text += std::string(separator) + field + "=" + nb::repr(self.attr(field)).c_str();
            separator = ", ";
        }
        return text + ")";
    });
    if constexpr (std::equality_comparable<Struct>) {
        // nanobind types the operand as Struct, which mypy rejects as narrower than object's.
        cls.def(nb::self == nb::self, nb::sig("def __eq__(self, other: object, /) -> bool"));
        cls.def("__hash__", [fields...](const Struct& self) {
            return nb::hash(nb::make_tuple(self.*fields.member...));
        });
    }
    return cls;
}

// One command's events, copied out of the engine as C++ values. Each becomes a Python object only
// when it is read.
struct EventBatch {
    std::vector<Event> events;

    [[nodiscard]] const Event& at(std::ptrdiff_t index) const {
        const auto size = std::ssize(events);
        const auto position = index < 0 ? index + size : index;
        if (position < 0 || position >= size) {
            throw nb::index_error("EventBatch index out of range");
        }
        return events[static_cast<std::size_t>(position)];
    }
};

void bind_commands(nb::module_& m) {
    bind_struct(m, "SubmitOrder",
                "An order. A price of None makes it a market order, which must be IOC. Price and "
                "quantity are in units of 1e-8.",
                Field{"symbol", &SubmitOrder::symbol}, Field{"side", &SubmitOrder::side},
                Field{"price", &SubmitOrder::price}, Field{"quantity", &SubmitOrder::quantity},
                Field{"time_in_force", &SubmitOrder::time_in_force})
        .def(nb::init<std::string, Side, std::optional<Price>, Quantity, TimeInForce>(),
             nb::kw_only(), nb::arg("symbol"), nb::arg("side"), nb::arg("price").none(),
             nb::arg("quantity"), nb::arg("time_in_force") = TimeInForce::GoodTillCanceled);

    bind_struct(m, "CancelOrder", "Takes what is left of a resting order out of the book.",
                Field{"symbol", &CancelOrder::symbol}, Field{"order_id", &CancelOrder::order_id})
        .def(nb::init<std::string, OrderId>(), nb::kw_only(), nb::arg("symbol"),
             nb::arg("order_id"));

    bind_struct(m, "PriceLevel",
                "Market liquidity at one price. size is the absolute size resting there; zero "
                "removes the level. Price and size are in units of 1e-8.",
                Field{"side", &PriceLevel::side}, Field{"price", &PriceLevel::price},
                Field{"size", &PriceLevel::size})
        .def(nb::init<Side, Price, Quantity>(), nb::kw_only(), nb::arg("side"), nb::arg("price"),
             nb::arg("size"));

    bind_struct(m, "BookSnapshot",
                "The whole of a symbol's Market liquidity, replacing whatever was known before.",
                Field{"symbol", &BookSnapshot::symbol}, Field{"levels", &BookSnapshot::levels})
        .def(nb::init<std::string, std::vector<PriceLevel>>(), nb::kw_only(), nb::arg("symbol"),
             nb::arg("levels"));

    bind_struct(m, "BookUpdate", "The levels of a symbol's Market liquidity that changed.",
                Field{"symbol", &BookUpdate::symbol}, Field{"levels", &BookUpdate::levels})
        .def(nb::init<std::string, std::vector<PriceLevel>>(), nb::kw_only(), nb::arg("symbol"),
             nb::arg("levels"));

    bind_struct(m, "Trade",
                "A trade the Venue reported. Submit it before the update that shows it. Price and "
                "size are in units of 1e-8.",
                Field{"symbol", &Trade::symbol}, Field{"aggressor", &Trade::aggressor},
                Field{"price", &Trade::price}, Field{"size", &Trade::size})
        .def(nb::init<std::string, Side, Price, Quantity>(), nb::kw_only(), nb::arg("symbol"),
             nb::arg("aggressor"), nb::arg("price"), nb::arg("size"));

    bind_struct(m, "Command",
                "One engine input. Every command needs its own, increasing Tape offset.",
                Field{"tape_offset", &Command::tape_offset}, Field{"action", &Command::action})
        .def(nb::init<std::uint64_t, decltype(Command::action)>(), nb::arg("tape_offset"),
             nb::arg("action"));
}

void bind_events(nb::module_& m) {
    bind_struct(m, "FillId",
                "Identifies a fill by the Tape offset of the command that caused it and its "
                "position among that command's fills. Stable across replays.",
                Field{"tape_offset", &FillId::tape_offset}, Field{"index", &FillId::index})
        .def(nb::init<std::uint64_t, std::uint32_t>(), nb::arg("tape_offset"), nb::arg("index"));

    bind_struct(m, "OrderAccepted",
                "An order was valid and matched. Its ID is its submit's Tape offset. price is None "
                "for a market order. queue_model is the run's.",
                Field{"order_id", &OrderAccepted::order_id},
                Field{"symbol", &OrderAccepted::symbol}, Field{"side", &OrderAccepted::side},
                Field{"price", &OrderAccepted::price},
                Field{"quantity", &OrderAccepted::quantity},
                Field{"time_in_force", &OrderAccepted::time_in_force},
                Field{"queue_model", &OrderAccepted::queue_model});

    bind_struct(m, "OrderFilled",
                "One order's side of a match. remaining is what the order still has open. fee is "
                "in units of 1e-8 of the symbol's Quote asset.",
                Field{"fill_id", &OrderFilled::fill_id}, Field{"order_id", &OrderFilled::order_id},
                Field{"symbol", &OrderFilled::symbol}, Field{"side", &OrderFilled::side},
                Field{"price", &OrderFilled::price}, Field{"quantity", &OrderFilled::quantity},
                Field{"remaining", &OrderFilled::remaining}, Field{"fee", &OrderFilled::fee})
        .def(nb::init<FillId, OrderId, std::string, Side, Price, Quantity, Quantity, Amount>(),
             nb::kw_only(), nb::arg("fill_id"), nb::arg("order_id"), nb::arg("symbol"),
             nb::arg("side"), nb::arg("price"), nb::arg("quantity"), nb::arg("remaining"),
             nb::arg("fee") = Amount{});

    bind_struct(m, "TopOfBookChanged",
                "The best bid or ask of a symbol's Market liquidity changed its price or size. A "
                "side without Market liquidity is None.",
                Field{"symbol", &TopOfBookChanged::symbol}, Field{"bid", &TopOfBookChanged::bid},
                Field{"ask", &TopOfBookChanged::ask})
        .def(nb::init<std::string, std::optional<PriceLevel>, std::optional<PriceLevel>>(),
             nb::kw_only(), nb::arg("symbol"), nb::arg("bid").none(), nb::arg("ask").none());

    bind_struct(m, "OrderCanceled",
                "An order left the book on request. remaining is what was still open.",
                Field{"order_id", &OrderCanceled::order_id},
                Field{"symbol", &OrderCanceled::symbol},
                Field{"remaining", &OrderCanceled::remaining});

    bind_struct(m, "CancelRejected", "The order was not canceled. order_id is that order's.",
                Field{"order_id", &CancelRejected::order_id},
                Field{"symbol", &CancelRejected::symbol}, Field{"reason", &CancelRejected::reason});

    bind_struct(m, "OrderExpired",
                "What an IOC order could not fill on arrival ended. remaining is how much that "
                "was, never zero.",
                Field{"order_id", &OrderExpired::order_id}, Field{"symbol", &OrderExpired::symbol},
                Field{"remaining", &OrderExpired::remaining});

    bind_struct(m, "OrderRejected",
                "An invalid submit, which did nothing. order_id is its Tape offset.",
                Field{"order_id", &OrderRejected::order_id},
                Field{"symbol", &OrderRejected::symbol}, Field{"reason", &OrderRejected::reason});

    nb::class_<EventBatch>(m, "EventBatch", nb::is_final(),
                           "The events one command caused, in order. Each becomes a Python object "
                           "only when it is read.")
        .def("__len__", [](const EventBatch& batch) { return batch.events.size(); })
        .def("__getitem__", &EventBatch::at, nb::arg("index"), nb::rv_policy::copy)
        .def(
            "__iter__",
            [](const EventBatch& batch) {
                return nb::make_iterator(nb::type<EventBatch>(), "Iterator", batch.events.begin(),
                                         batch.events.end());
            },
            nb::keep_alive<0, 1>());
}

std::optional<TapePosition> tape_position(std::optional<std::uint64_t> offset,
                                          std::optional<std::int64_t> timestamp_ns) {
    if (offset && timestamp_ns) {
        throw std::invalid_argument("Give each end of the range an offset or a timestamp, not both");
    }
    if (offset) {
        return TapeOffset{*offset};
    }
    if (timestamp_ns) {
        return TapeTimestamp{*timestamp_ns};
    }
    return std::nullopt;
}

void bind_lockstep(nb::module_& m) {
    nb::class_<LockstepUpdate>(m, "LockstepUpdate", nb::is_final(),
                               "What one Tape record did that the strategy has to react to.")
        .def_ro("timestamp_ns", &LockstepUpdate::timestamp_ns)
        .def_ro("fills", &LockstepUpdate::fills)
        .def_prop_ro(
            "tick",
            [](const LockstepUpdate& update) -> nb::object {
                if (const auto* trade = std::get_if<Trade>(&update.tick)) {
                    return nb::cast(*trade);
                }
                if (const auto* top = std::get_if<TopOfBookChanged>(&update.tick)) {
                    return nb::cast(*top);
                }
                return nb::none();
            },
            nb::sig("def tick(self) -> Trade | TopOfBookChanged | None"),
            "None when the record only filled orders and its kind is not subscribed to.");

    nb::class_<LockstepReplay>(
        m, "LockstepReplay",
        "Replays a Tape range through an engine one strategy trades on, on one thread, and stops "
        "only at records the strategy has to react to.\n\n"
        "Records and orders share one numbering, so an order ID here is not a Tape offset.")
        .def(
            "__init__",
            [](LockstepReplay* self, const std::filesystem::path& directory,
               const std::set<std::string>& symbols, bool trades, bool top_of_book,
               std::optional<std::uint64_t> from_offset,
               std::optional<std::int64_t> from_timestamp_ns,
               std::optional<std::uint64_t> until_offset,
               std::optional<std::int64_t> until_timestamp_ns, QueueModel queue_model,
               FeeRates fee_rates) {
                const TapeRange range{tape_position(from_offset, from_timestamp_ns),
                                      tape_position(until_offset, until_timestamp_ns)};
                new (self) LockstepReplay(directory, symbols, range,
                                          Subscription{trades, top_of_book}, queue_model, fee_rates);
            },
            nb::arg("directory"), nb::arg("symbols"), nb::kw_only(), nb::arg("trades") = true,
            nb::arg("top_of_book") = true, nb::arg("from_offset") = nb::none(),
            nb::arg("from_timestamp_ns") = nb::none(), nb::arg("until_offset") = nb::none(),
            nb::arg("until_timestamp_ns") = nb::none(),
            nb::arg("queue_model") = QueueModel::Proportional, nb::arg("fee_rates") = FeeRates{},
            nb::sig("def __init__(self, directory: str | os.PathLike[str], "
                    "symbols: collections.abc.Set[str], *, trades: bool = True, "
                    "top_of_book: bool = True, from_offset: int | None = None, "
                    "from_timestamp_ns: int | None = None, until_offset: int | None = None, "
                    "until_timestamp_ns: int | None = None, "
                    "queue_model: QueueModel = ..., fee_rates: FeeRates = ...) -> None"))
        .def("advance", &LockstepReplay::advance, nb::arg("deadline_ns"),
             "Process records up to and including the next one the strategy has to react to.\n\n"
             "Returns None when only records stamped at or after the deadline are left, or none.")
        .def(
            "submit",
            [](LockstepReplay& replay, const SubmitOrder& order) {
                return EventBatch{replay.submit(order)};
            },
            nb::arg("order"),
            "Submit an order right after the last processed record and return its events, which "
            "for an invalid order is a rejection.\n\n"
            "Raises ValueError when the symbol is not replayed or its book is out of sync.")
        .def("is_synced", &LockstepReplay::is_synced, nb::arg("symbol"),
             "False before the symbol's first snapshot and from a Gap to the next one.")
        .def("book_timestamp_ns", &LockstepReplay::book_timestamp_ns, nb::arg("symbol"),
             "When the symbol's book was last updated, or 0 before that.")
        .def("top_of_book", &LockstepReplay::top_of_book, nb::arg("symbol"), nb::rv_policy::copy,
             "The best bid and ask as last known, also while the book is out of sync.")
        .def_prop_ro("next_timestamp_ns", &LockstepReplay::next_timestamp_ns,
                     "The timestamp of the next record, or None once the range is through.")
        .def_prop_ro("last_tape_offset", &LockstepReplay::last_tape_offset,
                     "The Tape offset of the last processed record, warm-up included.")
        .def_prop_ro("last_timestamp_ns", &LockstepReplay::last_timestamp_ns,
                     "The timestamp of the last processed record, warm-up included.")
        .def_prop_ro("record_count", &LockstepReplay::record_count,
                     "Market records processed inside the range, so without the warm-up.")
        .def_prop_ro("gap_count", &LockstepReplay::gap_count, "Gaps inside the range.")
        .def_prop_ro("tape_hash", &LockstepReplay::tape_hash,
                     "Hash of the replayed symbols' records, final once the range is through.")
        .def_prop_ro("output_hash", &LockstepReplay::output_hash,
                     "The engine's output hash, final once the range is through.");
}

}  // namespace

void bind_engine(nb::module_& m) {
    nb::enum_<Side>(m, "Side").value("BUY", Side::Buy).value("SELL", Side::Sell);
    nb::enum_<QueueModel>(m, "QueueModel",
                          "How a price level that shrinks without a trade moves the Queue "
                          "estimates there.")
        .value("PROPORTIONAL", QueueModel::Proportional,
               "The estimates shrink in proportion to the level.")
        .value("PESSIMISTIC", QueueModel::Pessimistic, "Only trades move the estimates.");
    nb::enum_<TimeInForce>(m, "TimeInForce",
                           "What happens to the part of an order that cannot fill on arrival.")
        .value("GTC", TimeInForce::GoodTillCanceled, "It rests until it fills or is canceled.")
        .value("IOC", TimeInForce::ImmediateOrCancel, "It expires.");
    nb::enum_<RejectReason>(m, "RejectReason", "Why the engine rejected an order command.")
        .value("PRICE_NOT_POSITIVE", RejectReason::PriceNotPositive)
        .value("QUANTITY_NOT_POSITIVE", RejectReason::QuantityNotPositive)
        .value("MARKET_ORDER_MUST_BE_IOC", RejectReason::MarketOrderMustBeIoc,
               "A market order has no price to rest at.")
        .value("ORDER_NOT_OPEN", RejectReason::OrderNotOpen,
               "The order to cancel finished before or never existed.");
    bind_struct(m, "FeeRates",
                "What a fill costs, as a share of its value in units of 1e-8: 100_000 is 0.1 "
                "percent. An order pays taker for what fills on arrival and maker after that.",
                Field{"maker", &FeeRates::maker}, Field{"taker", &FeeRates::taker})
        .def(nb::init<std::int64_t, std::int64_t>(), nb::kw_only(), nb::arg("maker") = 0,
             nb::arg("taker") = 0);
    bind_commands(m);
    bind_events(m);
    bind_lockstep(m);

    nb::class_<Engine>(m, "Engine",
                       "The Simulator's matching core, with one book per symbol. The same commands "
                       "always produce the same events and output hash.")
        .def(nb::init<QueueModel, FeeRates>(), nb::arg("queue_model") = QueueModel::Proportional,
             nb::arg("fee_rates") = FeeRates{},
             nb::sig("def __init__(self, queue_model: QueueModel = ..., "
                     "fee_rates: FeeRates = ...) -> None"),
             "Raises ValueError for a fee rate below 0 or above 1.")
        .def(
            "process",
            [](Engine& engine, const Command& command) {
                const auto events = engine.process(command);
                return EventBatch{{events.begin(), events.end()}};
            },
            nb::arg("command"),
            "Apply one command and return the events it caused.\n\n"
            "An invalid order command gets a rejection. Raises ValueError, leaving the engine "
            "unchanged, for an invalid market event or a Tape offset that does not increase.")
        .def_prop_ro("output_hash", &Engine::output_hash,
                     "Hash of every event emitted so far, in order. Equal on every platform.");
}

}  // namespace meridian::bindings
