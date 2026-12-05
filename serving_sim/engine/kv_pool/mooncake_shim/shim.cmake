# The shim's target, defined at the end of Mooncake's own top-level configure (build.sh injects it with
# CMAKE_PROJECT_INCLUDE + cmake_language(DEFER), so Mooncake's build files run unmodified as the top level).
# It links what mooncake_master links (mooncake-store/src/CMakeLists.txt, target mooncake_master) plus master.cpp
# itself with main renamed, and redirects the Mooncake code's clocks and random_device to shim.cpp's.
set(SHIM_DIR "${CMAKE_CURRENT_LIST_DIR}")

function(mooncake_sim_shim)
  set(master_cpp "${CMAKE_SOURCE_DIR}/mooncake-store/src/master.cpp")
  add_library(mooncake_sim SHARED "${SHIM_DIR}/shim.cpp" "${master_cpp}")
  set_source_files_properties("${master_cpp}" PROPERTIES COMPILE_DEFINITIONS "main=mooncake_master_main")
  target_link_libraries(
    mooncake_sim
    PRIVATE mooncake_store_master
            cachelib_memory_allocator
            pthread
            ibverbs
            mooncake_common
            glog::glog
            gflags::gflags
            JsonCpp::JsonCpp
            yalantinglibs::yalantinglibs
            asio_shared)
  target_link_options(
    mooncake_sim PRIVATE
    "-Wl,--wrap=_ZNSt6chrono3_V212system_clock3nowEv"
    "-Wl,--wrap=_ZNSt6chrono3_V212steady_clock3nowEv"
    "-Wl,--wrap=_ZNSt13random_device9_M_getvalEv"
    "-Wl,--no-undefined")
endfunction()

cmake_language(DEFER DIRECTORY "${CMAKE_SOURCE_DIR}" CALL mooncake_sim_shim)
