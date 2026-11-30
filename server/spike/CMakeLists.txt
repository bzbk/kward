cmake_minimum_required(VERSION 3.20)
project(kward-spike LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(PkgConfig REQUIRED)
pkg_check_modules(WAYLAND REQUIRED IMPORTED_TARGET wayland-client)
pkg_check_modules(GST REQUIRED IMPORTED_TARGET gstreamer-1.0)
pkg_check_modules(GST_APP REQUIRED IMPORTED_TARGET gstreamer-app-1.0)
find_package(Threads REQUIRED)
find_program(WAYLAND_SCANNER wayland-scanner REQUIRED)

set(PROTOCOL_XML ${CMAKE_CURRENT_SOURCE_DIR}/../protocol/zkde-screencast-unstable-v1.xml)
set(GENERATED_DIR ${CMAKE_CURRENT_BINARY_DIR}/generated)
set(PROTOCOL_HEADER ${GENERATED_DIR}/zkde-screencast-unstable-v1-client-protocol.h)
set(PROTOCOL_SOURCE ${GENERATED_DIR}/zkde-screencast-unstable-v1-protocol.c)

add_custom_command(
    OUTPUT ${PROTOCOL_HEADER} ${PROTOCOL_SOURCE}
    COMMAND ${CMAKE_COMMAND} -E make_directory ${GENERATED_DIR}
    COMMAND ${WAYLAND_SCANNER} client-header ${PROTOCOL_XML} ${PROTOCOL_HEADER}
    COMMAND ${WAYLAND_SCANNER} private-code ${PROTOCOL_XML} ${PROTOCOL_SOURCE}
    DEPENDS ${PROTOCOL_XML}
    VERBATIM
)

add_executable(kward-spike main.cpp ${PROTOCOL_SOURCE})
target_include_directories(kward-spike PRIVATE ${GENERATED_DIR})
target_link_libraries(kward-spike PRIVATE PkgConfig::WAYLAND PkgConfig::GST PkgConfig::GST_APP Threads::Threads)
