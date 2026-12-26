cmake_minimum_required(VERSION 3.27)
project(meridian LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)

option(MERIDIAN_WERROR "Treat compiler warnings as errors" ON)
option(MERIDIAN_BUILD_TESTS "Build the C++ unit tests" OFF)
option(MERIDIAN_BUILD_BENCHMARKS "Build the engine benchmarks" OFF)

add_library(meridian_warnings INTERFACE)
target_compile_options(meridian_warnings INTERFACE
  -Wall -Wextra -Wpedantic -Wconversion -Wsign-conversion -Wshadow
  $<$<BOOL:${MERIDIAN_WERROR}>:-Werror>)

# Inflates compressed Tape segments and checks record CRCs.
find_package(ZLIB REQUIRED)
# The live engine runs on its own thread.
find_package(Threads REQUIRED)

add_subdirectory(cpp)

if(SKBUILD)
  add_subdirectory(cpp/bindings)
endif()

if(MERIDIAN_BUILD_TESTS)
  enable_testing()
  add_subdirectory(cpp/tests)
endif()

if(MERIDIAN_BUILD_BENCHMARKS)
  add_subdirectory(cpp/benchmarks)
endif()
