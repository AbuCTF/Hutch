#!/usr/bin/env bash
set -euo pipefail

readonly COMMIT=e6aa30e92b0a64e03b232edbc25c99fb2b86c6ff
readonly PATCH_SHA256=7cc26758d3df9a70e3837d917cbf56b287f96b73e123ce70d54bba0e4d1038c4
readonly ARTIFACT_SHA256=297bfeb512cab7f6a98da8e06d1a728ae1879908d9fdc5c3ef25a8394080062c
readonly ARTIFACT_SIZE=82744
readonly MESON_VERSION=1.10.2
readonly NINJA_PREFIX=1.13.0
readonly GCC_VERSION=16.2.1
readonly BINUTILS_VERSION=2.47
readonly WLROOTS_VERSION=0.20.2
readonly WAYLAND_VERSION=1.26.0
readonly XKB_VERSION=1.13.2

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[ "$#" -eq 2 ] || die "usage: $0 CAGE_GIT_REPOSITORY OUTPUT"
source_repo=$(realpath "$1")
output=$(realpath -m "$2")
script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
patch="$script_dir/hutch-hardening.patch"

[ -d "$source_repo/.git" ] || die "Cage source must be a Git repository"
[ -f "$patch" ] || die "hardening patch is missing"
printf '%s  %s\n' "$PATCH_SHA256" "$patch" | sha256sum -c -
[ "$(git -C "$source_repo" cat-file -t "$COMMIT" 2>/dev/null || true)" = commit ] \
    || die "pinned Cage commit is unavailable"
[ "$(meson --version)" = "$MESON_VERSION" ] || die "Meson version mismatch"
case "$(ninja --version)" in
    "$NINJA_PREFIX"*) ;;
    *) die "Ninja version mismatch" ;;
esac
[ "$(cc -dumpfullversion)" = "$GCC_VERSION" ] || die "GCC version mismatch"
ld --version | sed -n '1p' | grep -Fq " $BINUTILS_VERSION" || die "binutils version mismatch"
[ "$(pkg-config --modversion wlroots-0.20)" = "$WLROOTS_VERSION" ] || die "wlroots version mismatch"
[ "$(pkg-config --modversion wayland-server)" = "$WAYLAND_VERSION" ] || die "Wayland version mismatch"
[ "$(pkg-config --modversion xkbcommon)" = "$XKB_VERSION" ] || die "xkbcommon version mismatch"

umask 077
build_root=$(mktemp -d "${TMPDIR:-/tmp}/hutch-cage-build.XXXXXX")
worktree="$build_root/src"
cleanup() {
    if [ -e "$worktree/.git" ]; then
        git -C "$source_repo" worktree remove --force "$worktree" >/dev/null 2>&1 || true
    fi
    rm -rf -- "$build_root"
}
trap cleanup EXIT INT TERM

git -C "$source_repo" worktree add --detach "$worktree" "$COMMIT" >/dev/null
git -C "$worktree" apply --check "$patch"
git -C "$worktree" apply "$patch"
git -C "$worktree" diff --check

export LC_ALL=C TZ=UTC
export SOURCE_DATE_EPOCH
SOURCE_DATE_EPOCH=$(git -C "$worktree" show -s --format=%ct "$COMMIT")
unset CFLAGS CPPFLAGS CXXFLAGS LDFLAGS

build_dir="$worktree/.hutch-build"
meson setup "$build_dir" "$worktree" --buildtype=release -Dman-pages=disabled
ninja -C "$build_dir"
artifact="$build_dir/cage"

[ "$(stat -c %s "$artifact")" = "$ARTIFACT_SIZE" ] || die "artifact size mismatch"
printf '%s  %s\n' "$ARTIFACT_SHA256" "$artifact" | sha256sum -c -
if readelf -Ws "$artifact" | grep -q wlr_xwayland; then
    die "artifact retains Xwayland symbols"
fi
ldd "$artifact" | grep -q 'not found' && die "artifact has an unresolved library"
[ "$($artifact -v)" = "Cage version 0.3.0-e6aa30e" ] \
    || die "artifact version mismatch"

install -D -m 0755 "$artifact" "$output"
printf '%s  %s\n' "$ARTIFACT_SHA256" "$output" | sha256sum -c -
