#!/bin/sh
# Usage: check.sh [scheme] [result bundle]. DEVICE picks the simulator: a name, or an id.
set -e
xcodegen generate -q
case "${DEVICE:=iPhone 17}" in
  ????????-????-????-????-????????????) where="id=$DEVICE" ;;
  *) where="name=$DEVICE" ;;
esac
exec xcodebuild test -quiet -project Tally.xcodeproj -scheme "${1:-Tally}" -derivedDataPath .build \
  -destination "platform=iOS Simulator,$where" ${2:+-resultBundlePath "$2"}
