find_package(Python REQUIRED COMPONENTS Interpreter Development.Module)
find_package(nanobind CONFIG REQUIRED)

nanobind_add_module(_core NB_STATIC core_module.cpp)
target_link_libraries(_core PRIVATE meridian_core meridian_warnings)

install(TARGETS _core LIBRARY DESTINATION meridian)
