if(NOT TARGET hwloc::hwloc)
  include("${CMAKE_CURRENT_LIST_DIR}/ForgeHPXConanPath.cmake")
  include("${_hpx_conan_generators_dir}/hwloc-config.cmake")
  unset(_hpx_conan_generators_dir)
endif()

set(Hwloc_FOUND TRUE)

if(TARGET hwloc::hwloc AND NOT TARGET Hwloc::hwloc)
  add_library(Hwloc::hwloc ALIAS hwloc::hwloc)
endif()

if(TARGET Hwloc::hwloc AND NOT TARGET hwloc::hwloc)
  add_library(hwloc::hwloc ALIAS Hwloc::hwloc)
endif()
