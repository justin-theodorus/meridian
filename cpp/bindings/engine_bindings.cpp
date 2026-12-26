#include "engine_bindings.hpp"

#include <nanobind/make_iterator.h>
#include <nanobind/operators.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/variant.h>
#include <nanobind/stl/vector.h>

#include <concepts>
#include <cstddef>
#include <cstdint>
#include <iterator>
#include <string>
#include <type_traits>
#include <utility>
#include <vector>

#include "meridian/engine/engine.hpp"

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
                "A limit order that rests until filled (GTC). Price and quantity are in units of "
                "1e-8.",
                Field{"symbol", &SubmitOrder::symbol}, Field{"side", &SubmitOrder::side},
                Field{"price", &SubmitOrder::price}, Field{"quantity", &SubmitOrder::quantity})
        .def(nb::init<std::string, Side, Price, Quantity>(), nb::kw_only(), nb::arg("symbol"),
             nb::arg("side"), nb::arg("price"), nb::arg("quantity"));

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
                "An order entered the book. Its ID is its submit's Tape offset.",
                Field{"order_id", &OrderAccepted::order_id},
                Field{"symbol", &OrderAccepted::symbol}, Field{"side", &OrderAccepted::side},
                Field{"price", &OrderAccepted::price},
                Field{"quantity", &OrderAccepted::quantity});

    bind_struct(m, "OrderFilled",
                "One order's side of a match. remaining is what the order still has open.",
                Field{"fill_id", &OrderFilled::fill_id}, Field{"order_id", &OrderFilled::order_id},
                Field{"symbol", &OrderFilled::symbol}, Field{"side", &OrderFilled::side},
                Field{"price", &OrderFilled::price}, Field{"quantity", &OrderFilled::quantity},
                Field{"remaining", &OrderFilled::remaining});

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

}  // namespace

void bind_engine(nb::module_& m) {
    nb::enum_<Side>(m, "Side").value("BUY", Side::Buy).value("SELL", Side::Sell);
    bind_commands(m);
    bind_events(m);

    nb::class_<Engine>(m, "Engine",
                       "The Simulator's matching core, with one book per symbol. The same commands "
                       "always produce the same events and output hash.")
        .def(nb::init<>())
        .def(
            "process",
            [](Engine& engine, const Command& command) {
                const auto events = engine.process(command);
                return EventBatch{{events.begin(), events.end()}};
            },
            nb::arg("command"),
            "Apply one command and return the events it caused.\n\n"
            "Raises ValueError, leaving the engine unchanged, when the engine refuses the command.")
        .def_prop_ro("output_hash", &Engine::output_hash,
                     "Hash of every event emitted so far, in order. Equal on every platform.");
}

}  // namespace meridian::bindings
