#!/usr/bin/env bash
# Puts ffmpeg.exe, ffprobe.exe and their DLLs in build/ffmpeg/, which the spec bundles.
# LGPL shared build from https://github.com/BtbN/FFmpeg-Builds. Used locally and in CI.
set -euo pipefail

FFMPEG_ZIP="ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip"
FFMPEG_URL="https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/$FFMPEG_ZIP"

cd "$(dirname "$0")/../.."
if [ -f build/ffmpeg/ffmpeg.exe ]; then
  exit 0
fi

rm -rf build/ffmpeg-download build/ffmpeg
mkdir -p build/ffmpeg-download build/ffmpeg
curl -fsSL --retry 3 -o "build/ffmpeg-download/$FFMPEG_ZIP" "$FFMPEG_URL"
uv run --no-project python -I -m zipfile -e "build/ffmpeg-download/$FFMPEG_ZIP" build/ffmpeg-download/
cp build/ffmpeg-download/*/bin/{ffmpeg.exe,ffprobe.exe,*.dll} build/ffmpeg/
cp build/ffmpeg-download/*/LICENSE.txt build/ffmpeg/
rm -rf build/ffmpeg-download
