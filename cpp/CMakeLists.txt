add_library(meridian_core STATIC
  src/core.cpp
  src/engine/book.cpp
  src/engine/engine.cpp
  src/engine/engine_thread.cpp
  src/engine/live_engine.cpp
  src/engine/lockstep.cpp
  src/engine/market_records.cpp
  src/engine/order_records.cpp
  src/engine/output_hash.cpp
  src/engine/replay.cpp
  src/tape/format.cpp
  src/tape/reader.cpp
  src/tape/segment_streams.cpp
  src/tape/segments.cpp)
target_include_directories(meridian_core PUBLIC include PRIVATE src)
target_link_libraries(meridian_core PRIVATE meridian_warnings Threads::Threads ZLIB::ZLIB)
set_target_properties(meridian_core PROPERTIES POSITION_INDEPENDENT_CODE ON)
