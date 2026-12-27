cmake_minimum_required(VERSION 3.14)
project(kinaiya_windows_tests LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_definitions(-DUNICODE -D_UNICODE)

set(RUNNER_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../runner")

add_executable(kinaiya_windows_tests
  "${CMAKE_CURRENT_SOURCE_DIR}/kinaiya_windows_tests.cpp"
  "${RUNNER_DIR}/kinaiya_win_security.cpp"
  "${RUNNER_DIR}/kinaiya_device_credential.cpp"
  "${RUNNER_DIR}/kinaiya_presentation_storage.cpp"
  "${RUNNER_DIR}/kinaiya_distribution.cpp"
  "${RUNNER_DIR}/kinaiya_host_bridge.cpp"
  "${RUNNER_DIR}/kinaiya_audio_core.cpp"
)

target_include_directories(kinaiya_windows_tests PRIVATE "${RUNNER_DIR}")

if(MSVC)
  target_compile_options(kinaiya_windows_tests PRIVATE /W4 /WX /wd4100 /EHsc)
else()
  target_compile_options(kinaiya_windows_tests PRIVATE -Wall -Wextra -Wpedantic -Werror)
endif()

target_link_libraries(kinaiya_windows_tests PRIVATE
  bcrypt
  crypt32
  advapi32
  ole32
  shell32
  uuid
  winhttp
  ws2_32
)

enable_testing()
add_test(NAME kinaiya_windows_tests COMMAND kinaiya_windows_tests)
