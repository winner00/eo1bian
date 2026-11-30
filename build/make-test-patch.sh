#!/bin/bash
# Build a ready-to-test USB overlay package (patches/20-custom.tar.gz + 6x_bootscript + eo1bian-test-overlay.zip)
# that layers all runtime changes and freshly compiled ARMv7 C binaries on top of an official EO1bian USB stick.
#
# Usage:
#   bash build/make-test-patch.sh [version-label]
#
# Output in out/test/:
#   patches/20-custom.tar.gz    unpacks after patches/10-eo1.tar.gz at every boot
#   6x_bootscript               compiled U-Boot script (boot/boot.cmd)
#   eo1bian-test-overlay.zip    unzip straight onto the root of a FAT32 EO1bian USB stick
#   SHA256SUMS.txt              checksums of the generated files
#
# Requires Docker (with armv7/QEMU support, built into Docker Desktop on Windows/Mac and via qemu-user-static on Linux).
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT_POSIX="$(pwd)"
ROOT="$(pwd -W 2>/dev/null || pwd)"
BASE_VER="$(tr -d '\r\n' < "$ROOT_POSIX/overlay/etc/eo1bian-version" 2>/dev/null || echo "dev")"
SHORT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo "local")"
VERSION="${1:-${BASE_VER}-test.${SHORT_SHA}}"

OUT_POSIX="$ROOT_POSIX/out/test"
OUT_HOST="$ROOT/out/test"
BIN_POSIX="$ROOT_POSIX/out/test-bin"
BIN_HOST="$ROOT/out/test-bin"

rm -rf "$OUT_POSIX" "$BIN_POSIX"
mkdir -p "$OUT_POSIX/patches" "$BIN_POSIX"

STAGE="$(mktemp -d)"
cleanup() {
	rm -rf "$STAGE" "$BIN_POSIX"
}
trap cleanup EXIT

export MSYS_NO_PATHCONV=1

echo "==> Building ARMv7 C helpers and 6x_bootscript (version: $VERSION)"
docker run --rm --platform linux/arm/v7 \
	-v "$ROOT:/src:ro" \
	-v "$BIN_HOST:/binout" \
	-v "$OUT_HOST:/out" \
	debian:bookworm bash -c '
		set -euo pipefail
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq >/dev/null
		apt-get install -y -qq --no-install-recommends \
			gcc pkg-config u-boot-tools libdrm-dev \
			libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev >/dev/null
		FLAGS="-O3 -mcpu=cortex-a9 -mfpu=neon -mfloat-abi=hard -Wall -Wextra -Werror"
		GST=$(pkg-config --cflags --libs gstreamer-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-allocators-1.0 libdrm)
		DRM=$(pkg-config --cflags --libs libdrm)
		# shellcheck disable=SC2086
		gcc $FLAGS -o /binout/eo1-layers /src/build/eo1-layers.c $GST && strip /binout/eo1-layers
		# shellcheck disable=SC2086
		gcc $FLAGS -o /binout/eo1-video  /src/build/eo1-video.c  $GST && strip /binout/eo1-video
		# shellcheck disable=SC2086
		gcc $FLAGS -o /binout/eo1-show   /src/build/eo1-show.c   $DRM && strip /binout/eo1-show
		# shellcheck disable=SC2086
		gcc $FLAGS -o /binout/eo1-grab   /src/build/eo1-grab.c   $DRM && strip /binout/eo1-grab
		mkimage -A arm -O linux -T script -C none -n "EO1 Debian USB" \
			-d /src/boot/boot.cmd /out/6x_bootscript >/dev/null
	'

echo "==> Staging overlay files and assembling patches/20-custom.tar.gz"
cp -a "$ROOT_POSIX/overlay" "$STAGE/overlay"
mkdir -p "$STAGE/out" "$STAGE/build"
cp -f "$BIN_POSIX"/eo1-layers "$BIN_POSIX"/eo1-video "$BIN_POSIX"/eo1-show "$BIN_POSIX"/eo1-grab "$STAGE/out/"
cp -f "$ROOT_POSIX/build/patch-files.sh" "$ROOT_POSIX/build/patch-assemble.sh" "$STAGE/build/"

(
	cd "$STAGE/overlay"
	# shellcheck disable=SC1091
	. ../build/patch-files.sh
	for f in $FILES; do
		[ -f "$f" ] || { echo "missing overlay file: $f" >&2; exit 1; }
	done
	# shellcheck disable=SC2086
	tar -cf - $FILES -C ../build patch-assemble.sh
) | docker run --rm -i -v "$OUT_HOST:/o" -e "EO1_TEST_VERSION=$VERSION" debian:bookworm bash -c '
	set -euo pipefail
	export DEBIAN_FRONTEND=noninteractive
	apt-get update -qq >/dev/null && apt-get install -y -qq --no-install-recommends zip >/dev/null
	mkdir -p /p /o/patches
	tar -xf - -C /p
	cd /p
	printf "%s\n" "$EO1_TEST_VERSION" > etc/eo1bian-version
	bash /p/patch-assemble.sh /o/patches/20-custom.tar.gz

	cat > /o/TEST-OVERLAY-README.txt <<EOF
EO1bian Test Overlay ($EO1_TEST_VERSION)
========================================

How to test on your EO1 without touching internal memory:
1. Extract an official EO1bian release ZIP to the root of a FAT32 USB stick.
2. Extract this ZIP onto the root of the SAME USB stick (overwrite 6x_bootscript
   when asked; keep patches/10-eo1.tar.gz next to patches/20-custom.tar.gz).
3. Plug the stick into your EO1 via a micro-USB OTG adapter and power it on.
4. Check the control page Version row to confirm "$EO1_TEST_VERSION" is active.
5. Pulling the USB stick out and rebooting returns immediately to stock Android.
EOF

	cd /o
	rm -f eo1bian-test-overlay.zip SHA256SUMS.txt
	zip -q -r -6 eo1bian-test-overlay.zip 6x_bootscript patches/20-custom.tar.gz TEST-OVERLAY-README.txt
	sha256sum 6x_bootscript patches/20-custom.tar.gz eo1bian-test-overlay.zip > SHA256SUMS.txt
'

echo "==> Done! Files ready in out/test/:"
ls -lh "$OUT_POSIX" "$OUT_POSIX/patches"
cat "$OUT_POSIX/SHA256SUMS.txt"
