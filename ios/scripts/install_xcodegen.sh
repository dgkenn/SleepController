# Sourced (not run) by ci_build.sh and testflight.sh, from ios/: puts `xcodegen` on PATH.
#
# Homebrew alone was fragile: on GitHub's Intel Macs (the fallback when no arm Mac is free) it
# has no prebuilt xcodegen and compiles it from source ("Tier 3"), which failed on 2026-12-16
# when the formula moved 2.49.0 -> 2.49.1. So: the official release (one pinned version, the same
# on every Mac), then Homebrew as the fallback.
XCODEGEN_VERSION="2.49.0"

install_xcodegen() {
  command -v xcodegen >/dev/null && { echo "xcodegen: $(xcodegen --version 2>/dev/null)"; return 0; }
  local dir="${RUNNER_TEMP:-/tmp}/xcodegen-$XCODEGEN_VERSION"
  local url="https://github.com/yonaskolb/XcodeGen/releases/download/$XCODEGEN_VERSION/xcodegen.zip"
  local bin=""
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir"
    if curl -fsSL --retry 3 --retry-delay 5 -o "$dir/xcodegen.zip" "$url"; then
      echo "xcodegen.zip sha256: $(shasum -a 256 "$dir/xcodegen.zip" | cut -d' ' -f1)"
      unzip -q -o "$dir/xcodegen.zip" -d "$dir" || echo "::warning::could not unzip $url"
    else
      echo "::warning::could not download $url"
    fi
  fi
  bin=$(find "$dir" -type f -name xcodegen -perm -u+x 2>/dev/null | sort | head -1)
  if [ -n "$bin" ] && "$bin" --version >/dev/null 2>&1; then
    export PATH="$(dirname "$bin"):$PATH"
    echo "xcodegen: $(xcodegen --version) (release zip)"
    return 0
  fi
  echo "::warning::xcodegen release zip unusable here; trying Homebrew"
  HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_INSTALL_CLEANUP=1 brew install xcodegen 2>&1 | tail -20
  if command -v xcodegen >/dev/null; then
    echo "xcodegen: $(xcodegen --version 2>/dev/null) (Homebrew)"
    return 0
  fi
  echo "::error::could not install xcodegen (release zip and Homebrew both failed)"
  return 1
}

install_xcodegen || exit 1
