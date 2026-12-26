find_package(Python REQUIRED COMPONENTS Interpreter Development.Module)
find_package(nanobind CONFIG REQUIRED)

nanobind_add_module(_core NB_STATIC core_module.cpp engine_bindings.cpp live_engine_bindings.cpp)
# Consume nanobind and Python headers as system headers so our -Werror flags only judge our code.
set_target_properties(nanobind-static PROPERTIES SYSTEM ON)
target_link_libraries(_core PRIVATE meridian_core meridian_warnings)

install(TARGETS _core LIBRARY DESTINATION meridian)
