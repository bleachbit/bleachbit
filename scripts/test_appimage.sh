#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Andrew Ziem.

# Smoke-test a freshly built AppImage before publishing it.
set -euo pipefail

image=$1
if [[ -n ${SKIP_APPIMAGE_TEST:-} ]]; then
    echo "SKIP_APPIMAGE_TEST is set, skipping AppImage test."
    exit 0
fi

# Keep the extract-and-run cache, GUI log, and preferences private to this
# test. The GUI saves its window geometry even when started with --exit.
work_dir=$(mktemp -d)
trap 'rm -rf -- "$work_dir"' EXIT
export TMPDIR="$work_dir"
export BLEACHBIT_TEST_OPTIONS_DIR="$work_dir/options"
mkdir "$BLEACHBIT_TEST_OPTIONS_DIR"

# A successful startup can miss a library loaded only by a particular
# feature. Check the packaged libraries against the release baseline.
if [[ -n ${APPIMAGE_MAX_GLIBC:-} ]]; then
    image=$(realpath -- "$image")
    (
        cd "$work_dir"
        "$image" --appimage-extract >/dev/null
        export LC_ALL=C
        highest=$(find squashfs-root -type f \( -name '*.so' -o -name '*.so.*' \) \
            -exec readelf -W --version-info {} + |
            awk '/^File:/ {file = $2}
                 $2 == "Name:" && $3 ~ /^GLIBC_[0-9]/ {print substr($3, 7), file}' |
            sort -k1,1V | tail -n 1)
        if [[ -z $highest ]]; then
            echo "ERROR: No glibc requirements found in the AppImage." >&2
            exit 1
        fi
        echo "Highest glibc requirement: $highest"
        if ! printf '%s\n' "${highest%% *}" "$APPIMAGE_MAX_GLIBC" | sort -VC; then
            echo "ERROR: AppImage exceeds glibc $APPIMAGE_MAX_GLIBC." >&2
            exit 1
        fi
    )
fi

"$image" --sysinfo

# --sysinfo can succeed without GTK. Start a new instance on a private bus
# so an existing BleachBit window cannot handle the request.
cmd=(timeout -k 10 60 "$image" --gui --exit)
if command -v dbus-run-session >/dev/null; then
    cmd=(dbus-run-session -- "${cmd[@]}")
fi
if command -v xvfb-run >/dev/null; then
    cmd=(xvfb-run -a "${cmd[@]}")
elif [[ -n ${REQUIRE_APPIMAGE_GUI_TEST:-} ]]; then
    echo "ERROR: xvfb-run is required for the --gui smoke test." >&2
    exit 1
elif [[ -z ${DISPLAY:-}${WAYLAND_DISPLAY:-} ]]; then
    echo "WARNING: Neither xvfb-run nor a display is available, skipping --gui smoke test."
    exit 0
fi

log="$work_dir/gui.log"
rc=0
"${cmd[@]}" > "$log" 2>&1 || rc=$?
cat "$log"
if (( rc != 0 )) || ! grep -qx Success "$log"; then
    echo "ERROR: the AppImage GUI did not start (exit code $rc)." >&2
    exit 1
fi
