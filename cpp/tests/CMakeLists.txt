include(FetchContent)
FetchContent_Declare(
  googletest
  URL https://github.com/google/googletest/releases/download/v1.18.0/googletest-1.18.0.tar.gz
  URL_HASH SHA256=6e3191c1455468b3fc35a417fb565c1c5071aee1b7e7f85e30cf48a98d37d8b5
  DOWNLOAD_EXTRACT_TIMESTAMP ON)
set(INSTALL_GTEST OFF CACHE BOOL "" FORCE)
FetchContent_MakeAvailable(googletest)

include(GoogleTest)

add_executable(meridian_tests
  core_test.cpp
  engine_fees_test.cpp
  engine_immediate_orders_test.cpp
  engine_market_test.cpp
  engine_replay_test.cpp
  engine_test.cpp
  engine_trace_test.cpp
  live_engine_test.cpp
  spsc_queue_test.cpp
  tape_files.cpp
  tape_reader_test.cpp)
target_link_libraries(meridian_tests PRIVATE meridian_core meridian_warnings ZLIB::ZLIB GTest::gmock GTest::gtest_main)
target_compile_definitions(meridian_tests PRIVATE
  MERIDIAN_ENGINE_TRACE="${PROJECT_SOURCE_DIR}/tests/engine_trace.txt")
gtest_discover_tests(meridian_tests)
