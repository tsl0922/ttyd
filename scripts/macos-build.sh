#!/usr/bin/env bash
# Native macOS self-contained build for ttyd (based on upstream #1553 by @ofcRS,
# hardened for Viaalink with SHA-256 verification, anchored build paths,
# strict otool linkage verification, and post-strip ad-hoc codesigning).

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOST_ARCH="$(uname -m)"
ARCH="${BUILD_TARGET:-${HOST_ARCH}}"

case "${ARCH}" in
    arm64|aarch64)
        ARCH="arm64"
        OPENSSL_TARGET="darwin64-arm64-cc"
        ;;
    x86_64|amd64)
        ARCH="x86_64"
        OPENSSL_TARGET="darwin64-x86_64-cc"
        ;;
    *)
        echo "ERROR: unsupported BUILD_TARGET '${ARCH}' (expected arm64 or x86_64)" >&2
        exit 1
        ;;
esac

if [ "${ARCH}" != "${HOST_ARCH}" ]; then
    echo "ERROR: BUILD_TARGET=${ARCH} does not match host architecture (${HOST_ARCH}); run natively or under arch -${ARCH}" >&2
    exit 1
fi

NPROC="$(sysctl -n hw.ncpu 2>/dev/null || echo 4)"

# Anchor temporary build/stage directories inside the repo tree (or a caller-provided
# non-root directory verified to end in a dedicated subdirectory) to prevent rm -rf accidents.
WORK_ROOT="${ROOT}/build-macos-${ARCH}"
BUILD_DIR="${WORK_ROOT}/src"
STAGE_DIR="${WORK_ROOT}/stage"
TARBALL_DIR="${WORK_ROOT}/tarballs"

rm -rf "${BUILD_DIR}" "${STAGE_DIR}"
mkdir -p "${BUILD_DIR}" "${STAGE_DIR}" "${TARBALL_DIR}"

JSON_C_VERSION="${JSON_C_VERSION:-0.18}"
JSON_C_SHA256="${JSON_C_SHA256:-$([ "${JSON_C_VERSION}" = "0.18" ] && echo "876ab046479166b869afc6896d288183bbc0e5843f141200c677b3e8dfb11724" || true)}"
OPENSSL_VERSION="${OPENSSL_VERSION:-3.6.1}"
OPENSSL_SHA256="${OPENSSL_SHA256:-$([ "${OPENSSL_VERSION}" = "3.6.1" ] && echo "b1bfedcd5b289ff22aee87c9d600f515767ebf45f77168cb6d64f231f518a82e" || true)}"
LIBUV_VERSION="${LIBUV_VERSION:-1.52.1}"
LIBUV_SHA256="${LIBUV_SHA256:-$([ "${LIBUV_VERSION}" = "1.52.1" ] && echo "66d511b9e6e334c0e62279eb234fbfb2b3110b1479c09b95b44c7afca8cff9e7" || true)}"
LIBWEBSOCKETS_VERSION="${LIBWEBSOCKETS_VERSION:-4.5.7}"
LIBWEBSOCKETS_SHA256="${LIBWEBSOCKETS_SHA256:-$([ "${LIBWEBSOCKETS_VERSION}" = "4.5.7" ] && echo "d08df7634da0a377a4e077400ed6b2d1d25cf0b239e89397cd39432c5eb437ac" || true)}"

CURL_OPTS=(--fail --silent --show-error --location --retry 4 --retry-delay 2 --retry-all-errors)

