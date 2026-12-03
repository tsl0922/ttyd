# Build `ttyd` from source on macOS

This guide builds a self-contained `ttyd` binary natively on macOS (adapted from upstream `tsl0922/ttyd#1553` by `@ofcRS` with SHA-256 tarball verification, strict linkage checks, and post-strip ad-hoc code signing).

Third-party dependencies (`json-c`, `OpenSSL`, `libuv`, and `libwebsockets`) are compiled and linked statically; only standard macOS system libraries (`/usr/lib/libSystem`, `/usr/lib/libz`, `/usr/lib/libutil`, and Apple system frameworks) remain dynamically linked.

> Prefer a package manager? `brew install ttyd` and `sudo port install ttyd` install upstream `ttyd`. Use this guide to build Viaalink's hardened `ttyd` directly from source on macOS.

## Prerequisites

- macOS 13 or newer (Apple Silicon `arm64` or Intel `x86_64`)
- Xcode Command Line Tools: `xcode-select --install`
- CMake (build-time tool only; never linked into `ttyd`):

  ```bash
  brew install cmake
  ```

## Build

```bash
./scripts/macos-build.sh
```

The script:
1. Downloads `json-c`, `OpenSSL`, `libuv`, and `libwebsockets` and verifies every tarball against pinned SHA-256 digests matching `scripts/cross-build.sh`.
2. Builds all four dependencies as static libraries under `build-macos-<arch>/stage`.
3. Builds `build/ttyd`, strips debug symbols (`strip -S`), and re-applies an ad-hoc code signature (`codesign --force --sign -`) required on Apple Silicon.
4. Fails automatically if `otool -L build/ttyd` references any non-system dylib (e.g. `/opt/homebrew` or `/usr/local`).

## Gatekeeper and Quarantine on Downloaded Binaries

Self-built binaries are ad-hoc signed and run immediately on the machine that built them. If you download an unnotarized macOS binary from CI artifacts or another host, macOS Gatekeeper may quarantine it until you clear the quarantine attribute:

```bash
xattr -d com.apple.quarantine ./ttyd
```
