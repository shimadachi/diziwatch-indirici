#!/usr/bin/env bash
# Builds dist/diziwatch-indirici.exe from Linux, using Windows Python under Wine in Docker.
# Releases are built natively on Windows by .github/workflows/build.yml; this is for local builds.
set -euo pipefail

# Official ICU build, only used while building (see icuuc-shim.def).
ICU_VERSION="79.1"
ICU_MAJOR="${ICU_VERSION%%.*}"
ICU_URL="https://github.com/unicode-org/icu/releases/download/release-$ICU_VERSION/icu4c-$ICU_VERSION-Win64-MSVC2026.zip"

root="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$root"
mkdir -p build

# Same dependency versions as uv.lock.
uv export --frozen --no-dev --no-hashes --no-emit-project > build/requirements-windows.txt

packaging/windows/fetch-ffmpeg.sh

# Wine has no icuuc.dll, which Qt6Core needs; see icuuc-shim.def. Built once into build/icu/.
if [ ! -f build/icu/icuuc.dll ]; then
  rm -rf build/icu-download build/icu
  mkdir -p build/icu-download build/icu
  curl -fL --retry 3 -o build/icu-download/icu.zip "$ICU_URL"
  uv run --no-project python -I -m zipfile -e build/icu-download/icu.zip build/icu-download/
  cp "build/icu-download/bin64/icuuc$ICU_MAJOR.dll" "build/icu-download/bin64/icudt$ICU_MAJOR.dll" build/icu/
  sed "s/@V@/$ICU_MAJOR/g" packaging/windows/icuuc-shim.def > build/icu/icuuc.def
  rm -rf build/icu-download
  docker run --rm -v "$root/build/icu":/icu -w /icu tobix/pywine:3.12 sh -c '
    set -e
    apt-get update -qq >/dev/null
    apt-get install -y -qq gcc-mingw-w64-x86-64 >/dev/null
    printf "int __stdcall DllMain(void *h, unsigned r, void *p) { return 1; }\n" > stub.c
    x86_64-w64-mingw32-gcc -shared -nostdlib -o icuuc.dll stub.c icuuc.def -Wl,-e,DllMain
    rm stub.c
    chown '"$(id -u):$(id -g)"' icuuc.dll
  '
fi

docker run --rm -v "$root":/src -w /src tobix/pywine:3.12 sh -c '
  set -e
  cp build/icu/*.dll "$WINEPREFIX/drive_c/windows/system32/"
  wine python -m pip install --disable-pip-version-check -q -r build/requirements-windows.txt pyinstaller
  wine python -m PyInstaller --noconfirm --clean \
    --distpath dist --workpath build/pyinstaller packaging/windows/diziwatch-indirici.spec
  chown -R '"$(id -u):$(id -g)"' dist build
'

echo "Built: $root/dist/diziwatch-indirici.exe"
