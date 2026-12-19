#include "meridian/core.hpp"

#include <nanobind/nanobind.h>

namespace nb = nanobind;

NB_MODULE(_core, m) {
    m.doc() = "Meridian native module.";
    m.def("add", &meridian::add, nb::arg("a"), nb::arg("b"), "Add two integers.");
}
