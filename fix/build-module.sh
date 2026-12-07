#!/bin/sh
# Builds PipeWire's raop-sink module with raop-retransmit.patch and
# rtp-timestamp-continuity.patch (+ raop-dacp.patch: Sonos buttons) for the installed
# (or given) PipeWire version, and optionally installs it for the current user.
#
#   ./build-module.sh              build for the installed version
#   ./build-module.sh 1.6.13       build for a given version (git tag)
#   ./build-module.sh --install    build + copy the module + systemd drop-in
#   PATCHES="rtp-stream-update-properties-1.0 raop-dacp" ./build-module.sh --install
#                                  only these patches (space-separated names), e.g. for an
#                                  older PipeWire (1.0.x) the two fixes don't apply to
#
# Sources are cloned to build/pipewire-<version> next to this script. Only the module
# is compiled, with gcc; meson is not needed. Restarting PipeWire is left to you
# because it interrupts playback for a few seconds.
set -e
cd "$(dirname "$0")"
REPO=$PWD

INSTALL=0
VER=
for a in "$@"; do
	case "$a" in
	--install) INSTALL=1 ;;
	*) VER=$a ;;
	esac
done
[ -n "$VER" ] || VER=$(pipewire --version | sed -n 's/^Linked with libpipewire //p')
[ -n "$VER" ] || { echo "cannot tell the installed PipeWire version" >&2; exit 1; }

# want <name>: is this patch selected? Default (PATCHES unset): all three.
want() { case " ${PATCHES:-raop-retransmit rtp-timestamp-continuity raop-dacp} " in *" $1 "*) return 0 ;; esac; return 1; }

SRC=build/pipewire-$VER
if [ ! -d "$SRC/.git" ]; then
	mkdir -p build
	git -c advice.detachedHead=false clone -q --depth 1 --branch "$VER" https://gitlab.freedesktop.org/pipewire/pipewire.git "$SRC"
fi
git -C "$SRC" checkout -q -- .
if want raop-retransmit && ! git -C "$SRC" apply "$REPO/raop-retransmit.patch"; then
	echo "raop-retransmit.patch does not apply to PipeWire $VER." >&2
	echo "If $VER already contains upstream commit d56d5fa8 (raop: implement retransmission)," >&2
	echo "the fix is not needed any more: remove it (see README.md: Odinstalace)." >&2
	exit 1
fi
if want rtp-timestamp-continuity && ! git -C "$SRC" apply "$REPO/rtp-timestamp-continuity.patch"; then
	echo "rtp-timestamp-continuity.patch does not apply to PipeWire $VER." >&2
	echo "If $VER already contains upstream commit 593bfe23 (fix the sender timestamp alignment)," >&2
	echo "drop the patch from this script." >&2
	git -C "$SRC" checkout -q -- .
	exit 1
fi

# PipeWire 1.0.x lacks rtp_stream_update_properties(), which raop-dacp.patch calls.
if want rtp-stream-update-properties-1.0 && ! git -C "$SRC" apply "$REPO/rtp-stream-update-properties-1.0.patch"; then
	echo "rtp-stream-update-properties-1.0.patch does not apply to PipeWire $VER (only for 1.0.x)." >&2
	git -C "$SRC" checkout -q -- .
	exit 1
fi
if want raop-dacp && ! git -C "$SRC" apply "$REPO/raop-dacp.patch"; then
	echo "raop-dacp.patch does not apply to PipeWire $VER; update it." >&2
	git -C "$SRC" checkout -q -- .
	exit 1
fi

OUT=$REPO/build/libpipewire-module-raop-sink-$VER.so
sed "s/@VERSION@/$VER/" "$REPO/config.h.in" > "$SRC/config.h"
(cd "$SRC" && gcc -O2 -g -fPIC -shared -fvisibility=hidden -D_GNU_SOURCE -std=gnu11 \
	-I. -Isrc -Isrc/modules -Ispa/include $(pkg-config --cflags libpipewire-0.3 openssl) \
	src/modules/module-raop-sink.c src/modules/module-raop/rtsp-client.c src/modules/module-rtp/stream.c \
	-o "$OUT" $(pkg-config --libs libpipewire-0.3 openssl) -lm -Wl,-z,defs)
git -C "$SRC" checkout -q -- .
rm -f "$SRC/config.h"
echo "built $OUT"

[ "$INSTALL" = 1 ] || exit 0

INSTALLED=$(pipewire --version | sed -n 's/^Linked with libpipewire //p')
if [ "$VER" != "$INSTALLED" ]; then
	echo "not installing: built for $VER but PipeWire $INSTALLED is installed" >&2
	exit 1
fi
MODDIR=$HOME/.local/lib/pipewire-0.3-raopfix
SYSDIR=$(pkg-config --variable=moduledir libpipewire-0.3)
DROPIN=$HOME/.config/systemd/user/pipewire.service.d/raop-retransmit.conf
mkdir -p "$MODDIR" "$(dirname "$DROPIN")"
# Never overwrite the module in place: the running PipeWire has it mapped and would crash.
# Write a new file and rename it over the old one; PipeWire keeps the old copy until restarted.
cp "$OUT" "$MODDIR/.libpipewire-module-raop-sink.so.new"
mv -f "$MODDIR/.libpipewire-module-raop-sink.so.new" "$MODDIR/libpipewire-module-raop-sink.so"
cat > "$DROPIN" <<EOF
# Patched raop-sink (answers AirPlay retransmit requests), built by $REPO/build-module.sh for PipeWire $VER.
# Remove this file to go back to the stock module.
[Service]
Environment=PIPEWIRE_MODULE_DIR=$MODDIR:$SYSDIR
EOF
systemctl --user daemon-reload
echo "installed for PipeWire $VER; activate with:"
echo "  systemctl --user restart pipewire pipewire-pulse wireplumber"