fetch_tarball() {
    local url="$1"
    local expected_sha="$2"
    local dest_dir="$3"
    local name
    name="$(basename "${url}")"
    local archive="${TARBALL_DIR}/${name}"

    if [ -z "${expected_sha}" ]; then
        echo "ERROR: no SHA-256 pinned for ${name}; set the corresponding *_SHA256 variable" >&2
        exit 1
    fi

    if [ ! -f "${archive}" ]; then
        echo "=== Downloading ${url}..."
        curl "${CURL_OPTS[@]}" -o "${archive}.tmp" "${url}"
        mv "${archive}.tmp" "${archive}"
    fi

    local actual_sha
    actual_sha="$(shasum -a 256 "${archive}" | awk '{print $1}')"
    if [ "${actual_sha}" != "${expected_sha}" ]; then
        rm -f "${archive}"
        echo "ERROR: SHA-256 mismatch for ${name}: expected ${expected_sha}, got ${actual_sha}" >&2
        exit 1
    fi

    tar xzf "${archive}" -C "${dest_dir}"
}

build_jsonc() {
    echo "=== Building json-c-${JSON_C_VERSION} (${ARCH})..."
    fetch_tarball "https://s3.amazonaws.com/json-c_releases/releases/json-c-${JSON_C_VERSION}.tar.gz" "${JSON_C_SHA256}" "${BUILD_DIR}"
    pushd "${BUILD_DIR}/json-c-${JSON_C_VERSION}" >/dev/null
        rm -rf build && mkdir -p build && cd build
        cmake -DCMAKE_BUILD_TYPE=RELEASE \
            -DCMAKE_OSX_ARCHITECTURES="${ARCH}" \
            -DCMAKE_INSTALL_PREFIX="${STAGE_DIR}" \
            -DBUILD_SHARED_LIBS=OFF \
            -DBUILD_TESTING=OFF \
            ..
        make -j"${NPROC}" install
    popd >/dev/null
}

build_openssl() {
    echo "=== Building openssl-${OPENSSL_VERSION} (${OPENSSL_TARGET})..."
    fetch_tarball "https://www.openssl.org/source/openssl-${OPENSSL_VERSION}.tar.gz" "${OPENSSL_SHA256}" "${BUILD_DIR}"
    pushd "${BUILD_DIR}/openssl-${OPENSSL_VERSION}" >/dev/null
        ./Configure "${OPENSSL_TARGET}" no-shared no-tests no-ssl3 no-err \
            -DOPENSSL_SMALL_FOOTPRINT --prefix="${STAGE_DIR}"
        make -j"${NPROC}" >/dev/null
        make install_sw
    popd >/dev/null
}

build_libuv() {
    echo "=== Building libuv-${LIBUV_VERSION} (${ARCH})..."
    fetch_tarball "https://dist.libuv.org/dist/v${LIBUV_VERSION}/libuv-v${LIBUV_VERSION}.tar.gz" "${LIBUV_SHA256}" "${BUILD_DIR}"
    pushd "${BUILD_DIR}/libuv-v${LIBUV_VERSION}" >/dev/null
        rm -rf build && mkdir -p build && cd build
        cmake -DCMAKE_BUILD_TYPE=RELEASE \
            -DCMAKE_OSX_ARCHITECTURES="${ARCH}" \
            -DCMAKE_INSTALL_PREFIX="${STAGE_DIR}" \
            -DBUILD_TESTING=OFF \
            -DLIBUV_BUILD_SHARED=OFF \
            ..
        make -j"${NPROC}" install
    popd >/dev/null
}

