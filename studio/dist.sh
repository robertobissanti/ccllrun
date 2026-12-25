#!/usr/bin/env bash
# Pacchetti della release da HEAD: app macOS (zip) e CLI + Studio web (tar.gz).
set -euo pipefail
cd "$(dirname "$0")/.."
version="$(plutil -extract CFBundleShortVersionString raw studio/native/Info.plist)"
out="$PWD/dist"; tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$out" "$tmp/src"

git archive HEAD | tar -x -C "$tmp/src"
make -C "$tmp/src/studio"
codesign --verify --strict "$tmp/src/studio/ccllrun Studio.app"
rm -f "$out"/ccllrun-*
ditto -c -k --norsrc --keepParent "$tmp/src/studio/ccllrun Studio.app" "$out/ccllrun-Studio-$version-macos-arm64.zip"
git archive --format=tar.gz --prefix="ccllrun-$version/" -o "$out/ccllrun-$version-linux-windows-wsl2.tar.gz" HEAD \
  ccllrun proxy.py ggufinfo.py tune.py config.example.json LICENSE README.md README_it.md examples \
  docs/screenshots studio/server.py studio/permtool.py studio/web studio/native/LICENSE.DStudio
(cd "$out" && shasum -a 256 ccllrun-*.zip ccllrun-*.tar.gz > SHA256SUMS.txt && cat SHA256SUMS.txt)
