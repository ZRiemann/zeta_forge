#!/usr/bin/env bash
# Run one operator-selected Phase 4 verification step on Linux.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.."
if [[ $# != 3 || ! $1 =~ ^(deps|grpc|native)$ || ! $2 =~ ^(release|debug)$ ]]; then
    echo "Usage: bash tests/manual/native_delivery/phase4.sh deps|grpc|native release|debug EVIDENCE_DIR" >&2
    exit 2
fi
step=$1
profile=$2
evidence=$(realpath -e -- "$3")
jobs=${JOBS:-4}
if [[ ! -d $evidence || ! -O $evidence || ! $jobs =~ ^[1-9][0-9]*$ || $evidence == "$PWD"/* ]]; then
    echo "Use a private temporary directory outside Forge and a positive JOBS count." >&2
    exit 2
fi
if [[ ! -f $evidence/.forge-phase4 ]]; then
    [[ -z $(ls -A "$evidence") ]] || { echo "Expected an empty evidence directory" >&2; exit 2; }
    printf '%s\n' "$PWD" >"$evidence/.forge-phase4"
fi
[[ $(cat "$evidence/.forge-phase4") == "$PWD" ]] || exit 2
command -v bwrap >/dev/null || { echo "This isolated check requires bubblewrap" >&2; exit 1; }
export ZETA_INSTALL_ROOT="$evidence/installed" PYTHONDONTWRITEBYTECODE=1
unset ZETA_INSTALL_PREFIX ZETA_DEPS_CMAKE_DIR DESTDIR LD_LIBRARY_PATH
prefix="$ZETA_INSTALL_ROOT/${profile^}"
fixture=tests/manual/native_delivery
log="$evidence/$step-$profile.log"
trap 'echo "Phase 4 $step $profile exit=$? log=$log"' EXIT
exec > >(tee "$log") 2>&1
git rev-parse HEAD
git status --short >"$evidence/$step-$profile.status"
git -C 3rd/grpc ls-tree HEAD third_party/abseil-cpp

# Keep CMake trees, receipts and new lock generations out of the checkout.
mounts=(--bind / / --dev /dev --proc /proc --ro-bind "$PWD/3rd" "$PWD/3rd")
for path in build builder/{deps,grpc,hpx,folly,nng}/build; do
    mkdir -p "$evidence/$path"
    mounts+=(--bind "$evidence/$path" "$PWD/$path")
done
if [[ -d build/conan-state && ! -e $evidence/build/conan-state ]]; then
    cp -a build/conan-state "$evidence/build/"
fi
forge() {
    bwrap "${mounts[@]}" python3 -B zbuild.py "$@" --profile "$profile" -j "$jobs"
}
case "$step" in
    deps) targets=(deps); grpc=OFF ;;
    grpc) targets=(deps grpc); grpc=ON ;;
    native) targets=(deps grpc hpx folly nng); grpc=ON ;;
esac
if [[ ${PREVIEW:-0} == 1 ]]; then
    forge doctor deps
    forge build "${targets[@]}" --dry-run
    forge install "${targets[@]}" --dry-run
    exit 0
fi

other="$ZETA_INSTALL_ROOT/Debug"
if [[ $profile == debug ]]; then
    other="$ZETA_INSTALL_ROOT/Release"
fi
record="$evidence/$step-$profile.${other##*/}"
python3 "$fixture/profile_snapshot.py" "$other" >"$record.before.json"
verify_other_profile() {
    local status=$?
    if ! python3 "$fixture/profile_snapshot.py" "$other" >"$record.after.json" ||
        ! cmp "$record.before.json" "$record.after.json"; then
        echo "Unexpected change in $other. Check $record.{before,after}.json" >&2
        status=1
    elif (( status == 0 )); then
        echo "PASS $step $profile"
    fi
    echo "Phase 4 $step $profile exit=$status log=$log"
    exit "$status"
}
trap verify_other_profile EXIT
forge build "${targets[@]}"
forge install "${targets[@]}"
test ! -e "$prefix/include/absl"
test ! -e "$prefix/lib/libabsl_strings.a"
export PKG_CONFIG_LIBDIR="$prefix/lib/pkgconfig"
unset PKG_CONFIG_PATH
pkg-config --modversion absl_strings
pkg-config --static --libs absl_int128
if [[ $grpc == ON ]]; then
    pkg-config --static --libs grpc++ protobuf
fi
probe="$evidence/probes/$step-$profile"
cmake -S "$fixture/abseil" -B "$probe" -G Ninja -DCMAKE_BUILD_TYPE="${profile^}" \
    -DCMAKE_INSTALL_PREFIX="$prefix" -DWITH_GRPC="$grpc"
cmake --build "$probe" --target abseil-probe --parallel "$jobs" --verbose
"$probe/abseil-probe"
if [[ $step == native ]]; then
    cmake -S "$fixture" -B "$probe/all" -G Ninja -DCMAKE_BUILD_TYPE="${profile^}" \
        -DCMAKE_INSTALL_PREFIX="$prefix" -DFORGE_FULL_NATIVE=ON
    cmake --build "$probe/all" --parallel "$jobs" --verbose
    ctest --test-dir "$probe/all" --output-on-failure --no-tests=error
    python3 "$fixture/rust_smoke.py" "$prefix" "$probe/rust-smoke"
fi
