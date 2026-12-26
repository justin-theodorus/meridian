#pragma once

// Python.h (via nanobind) must precede any standard header.
#include <nanobind/nanobind.h>

namespace meridian::bindings {

void bind_engine(nanobind::module_& m);

}  // namespace meridian::bindings
