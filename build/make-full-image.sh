#!/bin/bash
# Build a complete standalone EO1bian USB stick image (.img.xz and .zip + .sha256) from scratch using Docker only.
# Runs all 5 stages without needing Python/Pillow, cross-compilers, or an existing EO1 on your computer:
#   1. Cross-compile the custom EO1 6.1 kernel + DTB (unless SKIP_KERNEL=1)
#   2. Build the Debian Bookworm armhf rootfs.img, LZ4 uInitrd, eo1.dtb, zImage, and 6x_bootscript (PUBLIC=1)
#   3. Compile the ARMv7 C helpers (eo1-layers, eo1-video, eo1-show, eo1-grab) and extract GStreamer video plugins
#   4. Generate the first-boot splash and assemble patches/10-eo1.tar.gz (without dirtying overlay/)
#   5. Verify no SSH keys or VPU firmware leaked into rootfs.img, and pack .img.xz + .zip + .sha256
#
# Usage:
#   bash build/make-full-image.sh [version]
#
# Environment flags:
#   SKIP_KERNEL=1      Skip custom kernel build and use Debian's stock armmp kernel (faster, no alpha cross-fades)
#   NO_EMMC=1          Disable internal eMMC (usdhc4) in eo1.dtb to skip 120 s timeout on boards with dead eMMC
#   CACHE_MB=0         If >0 (e.g. 4096), add a 2nd ext4 partition labeled CACHE to the .img.xz for /media/eo1gallery
#   KEEP_CONTAINERS=0  Remove Docker build containers (eo1kbuild, eo1deb) after each stage to save disk space
#
# Output in out/release/:
#   eo1bian-<version>.zip          Unpack straight onto the root of a FAT32 USB stick
#   eo1bian-<version>.img.xz       Or flash with balenaEtcher / Rufus
#   *.sha256                       Checksums
set -euo pipefail

cd "$(dirname "$0")/.."
ROOT_POSIX="$(pwd)"
ROOT="$(pwd -W 2>/dev/null || pwd)"
BASE_VER="$(tr -d '\r\n' < "$ROOT_POSIX/overlay/etc/eo1bian-version" 2>/dev/null || echo "dev")"
SHORT_SHA="$(git rev-parse --short HEAD 2>/dev/null || echo "local")"
VERSION="${1:-${BASE_VER}-custom.${SHORT_SHA}}"
SKIP_KERNEL="${SKIP_KERNEL:-0}"
NO_EMMC="${NO_EMMC:-0}"
CACHE_MB="${CACHE_MB:-0}"
export EO1_DTS_NO_EMMC="${EO1_DTS_NO_EMMC:-$NO_EMMC}"
KEEP_CONTAINERS="${KEEP_CONTAINERS:-1}"

OUT_POSIX="$ROOT_POSIX/out"
OUT_HOST="$ROOT/out"
REL_POSIX="$OUT_POSIX/release"
REL_HOST="$OUT_HOST/release"
mkdir -p "$REL_POSIX/patches"

STAGE="$(mktemp -d)"
STAGE_HOST="$STAGE"
if command -v cygpath >/dev/null 2>&1; then
	STAGE_HOST="$(cygpath -w "$STAGE")"
fi

HAD_AUTH_KEYS=0
[ -e "$ROOT_POSIX/build/authorized_keys" ] && HAD_AUTH_KEYS=1

cleanup() {
	rm -rf "$STAGE"
	if [ "$HAD_AUTH_KEYS" = "0" ] && [ -f "$ROOT_POSIX/build/authorized_keys" ] && [ ! -s "$ROOT_POSIX/build/authorized_keys" ]; then
		rm -f "$ROOT_POSIX/build/authorized_keys"
	fi
}
trap cleanup EXIT

export MSYS_NO_PATHCONV=1

echo "==> EO1bian full image build: $VERSION (SKIP_KERNEL=$SKIP_KERNEL, NO_EMMC=$NO_EMMC, CACHE_MB=$CACHE_MB, KEEP_CONTAINERS=$KEEP_CONTAINERS)"

# ------------------------------------------------------------------ 1) Custom EO1 kernel (optional)
if [ "$SKIP_KERNEL" = "1" ]; then
	echo "==> [1/5] Skipping custom kernel build (using Debian stock armmp kernel)"
	rm -rf "$OUT_POSIX/kernel"
