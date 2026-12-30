# SPDX-License-Identifier: GPL-3.0-or-later
"""PyInstaller bundle for the experimental wx GUI on Apple Silicon."""

from pathlib import Path
import sys

import certifi

root = Path(SPECPATH).parent
sys.path.insert(0, str(root))
from bleachbit import APP_VERSION
from bleachbit.CleanerML import cleaner_applies_to
from bleachbit.SystemInformation import get_version

cleaners = [(str(path), 'cleaners') for path in (root / 'cleaners').glob('*.xml')
            if cleaner_applies_to(path, 'darwin')]

# PyInstaller resolves relative data paths from this spec's directory.
analysis = Analysis(
    ['../bleachbit-wx.py'],
    datas=cleaners + [
        ('../locale', 'locale'),
        ('../share/protected_path.xml', 'share'),
        ('../bleachbit.png', '.'),
        ('../COPYING', '.'),
        (certifi.where(), '.'),
    ],
    excludes=['gi', 'tkinter'],
)
exe = EXE(
    PYZ(analysis.pure), analysis.scripts, [],
    name='BleachBit', exclude_binaries=True, console=False, target_arch='arm64',
)
collection = COLLECT(exe, analysis.binaries, analysis.datas, name='BleachBit')
app = BUNDLE(
    collection,
    name='BleachBit.app',
    icon=str(root / 'build/macos/BleachBit.icns'),
    bundle_identifier='org.bleachbit.BleachBit.wx',
    version=APP_VERSION,
    info_plist={'CFBundleVersion': get_version(four_parts=True).split('.')[-1]},
)
