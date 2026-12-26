// Python.h (via nanobind) must precede any standard header.
#include <nanobind/nanobind.h>
#include <nanobind/stl/filesystem.h>
#include <nanobind/stl/optional.h>
#include <nanobind/stl/string.h>
#include <nanobind/stl/tuple.h>

#include <cstdint>
#include <exception>
#include <filesystem>
#include <optional>
#include <stdexcept>
#include <tuple>

#include "engine_bindings.hpp"
#include "meridian/core.hpp"
#include "meridian/tape/reader.hpp"

namespace nb = nanobind;

namespace {

using meridian::tape::TapeReader;

TapeReader open_reader(const std::filesystem::path& directory,
                       std::optional<std::uint64_t> from_offset,
                       std::optional<std::int64_t> from_timestamp_ns) {
    if (from_offset && from_timestamp_ns) {
        throw std::invalid_argument("Seek by from_offset or from_timestamp_ns, not both");
    }
    if (from_offset) {
        return TapeReader::from_offset(directory, *from_offset);
    }
    if (from_timestamp_ns) {
        return TapeReader::from_timestamp(directory, *from_timestamp_ns);
    }
    return TapeReader::from_start(directory);
}

std::tuple<std::uint64_t, std::int64_t, std::uint16_t, nb::bytes> next_record(TapeReader& reader) {
    const auto record = reader.next();
    if (!record) {
        throw nb::stop_iteration();
    }
    return {record->offset, record->timestamp_ns, record->record_type,
            nb::bytes(record->payload.data(), record->payload.size())};
}

// OSError picks the subclass from errno, so a missing Tape raises FileNotFoundError as in Python.
void translate_filesystem_error(const std::exception_ptr& exception, void* /*payload*/) {
    try {
        std::rethrow_exception(exception);
    } catch (const std::filesystem::filesystem_error& error) {
        const nb::object os_error = nb::handle(PyExc_OSError)(
            error.code().value(), error.code().message(), error.path1().string());
        PyErr_SetObject(reinterpret_cast<PyObject*>(Py_TYPE(os_error.ptr())), os_error.ptr());
    }
}

}  // namespace

NB_MODULE(_core, m) {
    m.doc() = "Meridian native module.";
    m.def("add", &meridian::add, nb::arg("a"), nb::arg("b"), "Add two integers.");

    // Subclassing the Python error lets one except clause catch either reader's.
    const nb::object python_corrupt_error =
        nb::module_::import_("meridian.tape").attr("TapeCorruptError");
    nb::exception<meridian::tape::TapeCorruptError>(m, "TapeCorruptError", python_corrupt_error);
    nb::register_exception_translator(&translate_filesystem_error);

    nb::class_<TapeReader>(m, "TapeReader",
                           "Stream a Tape directory's records through the C++ reader the engine "
                           "uses, as (offset, timestamp_ns, record_type, payload) tuples.\n\n"
                           "Returns the records meridian.tape.read_tape returns, seeks the same "
                           "way and stops at a torn tail in the same place.")
        .def(
            "__init__",
            [](TapeReader* self, const std::filesystem::path& directory,
               std::optional<std::uint64_t> from_offset,
               std::optional<std::int64_t> from_timestamp_ns) {
                new (self) TapeReader(open_reader(directory, from_offset, from_timestamp_ns));
            },
            nb::arg("directory"), nb::kw_only(), nb::arg("from_offset") = nb::none(),
            nb::arg("from_timestamp_ns") = nb::none(),
            // The path caster's own stub name leaves os.PathLike unparameterized for mypy.
            nb::sig("def __init__(self, directory: str | os.PathLike[str], *, "
                    "from_offset: int | None = None, from_timestamp_ns: int | None = None) "
                    "-> None"))
        .def(
            "__iter__", [](TapeReader& self) -> TapeReader& { return self; },
            nb::rv_policy::reference)
        .def("__next__", &next_record);

    meridian::bindings::bind_engine(m);
    meridian::bindings::bind_live_engine(m);
}
