# Offline release verification and proposed bootstrap

## Existing behavior

The public curl and PowerShell routes were observed redirecting to mutable master scripts.
HUTCH_REF pins neither those bytes nor every dependency. The updater in hutch/install.py also
selects the latest installer for a numbered update. Starting in 0.65.3 the shell and PowerShell
installers require a single Hutch universal wheel matching the requested numbered release and
its SHA-256. Missing release metadata stops installation. Explicit branch installs still use
source archives. The bootstrap script itself and transitive dependencies remain unpinned. Those paths do not meet a managed host's
exact-version requirements. The repository release workflow generates SHA256SUMS alongside
the installers, sdist and wheel. A checksum from the same download channel provides no
independent statement about the publisher.

## What can be checked now

Use a trusted copy of the checker and an independently approved digest of SHA256SUMS.
In an exclusive, local staging directory place that manifest, the installer for the target OS
and the exact release wheel. Never put credentials or user files in staging.

```sh
python -I -B scripts/verify_release.py --folder "$STAGE" --platform linux \
  --version "$EXACT_VERSION" --manifest-sha256 "$TRUSTED_MANIFEST_SHA256"
```

This read-only check accepts linux, macos or windows and a stable three-component version.
It requires the exact current four-entry manifest format, checks the selected installer and wheel
as regular local files and rejects missing, duplicated, unexpected or mismatched metadata.
Exit 0 returns verified JSON with byte counts. Exit 1 reports a blocked verification. Exit 2
means invalid command syntax. No code is executed from the bundle. The check does not verify
an sdist, dependencies, provenance, browser, signature or installed environment. Never execute
a file solely on the strength of an earlier check of a mutable path.

## Proposal only

* Reserve GET /v1/releases/{version}/{os}/{arch}/manifest.json for a version-specific catalog.
  No moving alias or content negotiation. Serve application/json over HTTPS. Require an immutable
  catalog digest pinned by the host. A separate short-lived discovery document may advertise new
  versions but cannot authorize installation. Use immutable caching only for digest-addressed bytes.
  Return JSON error codes and a non-2xx response for missing targets or versions.
* Bind package, platform, ABI, minimum supported OS, driver/browser requirements, protocol range,
  exact sizes and SHA-256 for Python, all wheels, installer and tools. Include a notice inventory,
  SBOM digest and a signed build provenance reference binding commit, workflow identity and output
  digests. Verify signatures using an established verifier and a host-approved trust root. Refuse
  missing or untrusted evidence. Do not treat a Git tag alone as immutable.
* Use private staging, bounded HTTPS transfers with trusted proxy/CA configuration, origin checks
  on redirects, explicit lengths and digests. Refuse HTML, partial content, archive fallbacks,
  invalid versions and unknown targets. Recheck cached bytes on every reuse. Materialize only
  verified artifacts inside the exclusive stage and use an offline dependency lock. A managed
  host never executes a changing remote shell script.
* Follow the [host contract](embedded.md). Preserve the old active generation until the new
  runtime passes a local readiness probe. Atomically replace the pointer, journal the outcome
  and retain one verified compatible previous generation. Verify it again before rollback.
  Refuse a downgrade across an irreversible profile format change. After interruption reconcile
  the pointer and verified journal rather than replaying an install blindly.

No endpoint, signing service or change to the live bootstrap is implied by this proposal.
