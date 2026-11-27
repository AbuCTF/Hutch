# Hardened nested Cage

Hutch's fenced headed display is built from Cage commit
`e6aa30e92b0a64e03b232edbc25c99fb2b86c6ff` plus `hutch-hardening.patch`.
The patch compiles out Xwayland, removes the export-dmabuf, screencopy, virtual
keyboard and virtual pointer globals, adds a fail-closed bounded nested output
size, and makes compositor termination stop its primary keeper process.

`build.sh` is an offline build: its first argument is an existing Cage Git
repository containing the pinned commit. It creates a detached temporary
worktree, applies the hash-pinned patch, checks the exact host toolchain, and
only writes the verified binary to the requested output path. It never fetches
source or packages. The build directory is always a direct child of the source
worktree so release builds do not embed a variable relative source path.

Example, after separately acquiring the pinned upstream repository and the
reviewed Meson/Ninja toolchain:

```sh
PATH=/path/to/pinned-build-tools/bin:$PATH \
  vendor/cage/build.sh /path/to/cage /tmp/hutch-cage
sha256sum -c vendor/cage/SHA256SUMS --ignore-missing
```

The BBP installer copies the already-built, reviewed artifact into a root-owned
location. It must not clone, download dependencies, patch, or compile during an
operator install. Cage remains MIT licensed; the upstream license is included
next to the patch.
