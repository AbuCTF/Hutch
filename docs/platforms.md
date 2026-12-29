# Embedded browser platform matrix

Scope is the core Python package, Playwright driver, a new private profile and an installed browser.
“Supported” identifies an exercised configuration. “Unverified” needs a native run. No desktop, service
manager, shell installer or application-specific integration is required. Use Python 3.10 or newer with
compatible wheels, a writable local profile root, a browser matching the host OS and architecture, and
the browser's shared libraries and sandbox. Pass `driver="playwright", private=True, headless=True`.
Use loopback networking for the fixtures. No existing profiles are needed.

| Runtime | Status | Prerequisites and validation |
|---|---|---|
| Native Linux x86-64 | Supported | glibc, Chrome and its libraries, sandbox available to a non-root user. Local configuration uses CPython 3.14.10 and Chrome 158.0.8127.88. Run the core tests below. Other architectures unverified. |
| Native macOS | Unverified | Matching Intel or Apple Silicon Python and Chrome app executable, writable local temporary storage. Run core tests on each architecture. |
| Native Windows | Unverified | Use [the agent pack](../WINDOWS_AGENT_PROMPT.md) under non-elevated PowerShell with CPython 3.14 x64, venv, reviewed wheels and machine-wide Chrome. Check native process drain, cleanup and JSON report. ARM64 needs a separate lock and validation. |
| WSL with Linux browser | Unverified | Linux interpreter, executable and sandbox inside the same distribution. Set explicit local paths as below. Run core tests and shutdown drill on a disposable distribution. |
| WSL with Windows browser | Unsupported | No managed bridge, Windows transport, path conversion, cross-OS ownership or shutdown protocol. Use an entirely native Windows runtime or a Linux browser in the distribution. |
| Containers and CI | Unverified | Match underlying host architecture and wheel ABI. Use a non-root account, permitted browser sandbox, sufficient shared memory and writable ephemeral storage. Run core tests inside the image. Headed mode additionally needs a working display. |

## Core tests

Use a disposable user environment in the checkout with HOME, TMPDIR, XDG folders, HUTCH_HOME and
HUTCH_BASE_DIR pointing at distinct empty child directories. Install the checkout with the dev extra
in a disposable venv. Set HUTCH_CHROME to the trusted local executable. From that environment run

```sh
python -m pytest -q -rs tests/test_embedded.py tests/test_runtime_platform.py
```

The consumer uses a generated page. The WSL path tests simulate Linux path semantics without a
browser. A Linux simulation or a skipped test does not validate WSL, Windows or macOS. Keep
private roots separate for simultaneous clients. Verify the expected snapshot before declaring ready.

## WSL migration and ownership

WSL detection uses the Linux kernel release or /proc/version. Supply an explicit absolute Linux
`Pool(base_dir=...)` or HUTCH_BASE_DIR. Give each caller a fresh root on the distribution filesystem,
including HOME, HUTCH_HOME, XDG directories, TMPDIR, TEMP, TMP, profiles, downloads and venv.
Use a distribution-local PATH and browser. Do not inherit Windows application directories. The
profile lookup now uses the Linux default only. Desktop opening no longer forwards URLs to Windows.
Callers that relied on automatic Windows profile discovery must launch a native Windows process
with a fresh Windows profile instead. Never transfer a user profile.

`browser.wsl_path` is the single WSL path check. It preserves local spelling and refuses Windows drive,
UNC, standard drive mounts, ambiguous relative paths and Windows executables. It checks link targets.
It does not map paths between systems or certify custom bind mounts. Supply owned, trusted roots
without external writers. Explicit save destinations must also be Linux paths. No support is claimed
for nonstandard mounts or a shared Windows cache.

Chrome is a Linux child. The private debugging pipe, relay, loopback sockets and process handles
stay inside the distribution. Close the pool before exiting. On process loss discard handles, never
reuse cached target IDs or repeat writes. No signal or PID is forwarded to Windows. A distribution
shutdown can prevent cleanup callbacks. In a dedicated throwaway WSL environment only, a platform
operator should verify restart after externally stopping that distribution during a local fixture.
Verify no previous connection is accepted, recovery uses a fresh owned root and no automatic action
replay occurs. Never stop a shared distribution. This drill has not been performed here.
