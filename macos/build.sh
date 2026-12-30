#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Run from the repository root after installing macos/requirements.txt
# and generating translations with make -C po local.
set -euo pipefail

version=$(python3 -c 'from bleachbit.SystemInformation import get_version; print(get_version())')
dmg="$PWD/dist/BleachBit-wx-$version-macos-arm64.dmg"
work=$(mktemp -d)
# The frozen executable reports the physical path (/private/var on macOS).
work=$(cd "$work" && pwd -P)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/image" "$work/home" build/macos
export BLEACHBIT_TEST_OPTIONS_DIR="$work/home/.config/bleachbit"
export PYINSTALLER_CONFIG_DIR="$PWD/build/macos"

sips -s format icns bleachbit.png --out build/macos/BleachBit.icns
python3 -m PyInstaller --noconfirm macos/BleachBit.spec

# Package only the app bundle, not PyInstaller's intermediate directory.
ditto dist/BleachBit.app "$work/image/BleachBit.app"
ln -s /Applications "$work/image/Applications"
hdiutil create -ov -volname BleachBit -srcfolder "$work/image" -fs HFS+ -format UDZO "$dmg"

# Test the actual download in isolation from the source tree and build venv.
cd "$work"
mkdir volume
hdiutil attach -readonly -nobrowse -mountpoint "$work/volume" "$dmg"
trap 'hdiutil detach "$work/volume" && rm -rf "$work"' EXIT
app="$work/volume/BleachBit.app"
exe="$app/Contents/MacOS/BleachBit"
resources="$app/Contents/Resources"
codesign --verify --deep --strict "$app"
test "$(lipo -archs "$exe")" = arm64
test "$(readlink volume/Applications)" = /Applications
test -s "$resources/share/protected_path.xml"
test -s "$resources/locale/fr/LC_MESSAGES/bleachbit.mo"

export HOME="$work/home" PATH=/usr/bin:/bin:/usr/sbin:/sbin
unset PYTHONPATH GITHUB_RUN_NUMBER
"$exe" --sysinfo > sysinfo.txt
grep -Fx "BleachBit version = $version" sysinfo.txt
grep -F 'wxPython version = ' sysinfo.txt
grep -Fx "system_cleaners_dir = $resources/cleaners" sysinfo.txt
grep -Fx "locale_dir = $resources/locale" sysinfo.txt
"$exe" --list > cleaners.txt
grep -Fx safari.cache cleaners.txt
"$exe" --exit
shasum -a 256 "$dmg"