else
	echo "==> [1/5] Cross-building custom EO1 kernel and device tree"
	if ! docker exec eo1kbuild test -f /config-armmp >/dev/null 2>&1; then
		docker rm -f eo1kbuild >/dev/null 2>&1 || true
		docker run -d --name eo1kbuild --platform linux/amd64 debian:bookworm sleep infinity >/dev/null
		docker cp "$ROOT/build/debian.sources" eo1kbuild:/etc/apt/sources.list.d/debian.sources
		docker exec -i eo1kbuild bash -s <<'EOF'
			set -euo pipefail
			export DEBIAN_FRONTEND=noninteractive
			dpkg --add-architecture armhf
			apt-get update -qq >/dev/null
			apt-get install -y -qq --no-install-recommends \
				build-essential openssl linux-source-6.1 firmware-ti-connectivity crossbuild-essential-armhf \
				bc bison flex libssl-dev libelf-dev device-tree-compiler \
				lz4 python3 cpio kmod xz-utils gawk rsync >/dev/null
			mkdir -p /src
			tar -xaf /usr/src/linux-source-6.1.tar.xz -C /src
			mkdir -p /tmp/kcfg && cd /tmp/kcfg
			PKG=$(apt-cache depends linux-image-armmp:armhf | awk '/Depends: linux-image-6\.1/{print $2; exit}')
			PKG="${PKG%%:*}"
			apt-get download -qq "${PKG}:armhf" >/dev/null
			dpkg-deb -x "${PKG}"_*.deb /tmp/kcfg/x
			cp /tmp/kcfg/x/boot/config-6.1.*-armmp /config-armmp
			rm -rf /tmp/kcfg
			# ensure both wl127x-nvs.bin and wl1271-nvs.bin exist for CONFIG_EXTRA_FIRMWARE
			if [ ! -e /lib/firmware/ti-connectivity/wl127x-nvs.bin ] && [ -e /lib/firmware/ti-connectivity/wl1271-nvs.bin ]; then
				cp /lib/firmware/ti-connectivity/wl1271-nvs.bin /lib/firmware/ti-connectivity/wl127x-nvs.bin
			elif [ ! -e /lib/firmware/ti-connectivity/wl1271-nvs.bin ] && [ -e /lib/firmware/ti-connectivity/wl127x-nvs.bin ]; then
				cp /lib/firmware/ti-connectivity/wl127x-nvs.bin /lib/firmware/ti-connectivity/wl1271-nvs.bin
			fi
EOF
	elif ! docker exec eo1kbuild sh -c 'command -v gcc >/dev/null && command -v openssl >/dev/null'; then
		docker exec eo1kbuild bash -c 'DEBIAN_FRONTEND=noninteractive apt-get update -qq >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends build-essential openssl >/dev/null'
	fi
	bash "$ROOT_POSIX/build/kernel-build.sh"
	if [ "$KEEP_CONTAINERS" = "0" ]; then
		docker rm -f eo1kbuild >/dev/null 2>&1 || true
	fi
fi

# ------------------------------------------------------------------ 2) Rootfs + boot files
echo "==> [2/5] Building rootfs.img, uInitrd, eo1.dtb, zImage, and 6x_bootscript"
PUBLIC=1 bash "$ROOT_POSIX/build/build.sh"
if [ "$KEEP_CONTAINERS" = "0" ]; then
	docker rm -f eo1deb >/dev/null 2>&1 || true
fi

