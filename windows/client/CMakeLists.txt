cmake_minimum_required(VERSION 3.24)
project(LiveRecorderClient LANGUAGES CXX)

set(CMAKE_AUTOMOC ON)
set(CMAKE_AUTORCC ON)

option(LIVERECORDER_BUILD_TESTS "Build the tray logic unit tests (Qt6::Test)" ON)

find_package(Qt6 REQUIRED COMPONENTS Core Gui Widgets Network)

# Qt Core だけに依存する判定ロジック。トレイ本体と単体試験の両方が使う。
add_library(tray_logic STATIC src/tray_logic.cpp src/tray_logic.h)
target_compile_features(tray_logic PUBLIC cxx_std_20)
target_include_directories(tray_logic PUBLIC src)
target_link_libraries(tray_logic PUBLIC Qt6::Core)

add_executable(LiveRecorder WIN32
    src/main.cpp
    resources.qrc
    app.rc
)
target_compile_features(LiveRecorder PRIVATE cxx_std_20)
target_link_libraries(LiveRecorder PRIVATE tray_logic Qt6::Core Qt6::Gui Qt6::Widgets Qt6::Network)
set_target_properties(LiveRecorder PROPERTIES
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/run"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/run"
)

if(LIVERECORDER_BUILD_TESTS)
    find_package(Qt6 REQUIRED COMPONENTS Test)
    enable_testing()
    add_executable(tray_logic_test tests/tray_logic_test.cpp)
    target_link_libraries(tray_logic_test PRIVATE tray_logic Qt6::Core Qt6::Test)
    set_target_properties(tray_logic_test PROPERTIES
        RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/tests"
        RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_BINARY_DIR}/tests"
    )
    add_test(NAME tray_logic_test COMMAND tray_logic_test)
endif()
