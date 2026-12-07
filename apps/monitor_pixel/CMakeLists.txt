# SPDX-License-Identifier: Apache-2.0

cmake_minimum_required(VERSION 3.20.0)

# Infuse-IoT application
if(NOT infuse IN_LIST SNIPPET)
  set(SNIPPET infuse ${SNIPPET} CACHE STRING "" FORCE)
endif()

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(monitor_pixel)

target_sources(app PRIVATE
  src/main.c
)
target_sources_ifdef(CONFIG_MONITOR_PIXEL_DIE_TEMP_SIM app PRIVATE src/die_temp_sim.c)

if(CONFIG_MONITOR_PIXEL_BEACON_VENDOR_IE)
  target_sources(app PRIVATE src/beacon_vendor_ie.c)
  # mmwlan.h and mmutils.h from the Morse Micro module
  target_link_libraries(app PRIVATE libmorse_interface mmutils)
endif()
