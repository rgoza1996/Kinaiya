cmake_minimum_required(VERSION 3.16)
project(kinaiya_native_windows LANGUAGES CXX RC)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

if(MSVC)
  set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")
endif()

add_definitions(
  -DUNICODE
  -D_UNICODE
  -DNOMINMAX
  -DWIN32_LEAN_AND_MEAN
  -D_WIN32_WINNT=0x0A00
  -DNTDDI_VERSION=0x0A00000B
)

set(RUNNER_DIR "${CMAKE_CURRENT_SOURCE_DIR}/../../apps/kinaiya_flutter/windows/runner")

set(KINAIYA_SETUP_CORE_SOURCES
  "setup_json.cpp"
  "setup_archive.cpp"
  "setup_preflight.cpp"
  "setup_release.cpp"
  "setup_install.cpp"
  "${RUNNER_DIR}/kinaiya_win_security.cpp"
  "${RUNNER_DIR}/kinaiya_distribution.cpp"
)

add_library(kinaiya_setup_core STATIC ${KINAIYA_SETUP_CORE_SOURCES})
target_include_directories(kinaiya_setup_core PUBLIC
  "${CMAKE_CURRENT_SOURCE_DIR}"
  "${RUNNER_DIR}"
)

if(MSVC)
  target_compile_options(kinaiya_setup_core PRIVATE /W4 /WX /wd4100 /EHsc /utf-8)
else()
  target_compile_options(kinaiya_setup_core PRIVATE -Wall -Wextra -Wpedantic -Werror)
endif()

target_link_libraries(kinaiya_setup_core PUBLIC
  advapi32
  bcrypt
  ole32
  shell32
  userenv
  uuid
  winhttp
)

if(MINGW AND CMAKE_CXX_COMPILER_ID STREQUAL "GNU")
  execute_process(
    COMMAND "${CMAKE_CXX_COMPILER}" -dumpspecs
    OUTPUT_VARIABLE KINAIYA_GCC_SPECS
    RESULT_VARIABLE KINAIYA_GCC_SPECS_RC
    ERROR_QUIET
  )
  if(KINAIYA_GCC_SPECS_RC EQUAL 0 AND KINAIYA_GCC_SPECS MATCHES "\\*endfile:\r?\n([^\r\n]+)")
    set(_endfile_line "${CMAKE_MATCH_1}")
    string(REPLACE "%{!shared:%:if-exists(default-manifest.o%s)}" "" _endfile_line "${_endfile_line}")
    file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/mingw_no_default_manifest.specs" "*endfile:\n${_endfile_line}\n")
    set(KINAIYA_MINGW_MANIFEST_LINK_OPTION "-specs=${CMAKE_CURRENT_BINARY_DIR}/mingw_no_default_manifest.specs")
  endif()
endif()

# 1. kinaiya-setup.exe (Win32 GUI subsystem installer, setup wizard & maintenance tool)
add_executable(kinaiya_setup WIN32
  "setup_main.cpp"
  "setup_wizard_ui.cpp"
  "setup.rc"
)
set_target_properties(kinaiya_setup PROPERTIES OUTPUT_NAME "kinaiya-setup")
target_link_libraries(kinaiya_setup PRIVATE
  kinaiya_setup_core
  comctl32
  comdlg32
  dwmapi
  gdi32
  gdiplus
  shlwapi
  user32
  uxtheme
)
if(MSVC)
  target_compile_options(kinaiya_setup PRIVATE /W4 /WX /wd4100 /EHsc /utf-8)
  target_link_options(kinaiya_setup PRIVATE /MANIFEST:NO)
else()
  target_compile_options(kinaiya_setup PRIVATE -Wall -Wextra -Wpedantic -Werror)
  target_link_options(kinaiya_setup PRIVATE -static -static-libgcc -static-libstdc++ ${KINAIYA_MINGW_MANIFEST_LINK_OPTION})
endif()

# 2. kinaiya-desktop.exe (Tiny Win32 GUI generation launcher, zero console flash)
add_executable(kinaiya_desktop WIN32
  "desktop_launcher_main.cpp"
  "setup_json.cpp"
  "${RUNNER_DIR}/kinaiya_win_security.cpp"
  "desktop_launcher.rc"
)
set_target_properties(kinaiya_desktop PROPERTIES OUTPUT_NAME "kinaiya-desktop")
target_include_directories(kinaiya_desktop PRIVATE
  "${CMAKE_CURRENT_SOURCE_DIR}"
  "${RUNNER_DIR}"
)
target_link_libraries(kinaiya_desktop PRIVATE
  advapi32
  ole32
  shell32
  user32
  uuid
)
if(MSVC)
  target_compile_options(kinaiya_desktop PRIVATE /W4 /WX /wd4100 /EHsc /utf-8)
  target_link_options(kinaiya_desktop PRIVATE /MANIFEST:NO)
else()
  target_compile_options(kinaiya_desktop PRIVATE -Wall -Wextra -Wpedantic -Werror)
  target_link_options(kinaiya_desktop PRIVATE -static -static-libgcc -static-libstdc++ ${KINAIYA_MINGW_MANIFEST_LINK_OPTION})
endif()

# 3. kinaiya_setup_tests.exe (CTest unit & security verification binary)
add_executable(kinaiya_setup_tests
  "tests/setup_tests.cpp"
)
target_link_libraries(kinaiya_setup_tests PRIVATE
  kinaiya_setup_core
  user32
)
if(MSVC)
  target_compile_options(kinaiya_setup_tests PRIVATE /W4 /WX /wd4100 /EHsc /utf-8)
else()
  target_compile_options(kinaiya_setup_tests PRIVATE -Wall -Wextra -Wpedantic -Werror)
  target_link_options(kinaiya_setup_tests PRIVATE -static -static-libgcc -static-libstdc++)
endif()

enable_testing()
add_test(NAME kinaiya_setup_tests COMMAND kinaiya_setup_tests)
