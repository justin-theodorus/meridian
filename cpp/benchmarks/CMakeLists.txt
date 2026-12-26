include(FetchContent)
FetchContent_Declare(
  googlebenchmark
  URL https://github.com/google/benchmark/archive/refs/tags/v1.10.0.tar.gz
  URL_HASH SHA256=acc5c7c0fbed855c4aaa2d7c3c36fb82b0c15c28f4e151e3f679c2fc0aa404af
  DOWNLOAD_EXTRACT_TIMESTAMP ON
  SYSTEM)
FetchContent_Declare(
  hdr_histogram
  URL https://github.com/HdrHistogram/HdrHistogram_c/archive/refs/tags/0.12.1.tar.gz
  URL_HASH SHA256=b2cff564b49f900e7f951c95428100a4aed36561703237ffc5e41b4843d804ce
  DOWNLOAD_EXTRACT_TIMESTAMP ON
  SYSTEM)
set(BENCHMARK_ENABLE_TESTING OFF CACHE BOOL "" FORCE)
set(BENCHMARK_ENABLE_INSTALL OFF CACHE BOOL "" FORCE)
set(HDR_HISTOGRAM_CORE_ONLY ON CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(googlebenchmark hdr_histogram)

find_package(Threads REQUIRED)

add_executable(meridian_benchmarks main.cpp run_environment.cpp workload.cpp)
target_link_libraries(meridian_benchmarks PRIVATE
  meridian_core meridian_warnings Threads::Threads benchmark::benchmark
  hdr_histogram::hdr_histogram_core_static)

string(TOUPPER "${CMAKE_BUILD_TYPE}" build_type)
string(STRIP "${CMAKE_CXX_FLAGS} ${CMAKE_CXX_FLAGS_${build_type}} -std=c++${CMAKE_CXX_STANDARD}"
  build_flags)
target_compile_definitions(meridian_benchmarks PRIVATE
  MERIDIAN_COMPILER="${CMAKE_CXX_COMPILER_ID} ${CMAKE_CXX_COMPILER_VERSION}"
  MERIDIAN_BUILD_TYPE="${CMAKE_BUILD_TYPE}"
  MERIDIAN_BUILD_FLAGS="${build_flags}")