# ------------------------------------------------------------------ 3) ARMv7 C helpers + GStreamer plugins
echo "==> [3/5] Building ARMv7 C helpers and extracting GStreamer video plugins"
mkdir -p "$STAGE/out/gst"
docker run --rm --platform linux/arm/v7 \
	-v "$ROOT:/src:ro" \
	-v "$STAGE_HOST/out:/stageout" \
	debian:bookworm bash -c '
		set -euo pipefail
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq >/dev/null
		apt-get install -y -qq --no-install-recommends \
			gcc pkg-config libdrm-dev libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev >/dev/null
		FLAGS="-O3 -mcpu=cortex-a9 -mfpu=neon -mfloat-abi=hard -Wall -Wextra -Werror"
		GST=$(pkg-config --cflags --libs gstreamer-1.0 gstreamer-app-1.0 gstreamer-video-1.0 gstreamer-allocators-1.0 libdrm)
		DRM=$(pkg-config --cflags --libs libdrm)
		# shellcheck disable=SC2086
		gcc $FLAGS -o /stageout/eo1-layers /src/build/eo1-layers.c $GST && strip /stageout/eo1-layers
		# shellcheck disable=SC2086
		gcc $FLAGS -o /stageout/eo1-video  /src/build/eo1-video.c  $GST && strip /stageout/eo1-video
		# shellcheck disable=SC2086
		gcc $FLAGS -o /stageout/eo1-show   /src/build/eo1-show.c   $DRM && strip /stageout/eo1-show
		# shellcheck disable=SC2086
		gcc $FLAGS -o /stageout/eo1-grab   /src/build/eo1-grab.c   $DRM && strip /stageout/eo1-grab

		mkdir -p /tmp/gstp && cd /tmp/gstp
		apt-get download -qq gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
			libgstreamer-plugins-bad1.0-0 libv4l-0 libv4lconvert0 >/dev/null
		ls *.deb > SOURCES
		for d in *.deb; do dpkg-deb -x "$d" x; done
		L=usr/lib/arm-linux-gnueabihf
		mkdir -p /stageout/gst/$L/gstreamer-1.0
		cp SOURCES /stageout/gst/
		for p in isomp4 video4linux2 videoparsersbad kms; do
			cp x/$L/gstreamer-1.0/libgst$p.so /stageout/gst/$L/gstreamer-1.0/
		done
		cp -L x/$L/libgstcodecparsers-1.0.so.0 x/$L/libv4l2.so.0 x/$L/libv4lconvert.so.0 /stageout/gst/$L/
	'

# ------------------------------------------------------------------ 4) First-boot splash + patches/10-eo1.tar.gz
echo "==> [4/5] Generating first-boot splash and assembling patches/10-eo1.tar.gz"
cp -a "$ROOT_POSIX/overlay" "$STAGE/overlay"
mkdir -p "$STAGE/build"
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
) | docker run --rm -i -v "$REL_HOST:/o" -e "EO1_VERSION=$VERSION" debian:bookworm bash -c '
	set -euo pipefail
	mkdir -p /p /o/patches
	tar -xf - -C /p
	cd /p
	printf "%s\n" "$EO1_VERSION" > etc/eo1bian-version
	bash /p/patch-assemble.sh /o/patches/10-eo1.tar.gz
'

