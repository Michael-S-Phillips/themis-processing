#!/usr/bin/env bash
# Build Davinci 3.01 plus the ISIS3 I/O module (isis3.dvio, ported to ISIS 9) on Linux x86_64 (UA HPC, 2026-12-16).
# One build serves both the atmospheric correction and the runbook chain (THEMIS_DAVINCI_ENV and
# THEMIS_DAVINCI_RUNBOOK_ENV point to the same davinci.env). Source trees are copied from the Mac build:
#   $ROOT/src/davinci_core   ~/src/davinci-x86/davinci_core (dv_3_01 core, config.guess refreshed)
#   $ROOT/src/library        ~/local/davinci/share/davinci/library (dv_3_01 library)
#   $ROOT/src/iomod_isis3    this repo's pipeline/iomod_isis3
# Conda prefixes: $ROOT/envs/isis (ISIS 9.0.0 and libraries), $ROOT/envs/build (gcc 12, autotools).
set -euo pipefail
ROOT="${THEMIS_ROOT:-/groups/sbyrne/phillipsm/themis}"
P="$ROOT/envs/isis"; B="$ROOT/envs/build"; PREFIX="$ROOT/davinci"; D="$ROOT/src/davinci_core"
export PATH="$B/bin:$PATH"; CC="$B/bin/x86_64-conda-linux-gnu-gcc"; CXX="$B/bin/x86_64-conda-linux-gnu-g++"

if [ "${1:-all}" != module ]; then      # `module` rebuilds isis3.dvio only
cd "$D"
find . \( -name '*.o' -o -name '*.lo' -o -name '*.la' -o -name '*.a' -o -name '*.so' -o -name '*.dvio' \) -delete
find . -name .libs -type d -prune -exec rm -rf {} +
find . \( -name config.status -o -name config.log -o -name config.cache \) -delete; rm -f davinci config.h
# rsync keeps times, but touch the generated autotools files so make does not try to regenerate them
find . \( -name aclocal.m4 \) -exec touch {} +; sleep 1; find . -name configure -exec touch {} +; find . \( -name 'config.h.in' -o -name Makefile.in \) -exec touch {} +

echo "==> configure"
./configure --prefix="$PREFIX" --with-hdf5="$P" --with-readline="$P" --with-cfitsio="$P" --with-libxml2="$P" \
  CC="$CC" CXX="$CXX" CPPFLAGS="-I$P/include -I$P/include/libxml2 -DNDEBUG" \
  LDFLAGS="-L$P/lib -Wl,-rpath,$P/lib -Wl,-rpath-link,$P/lib" PKG_CONFIG_PATH="$P/lib/pkgconfig" \
  CFLAGS="-std=gnu89 -O2 -fcommon -fPIC -Wno-error -Wno-implicit-int -Wno-implicit-function-declaration -Wno-incompatible-pointer-types -Wno-int-conversion -Wno-return-type" \
  CXXFLAGS="-O2 -std=gnu++11 -fPIC"
echo "==> build (single job) + install"
make
make install
fi

echo "==> isis3.dvio (ISIS 9)"
mkdir -p "$PREFIX/lib/davinci"
"$CXX" -std=c++17 -fPIC -O2 -w -DHAVE_CONFIG_H -I"$D" -I"$D/libltdl" -I"$D/iomedley" -I"$P/include/isis" -I"$P/include" \
  -I"$P/include/qt" -I"$P/include/qt/QtCore" -I"$P/include/qt/QtXml" -c "$ROOT/src/iomod_isis3/iomod_isis3.9.C" -o "$ROOT/src/iomod_isis3.9.o"
"$CXX" -shared -o "$PREFIX/lib/davinci/isis3.dvio" "$ROOT/src/iomod_isis3.9.o" -L"$P/lib" -lisis -lQt5Core -lQt5Xml -Wl,-rpath,"$P/lib" -Wl,-rpath-link,"$P/lib"

mkdir -p "$PREFIX/share/davinci/library" "$PREFIX/etc"
rsync -a "$ROOT/src/library/" "$PREFIX/share/davinci/library/"
cat > "$PREFIX/etc/davinci.env" <<ENV
export DV_HOME="$PREFIX/share/davinci"
export DV_LIB="$PREFIX/share/davinci/library"
export DV_SCRIPT_FILES="$PREFIX/share/davinci/library/script_files"
export DV_MOD_PATH="$PREFIX/lib/davinci"
export DV_OS="linux"
export DV_VIEWER="\${DV_VIEWER:-true}"
export DV_GDAL_PATH="\${DV_GDAL_PATH:-$P/bin}"
export PATH="$PREFIX/bin:$PREFIX/share/davinci/library/bin:\$PATH"
ENV
echo "==> BUILD_DONE"