build_libwebsockets() {
    echo "=== Building libwebsockets-${LIBWEBSOCKETS_VERSION} (${ARCH})..."
    fetch_tarball "https://github.com/warmcat/libwebsockets/archive/v${LIBWEBSOCKETS_VERSION}.tar.gz" "${LIBWEBSOCKETS_SHA256}" "${BUILD_DIR}"
    pushd "${BUILD_DIR}/libwebsockets-${LIBWEBSOCKETS_VERSION}" >/dev/null
        sed -i '' 's/ websockets_shared//g' cmake/libwebsockets-config.cmake.in
        rm -rf build && mkdir -p build && cd build
        cmake -DCMAKE_BUILD_TYPE=RELEASE \
            -DCMAKE_OSX_ARCHITECTURES="${ARCH}" \
            -DCMAKE_INSTALL_PREFIX="${STAGE_DIR}" \
            -DCMAKE_PREFIX_PATH="${STAGE_DIR}" \
            -DOPENSSL_ROOT_DIR="${STAGE_DIR}" \
            -DOPENSSL_USE_STATIC_LIBS=TRUE \
            -DLIBUV_INCLUDE_DIRS="${STAGE_DIR}/include" \
            -DLIBUV_LIBRARIES="${STAGE_DIR}/lib/libuv.a" \
            -DLWS_WITH_SSL=ON \
            -DLWS_WITH_LIBUV=ON \
            -DLWS_STATIC_PIC=ON \
            -DLWS_WITH_SHARED=OFF \
            -DLWS_WITHOUT_TESTAPPS=ON \
            -DLWS_WITHOUT_CLIENT=ON \
            -DLWS_WITH_HTTP2=ON \
            -DLWS_WITH_HTTP_STREAM_COMPRESSION=ON \
            -DLWS_UNIX_SOCK=ON \
            -DLWS_IPV6=ON \
            -DLWS_WITHOUT_EXTENSIONS=OFF \
            -DLWS_ROLE_RAW_FILE=OFF \
            -DLWS_WITH_HTTP_BASIC_AUTH=OFF \
            -DLWS_WITH_UDP=OFF \
            -DLWS_WITH_LEJP=OFF \
            -DLWS_WITH_LEJP_CONF=OFF \
            -DLWS_WITH_LWSAC=OFF \
            -DLWS_WITH_SEQUENCER=OFF \
            -DLWS_WITH_UPNG=OFF \
            -DLWS_WITH_JPEG=OFF \
            -DLWS_WITH_DLO=OFF \
            -DLWS_WITH_SYS_STATE=OFF \
            -DLWS_WITH_SYS_SMD=OFF \
            -DLWS_WITH_SECURE_STREAMS=OFF \
            -DLWS_CTEST_INTERNET_AVAILABLE=OFF \
            ..
        make -j"${NPROC}" install
    popd >/dev/null
}

build_ttyd() {
    echo "=== Building ttyd (${ARCH})..."
    cd "${ROOT}"
    rm -rf build && mkdir -p build && cd build
    cmake -DCMAKE_BUILD_TYPE=RELEASE \
        -DCMAKE_OSX_ARCHITECTURES="${ARCH}" \
        -DCMAKE_PREFIX_PATH="${STAGE_DIR}" \
        -DCMAKE_FIND_USE_SYSTEM_ENVIRONMENT_PATH=OFF \
        -DOPENSSL_ROOT_DIR="${STAGE_DIR}" \
        -DOPENSSL_USE_STATIC_LIBS=TRUE \
        -DCMAKE_C_FLAGS="-Os -ffunction-sections -fdata-sections" \
        -DCMAKE_EXE_LINKER_FLAGS="-Wl,-dead_strip -framework CoreFoundation -framework CoreServices -framework IOKit" \
        ..
    make -j"${NPROC}"
    strip -S ttyd
    # Re-apply an ad-hoc signature AFTER strip -S so Apple Silicon executes cleanly.
    codesign --force --sign - ttyd
}

verify_linkage() {
    echo "=== Verifying Mach-O linkage (system libraries only)..."
    local otool_out
    otool_out="$(otool -L "${ROOT}/build/ttyd")"
    echo "${otool_out}"
    local bad_deps
    bad_deps="$(echo "${otool_out}" | tail -n +2 | awk '{print $1}' | grep -Ev '^(/usr/lib/|/System/Library/)' || true)"
    if [ -n "${bad_deps}" ]; then
        echo "ERROR: unexpected non-system dynamic libraries linked into build/ttyd:" >&2
        echo "${bad_deps}" >&2
        exit 1
    fi
}

build_jsonc
build_openssl
build_libuv
build_libwebsockets
build_ttyd
verify_linkage

"${ROOT}/build/ttyd" --version
