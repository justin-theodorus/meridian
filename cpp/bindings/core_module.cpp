// Python.h (via nanobind) must precede any standard header.
#include <nanobind/nanobind.h>

#include "meridian/core.hpp"

namespace nb = nanobind;

NB_MODULE(_core, m) {
    m.doc() = "Meridian native module.";
    m.def("add", &meridian::add, nb::arg("a"), nb::arg("b"), "Add two integers.");
}
