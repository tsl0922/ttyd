find_package(Git)

function(get_git_version var1 var2)
  set(GIT_VERSION "0.0.0")
  if(GIT_EXECUTABLE)
    # Prefer Viaalink fork tags (vX.Y.Z-viaalink.N), preserving the -viaalink.N
    # suffix (and -<commits>-g<sha> when ahead of the tag) for --version output.
    execute_process(
      COMMAND ${GIT_EXECUTABLE} describe --tags --match "v[0-9]*.[0-9]*.[0-9]*-viaalink.*" --abbrev=7
      WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
      RESULT_VARIABLE status
      OUTPUT_VARIABLE raw_version
      ERROR_QUIET
    )
    if(${status})
      execute_process(
        COMMAND ${GIT_EXECUTABLE} describe --tags --match "[0-9]*.[0-9]*.[0-9]*" --abbrev=7
        WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
        RESULT_VARIABLE status
        OUTPUT_VARIABLE raw_version
        ERROR_QUIET
      )
    endif()
    if(NOT ${status})
      string(STRIP "${raw_version}" GIT_VERSION)
      string(REGEX REPLACE "^v" "" GIT_VERSION "${GIT_VERSION}")
    endif()
  endif()

  string(REGEX MATCH "^[0-9]+\\.[0-9]+\\.[0-9]+" SEM_VER "${GIT_VERSION}")
  if("${SEM_VER}" STREQUAL "")
    set(SEM_VER "0.0.0")
  endif()

  message("-- Git Tag: ${GIT_VERSION}, Sem Ver: ${SEM_VER}")

  set(${var1} "${GIT_VERSION}" PARENT_SCOPE)
  set(${var2} "${SEM_VER}" PARENT_SCOPE)
endfunction()

function(get_git_head var1)
  if(GIT_EXECUTABLE)
    execute_process(
      COMMAND ${GIT_EXECUTABLE} --git-dir ${CMAKE_CURRENT_SOURCE_DIR}/.git rev-parse --short HEAD
      WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
      RESULT_VARIABLE status
      OUTPUT_VARIABLE GIT_COMMIT
      OUTPUT_STRIP_TRAILING_WHITESPACE
      ERROR_QUIET
    )

    if(${status})
      set(GIT_COMMIT "unknown")
    endif()

    message("-- Git Commit: ${GIT_COMMIT}")

    set(${var1} "${GIT_COMMIT}" PARENT_SCOPE)
  endif()
endfunction()
