# Ubuntu PPA Packaging

This directory contains the Debian packaging template used by
`scripts/build-deb-source.sh`.

Supported PPA targets:

- Ubuntu 26.04 `resolute`

The package is amd64-only and requires NVIDIA driver/userspace packages 580 or
newer.

Run `scripts/check-ubuntu-package-build.sh resolute` to build and install the
package in a disposable container. The check opens the Qt window offscreen
with only required dependencies. Game Library needs the PySide6 Qt Network
binding. The plots need both Qt OpenGL and Qt OpenGL Widgets through pyqtgraph.

## Rust root daemon (`penguin-burnerd`)

Since 0.6.x the privileged root daemon is a compiled Rust binary built from the
bundled `burnerd/` crate. `debian/rules` (`override_dh_auto_build`) runs:

```
cargo build --release --locked --manifest-path burnerd/Cargo.toml
```

and installs the result to `/usr/libexec/penguin-burnerd` (0755, root-owned).
This package-owned file is an install source: explicit hardware-service setup
copies it to `/var/opt/penguin-burner/libexec/penguin-burnerd`, which is the
only path generated systemd units execute. `cargo` is a `Build-Depends`.
`CARGO_HOME` is redirected into `debian/cargo` so the build stays inside the
tree (matching `Rules-Requires-Root: no`).

### Offline Launchpad builds

Launchpad PPA builders have no network access. `scripts/build-deb-source.sh`
therefore exports the matching release tag into a temporary tree, runs
`cargo vendor --locked`, writes Cargo's project-local source replacement, and
includes the generated crates in the `.orig.tar.gz`. It proves the lockfile can
resolve with `cargo metadata --locked --offline` before signing the source.

The Launchpad build runs:

```text
cargo build --release --locked --offline --manifest-path burnerd/Cargo.toml
```

The vendor directory, Cargo configuration, source archives, and binary build
outputs are generated only below ignored `dist/` or temporary directories. They
are never committed to Git.

## Publish

From a clean checkout with the release tag available and a signing key in your
local GPG keyring:

```bash
scripts/publish-ppa.sh 0.9.0
```

That one command builds and validates the Resolute source package, uploads it
through Launchpad's anonymous passive-FTP endpoint, waits for Launchpad's amd64
build, prints its URL, and fails if the build fails. Pass a series name after
the version to publish only that target.

Signing is noninteractive: `scripts/release-gpg.sh` disables pinentry and checks
the key before building. An unprotected key signs without an unlock; a protected
key must already be unlocked in the GPG agent. Otherwise publication fails
before the build instead of opening a password dialog. Override the key with
`DEBSIGN_KEYID` and check it separately with:

```bash
scripts/release-gpg.sh --check KEY_ID
```

Build-status requests bypass cached responses, and progress is printed
immediately when output is redirected to a log. Repeating publication of an
accepted source resumes build monitoring without rebuilding or uploading it.

When retrying the same upstream version with a new Debian revision, reuse the
orig tarball already accepted by Launchpad so its immutable checksum does not
change:

```bash
version=0.9.0
PPA_ORIG_TARBALL="/path/to/penguin-burner_${version}.orig.tar.gz" \
  DEBIAN_REVISION=2 scripts/publish-ppa.sh "$version" resolute
```
