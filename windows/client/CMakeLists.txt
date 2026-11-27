cmake_minimum_required(VERSION 3.24)
project(LiveRecorderClient LANGUAGES CXX)

set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)

find_package(Qt6 REQUIRED COMPONENTS Core Gui Widgets Network)

add_executable(LiveRecorder WIN32
    src/main.cpp
    resources.qrc
    app.rc
)
target_compile_features(LiveRecorder PRIVATE cxx_std_20)
target_link_libraries(LiveRecorder PRIVATE Qt6::Core Qt6::Gui Qt6::Widgets Qt6::Network)
set_target_properties(LiveRecorder PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/run"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/run"
)
