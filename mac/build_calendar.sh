#!/bin/sh
# Builds the calendar helper into mac/build/waffler-calendar (universal).
# The usage sentence is embedded in the binary too, so a run from a checkout
# can be asked for access the normal way.
set -e
cd "$(dirname "$0")"
mkdir -p build
for arch in arm64 x86_64; do
  swiftc -O -target "$arch-apple-macos13.0" \
    -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker calendar/Info.plist \
    -o "build/waffler-calendar-$arch" calendar/main.swift
done
lipo -create -output build/waffler-calendar build/waffler-calendar-arm64 build/waffler-calendar-x86_64
rm build/waffler-calendar-arm64 build/waffler-calendar-x86_64
# Ad-hoc sign for local runs; build_mac.sh re-signs with the real identity.
codesign --force --sign - build/waffler-calendar
echo "built mac/build/waffler-calendar"
