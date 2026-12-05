#!/bin/bash
# Small FFmpeg program for the bridge: reads RTSP / HTTP camera video (H.264, H.265, MJPEG) and writes JPEG pictures to
# a pipe. Nothing else is enabled (no TLS, no audio, no hardware). LGPL build (no GPL parts).
#   build.sh arm64-v8a|x86_64 OUTFILE      Android program (needs $ANDROID_NDK_HOME)
#   build.sh host OUTFILE                   same feature set for this Linux machine (to test the flags in CI)
set -euo pipefail
ABI="$1"; OUT="$(realpath -m "$2")"
VER="${FFMPEG_VERSION:-7.1}"
API=24
WORK="${FFMPEG_WORK:-$(mktemp -d)}"
cd "$WORK"
[ -d "ffmpeg-$VER" ] || curl -fsSL "https://ffmpeg.org/releases/ffmpeg-$VER.tar.xz" | tar xJ
cd "ffmpeg-$VER"
make distclean >/dev/null 2>&1 || true

FEATURES=(
  --disable-everything --disable-autodetect --disable-doc --disable-debug --enable-small
  --disable-ffplay --disable-ffprobe --enable-ffmpeg --enable-static --disable-shared --enable-pic
  --enable-avcodec --enable-avformat --enable-avfilter --enable-swscale --enable-network
  --enable-protocol=tcp,udp,rtp,http,file,pipe
  --enable-demuxer=rtsp,rtp,sdp,mjpeg,mpjpeg,h264,hevc,mov,mpegts,flv,matroska
  --enable-decoder=h264,hevc,mjpeg
  --enable-parser=h264,hevc,mjpeg
  --enable-encoder=mjpeg --enable-muxer=image2pipe,mjpeg
  --enable-filter=fps,scale,format,null,buffer,buffersink
  --enable-bsf=h264_mp4toannexb,hevc_mp4toannexb
)

if [ "$ABI" = host ]; then
  ./configure "${FEATURES[@]}" --disable-x86asm
else
  : "${ANDROID_NDK_HOME:?set ANDROID_NDK_HOME}"
  TC="$ANDROID_NDK_HOME/toolchains/llvm/prebuilt/linux-x86_64/bin"
  case "$ABI" in
    arm64-v8a) ARCH=aarch64; TRIPLE=aarch64-linux-android; EXTRA=() ;;
    x86_64)    ARCH=x86_64;  TRIPLE=x86_64-linux-android;  EXTRA=(--disable-x86asm) ;;
    *) echo "unknown ABI $ABI"; exit 2 ;;
  esac
  ./configure "${FEATURES[@]}" "${EXTRA[@]}" --target-os=android --arch="$ARCH" --enable-cross-compile \
    --cc="$TC/${TRIPLE}${API}-clang" --cxx="$TC/${TRIPLE}${API}-clang++" --nm="$TC/llvm-nm" --ar="$TC/llvm-ar" \
    --ranlib="$TC/llvm-ranlib" --strip="$TC/llvm-strip" --extra-ldflags="-Wl,-z,max-page-size=16384"
fi
make -j"$(nproc)" ffmpeg >/dev/null
mkdir -p "$(dirname "$OUT")"
cp ffmpeg "$OUT"
if [ "$ABI" = host ]; then strip "$OUT"; else "$TC/llvm-strip" "$OUT"; fi
ls -l "$OUT"
