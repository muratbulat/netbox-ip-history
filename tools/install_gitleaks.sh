#!/usr/bin/env sh
# Install the pinned gitleaks release into $1 (default: $RUNNER_TEMP/bin), verified by its SHA-256.
# Used by the release and security workflows; bump VERSION and SHA256 together.
set -eu
VERSION=8.30.1
SHA256=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb
DEST=${1:-${RUNNER_TEMP:-/tmp}/bin}
ARCHIVE=gitleaks_${VERSION}_linux_x64.tar.gz
WORK=$(mktemp -d)
curl -fsSL -o "$WORK/$ARCHIVE" "https://github.com/gitleaks/gitleaks/releases/download/v${VERSION}/${ARCHIVE}"
echo "${SHA256}  $WORK/$ARCHIVE" | sha256sum -c -
mkdir -p "$DEST"
tar -xzf "$WORK/$ARCHIVE" -C "$DEST" gitleaks
rm -rf "$WORK"
"$DEST/gitleaks" version
