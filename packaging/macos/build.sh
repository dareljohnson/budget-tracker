#!/usr/bin/env bash
# Build the standalone macOS app (flet build macos) and package it as a drag-to-install .dmg.
#
# Output: build/macos/Budget Tracker.app,
#         build/installer/BudgetTracker-<ver>-macos-<arch>.dmg,
#         its .zip fallback, and SHA256SUMS-macos-<arch>.txt
#
# Set MACOS_ARCH=arm64 (the default) for Apple Silicon or MACOS_ARCH=x86_64 for
# Intel Macs. The Intel build uses packaging/macos/constraints-intel.txt because
# the newest cryptography, ONNX Runtime and OpenCV releases no longer support
# current Intel macOS releases.
#
# Prerequisites: Xcode (from the App Store) + `sudo xcode-select -s /Applications/Xcode.app`, and CocoaPods
# (`brew install cocoapods`). Flutter is downloaded automatically by flet on first build.
#
# Optional signing/notarization (needed so Gatekeeper opens the app without warnings):
#   MACOS_SIGN_IDENTITY="Developer ID Application: Your Name (TEAMID)"
#   NOTARY_PROFILE=<profile saved with `xcrun notarytool store-credentials`>
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"
ARCH="${MACOS_ARCH:-arm64}"
case "$ARCH" in
  arm64|x86_64) ;;
  *) echo "MACOS_ARCH must be arm64 or x86_64 (got '$ARCH')" >&2; exit 1 ;;
esac
VERSION="$(sed -nE 's/^version *= *"([^"]+)"/\1/p' pyproject.toml | head -1)"
APP="build/macos/Budget Tracker.app"
DMG="build/installer/BudgetTracker-$VERSION-macos-$ARCH.dmg"
ZIP="build/installer/BudgetTracker-$VERSION-macos-$ARCH.zip"

# serious_python runs pip in a subprocess and passes the parent environment
# through, so PIP_CONSTRAINT applies the Intel wheel pins to flet's package step.
if [[ "$ARCH" == "x86_64" ]]; then
  export PIP_CONSTRAINT="$ROOT/packaging/macos/constraints-intel.txt"
fi

FLET="$ROOT/.venv/bin/flet"; [[ -x "$FLET" ]] || FLET=flet
if [[ "${1:-}" != "--skip-build" ]]; then
  flet_args=(build macos --arch "$ARCH" --python-version 3.13 --no-compile-packages --yes --no-rich-output)
  # Flutter's Impeller renderer corrupts and smears text on Intel Macs. Use
  # Skia there; the Apple Silicon build keeps Impeller.
  if [[ "$ARCH" == "x86_64" ]]; then
    flet_args+=(--no-impeller)
  fi
  "$FLET" "${flet_args[@]}"
fi
[[ -d "$APP" ]] || { echo "$APP not found" >&2; exit 1; }

# Catch a mixed-architecture bundle before it becomes a download that dies at
# startup with "mach-o file, but is an incompatible architecture".
verify_arch() {
  local file="$1" archs
  archs="$(lipo -archs "$file" 2>/dev/null || true)"
  if [[ " $archs " != *" $ARCH "* ]]; then
    echo "Architecture mismatch: $file contains '${archs:-not a Mach-O file}', expected $ARCH" >&2
    exit 1
  fi
}

APP_EXE="$APP/Contents/MacOS/Budget Tracker"
[[ -f "$APP_EXE" ]] || APP_EXE="$(find "$APP/Contents/MacOS" -maxdepth 1 -type f -perm -111 -print -quit)"
[[ -n "$APP_EXE" ]] || { echo "Could not find the app executable" >&2; exit 1; }
verify_arch "$APP_EXE"
while IFS= read -r -d '' native; do
  verify_arch "$native"
done < <(find "$APP" -type f \( -name '*.so' -o -name '*.dylib' \) -print0)

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
  # Keep the entitlements flet build applied (JIT / unsigned memory are required by the Python runtime).
  codesign --force --deep --options runtime --timestamp --preserve-metadata=entitlements \
    --sign "$MACOS_SIGN_IDENTITY" "$APP"
fi

STAGE="$(mktemp -d)"
cp -R "$APP" "$STAGE/"
ln -s /Applications "$STAGE/Applications"

mkdir -p build/installer
created=0
for attempt in 1 2 3; do
  rm -f "$DMG"
  if hdiutil create -volname "Budget Tracker" -srcfolder "$STAGE" -ov -format UDZO \
      -fs HFS+ "$DMG" && hdiutil verify "$DMG" >/dev/null; then
    created=1
    break
  fi
  echo "hdiutil attempt $attempt failed or produced an invalid image; retrying..." >&2
  sleep 5
done
rm -rf "$STAGE"
if [[ "$created" -ne 1 ]]; then
  echo "Could not create a valid $DMG" >&2
  exit 1
fi

# Mount the image once so a checksum-valid DMG with a broken payload cannot ship.
MOUNT="$(mktemp -d)"
if ! hdiutil attach "$DMG" -nobrowse -readonly -mountpoint "$MOUNT" >/dev/null; then
  rmdir "$MOUNT" 2>/dev/null || true
  echo "The macOS disk image could not be mounted" >&2
  exit 1
fi
if [[ ! -d "$MOUNT/Budget Tracker.app" ]]; then
  hdiutil detach "$MOUNT" >/dev/null 2>&1 || true
  echo "The mounted disk image does not contain Budget Tracker.app" >&2
  exit 1
fi
hdiutil detach "$MOUNT" >/dev/null
rmdir "$MOUNT" 2>/dev/null || true

# Also publish a zip of the .app as a fallback for quarantine or mount issues.
ditto -c -k --sequesterRsrc --keepParent "$APP" "$ZIP"
(
  cd build/installer
  shasum -a 256 "$(basename "$DMG")" "$(basename "$ZIP")" > "SHA256SUMS-macos-$ARCH.txt"
  cat "SHA256SUMS-macos-$ARCH.txt"
)

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
  codesign --force --timestamp --sign "$MACOS_SIGN_IDENTITY" "$DMG"
fi
if [[ -n "${NOTARY_PROFILE:-}" ]]; then
  xcrun notarytool submit "$DMG" --keychain-profile "$NOTARY_PROFILE" --wait
  xcrun stapler staple "$DMG"
fi
echo "Disk image: $DMG"