# ------------------------------------------------------------------ 5) Safety checks + final .img.xz and .zip
echo "==> [5/5] Verifying rootfs.img and building eo1bian-$VERSION.img.xz and .zip"
docker run --rm --platform linux/amd64 \
	-v "$ROOT:/src:ro" \
	-v "$OUT_HOST:/o" \
	-e "EO1_VERSION=$VERSION" \
	-e "CACHE_MB=$CACHE_MB" \
	debian:bookworm bash -c '
		set -euo pipefail
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq >/dev/null
		apt-get install -y -qq --no-install-recommends \
			python3 python3-pil dosfstools mtools fdisk xz-utils zip e2fsprogs >/dev/null

		# Generate default first-boot splash in /o/state-default/ using make-splash.py logic
		mkdir -p /tmp/splash-work/build /tmp/splash-work/overlay/usr/local/lib/eo1 /tmp/splash-work/stick /tmp/splash-work/docs
		cp /src/build/make-splash.py /tmp/splash-work/build/
		cp /src/overlay/usr/local/lib/eo1/agent.py /tmp/splash-work/overlay/usr/local/lib/eo1/
		cp /src/stick/eo1.txt /tmp/splash-work/stick/
		cp /src/docs/eo1bian-boot.png /tmp/splash-work/docs/
		python3 -I /tmp/splash-work/build/make-splash.py
		mkdir -p /o/state-default
		cp -f /tmp/splash-work/out/state-default/splash.fb.gz /tmp/splash-work/out/state-default/last.jpg /o/state-default/

		for f in 6x_bootscript zImage uInitrd eo1.dtb rootfs.img release/patches/10-eo1.tar.gz state-default/splash.fb.gz state-default/last.jpg; do
			[ -f "/o/$f" ] || { echo "missing: out/$f" >&2; exit 1; }
		done

		# Public image safety checks: no SSH keys, no NXP VPU firmware
		if debugfs -R "cat /home/eo1/.ssh/authorized_keys" /o/rootfs.img 2>/dev/null | grep -q .; then
			echo "ERROR: rootfs.img holds an SSH key" >&2; exit 1
		fi
		if debugfs -R "ls /lib/firmware/vpu" /o/rootfs.img 2>/dev/null | grep -q vpu_fw || \
		   debugfs -R "ls /lib/firmware" /o/rootfs.img 2>/dev/null | grep -q vpu_fw; then
			echo "ERROR: rootfs.img holds NXP VPU firmware" >&2; exit 1
		fi

		IMG=/tmp/eo1bian.img
		P1_MB=$(( $(du -cm --apparent-size /o/6x_bootscript /o/zImage /o/uInitrd /o/eo1.dtb /o/rootfs.img /o/release/patches/10-eo1.tar.gz | tail -1 | cut -f1) + 160 ))
		case "$CACHE_MB" in ""|*[!0-9]*) echo "ERROR: CACHE_MB must be a non-negative integer" >&2; exit 1 ;; esac
		if [ "$CACHE_MB" -gt 0 ]; then
			TOTAL_MB=$(( P1_MB + CACHE_MB ))
			truncate -s "${TOTAL_MB}M" "$IMG"
			printf "label: dos\nstart=2048, size=%d, type=c, bootable\nstart=%d, type=83\n" \
				$(( (P1_MB - 1) * 2048 )) $(( P1_MB * 2048 )) | sfdisk -q "$IMG"
			mkfs.vfat -F 32 -n EO1BIAN --offset 2048 "$IMG" $(( (P1_MB - 1) * 1024 )) >/dev/null
			mkfs.ext4 -q -L CACHE -O ^metadata_csum_seed \
				-E "offset=$(( P1_MB * 1048576 )),lazy_itable_init=0,lazy_journal_init=0" \
				"$IMG" "${CACHE_MB}M"
			echo "added ${CACHE_MB}M ext4 CACHE partition for /media/eo1gallery"
		else
			truncate -s "${P1_MB}M" "$IMG"
			printf "label: dos\nstart=2048, type=c, bootable\n" | sfdisk -q "$IMG"
			mkfs.vfat -F 32 -n EO1BIAN --offset 2048 "$IMG" $(( (P1_MB - 1) * 1024 )) >/dev/null
		fi

		M="-i ${IMG}@@1M"
		mcopy $M /o/6x_bootscript /o/zImage /o/uInitrd /o/eo1.dtb /o/rootfs.img ::/
		mmd $M ::/patches ::/logs ::/state ::/ssh
		mcopy $M /o/release/patches/10-eo1.tar.gz ::/patches/
		mcopy $M /src/stick/eo1.txt /src/stick/README.txt ::/
		mcopy $M /o/state-default/splash.fb.gz /o/state-default/last.jpg ::/state/
		printf "Put your SSH public key in a file named authorized_keys in this folder to turn SSH on.\r\n" > /tmp/r.txt
		mcopy $M /tmp/r.txt ::/ssh/README.txt
		printf "%s\n" "$EO1_VERSION" > /tmp/v.txt && mcopy $M /tmp/v.txt ::/EO1BIAN-VERSION.txt

		mdir $M ::/ | tail -15
		rm -f "/o/release/eo1bian-${EO1_VERSION}.img.xz" "/o/release/eo1bian-${EO1_VERSION}.zip"
		xz -T0 -6 -c "$IMG" > "/o/release/eo1bian-${EO1_VERSION}.img.xz"
		mkdir -p /tmp/tree && mcopy -s $M ::/* /tmp/tree/
		(cd /tmp/tree && zip -q -r -6 "/o/release/eo1bian-${EO1_VERSION}.zip" .)
		cd /o/release
		sha256sum "eo1bian-${EO1_VERSION}.img.xz" > "eo1bian-${EO1_VERSION}.img.xz.sha256"
		sha256sum "eo1bian-${EO1_VERSION}.zip" > "eo1bian-${EO1_VERSION}.zip.sha256"
	'

echo "==> Full image ready in out/release/:"
ls -lh "$REL_POSIX/eo1bian-${VERSION}"*
cat "$REL_POSIX/eo1bian-${VERSION}.zip.sha256" "$REL_POSIX/eo1bian-${VERSION}.img.xz.sha256"
