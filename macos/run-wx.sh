#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Launch the checkout as a macOS app without freezing Python or the source.
set -euo pipefail

cd "$(dirname "$0")/.."
# Verify wx in the terminal, where import errors are visible. Keep the
# venv path even when its python is a symlink to a system interpreter.
python=$("$1" -c 'import sys, wx; print(sys.executable)')
app="$PWD/build/macos/BleachBit Source.app"
contents="$app/Contents"
mkdir -p "$contents/MacOS" "$contents/Resources"
cat > "$contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>org.bleachbit.BleachBit.wx.dev</string>
    <key>CFBundleName</key><string>BleachBit Source</string>
    <key>CFBundleExecutable</key><string>BleachBit Source</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleIconFile</key><string>BleachBit.icns</string>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
PLIST
sips -s format icns bleachbit.png --out "$contents/Resources/BleachBit.icns" >/dev/null

# Finder starts apps outside the checkout. Quote paths for the generated
# script, including checkout and interpreter names containing spaces.
launcher="$contents/MacOS/BleachBit Source"
{
    printf '#!/bin/bash\nset -e\ncd %q\n' "$PWD"
    printf 'export BLEACHBIT_TEST_OPTIONS_DIR=%q\n' \
        "${BLEACHBIT_TEST_OPTIONS_DIR:-$PWD/build/macos/dev-settings}"
    printf 'exec %q bleachbit-wx.py "$@"\n' "$python"
} > "$launcher"
chmod +x "$launcher"
exec open "$app"
