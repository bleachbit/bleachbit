"""
BleachBit wxWidgets Windows build script
Copyright (C) 2008-2025 Andrew Ziem
https://www.bleachbit.org

Example invocation (from parent directory):
    python3 -m windows.setup_wx
"""

from __future__ import absolute_import, print_function

import glob
import os
import shutil
import struct
import subprocess
import sys

import certifi

import bleachbit
from bleachbit.CleanerML import prune_cleaners
from bleachbit.SystemInformation import get_version
from windows.BuildUtilities import (
    NSIS_EXE, ROOT_DIR, SZ_EXE, SetupEncoding,
    assert_execute, assert_exist, assert_module, check_exist,
    copy_file, copy_runtime_dll, copy_tree, count_size_improvement,
    finish_repack, freeze_executables, get_dir_size, get_version_info,
    logger, prune_library, recursive_glob, remove_empty_dirs,
    reset_build_dirs, run_7z, run_build, run_cmd)
from windows.NsisUtilities import write_nsis_expressions_to_files


def archive(infile, outfile, fast_build, store=False):
    """Create an archive from a file

    If store is enabled, the files are not compressed.
    """
    assert_exist(infile)
    if os.path.exists(outfile):
        logger.warning(
            'Deleting output archive that already exists: %s', outfile)
        os.remove(outfile)
    sz_opts = '-tzip -mm=Deflate -mfb=258 -mpass=7 -bso0 -bsp0'
    if store:
        sz_opts = '-tzip -mm=Copy -bso0 -bsp0'
    elif fast_build:
        sz_opts = '-tzip -mx=1 -bso0 -bsp0'
    cmd = f'{SZ_EXE} a {sz_opts} {outfile} {infile}'
    run_7z(cmd)
    assert_exist(outfile)


def assert_execute_console():
    """Check the application starts"""
    logger.info('Checking bleachbit_console_wx.exe starts')
    assert_execute([r'dist\bleachbit_console_wx.exe', '--sysinfo'],
                   'BleachBit version', log_output=False)


def environment_check():
    """Check the build environment"""
    logger.info('Checking for 64-bit Python')
    bits = 8 * struct.calcsize('P')
    if bits != 64:
        logger.error('Expected 64-bit Python, found %d-bit', bits)
        sys.exit(1)

    logger.info('Checking for translations')
    assert_exist('locale', 'run "make -C po local" to build translations')

    logger.info('Checking wxPython')
    assert_module('wx')

    logger.info('Checking py2exe')
    assert_module('py2exe')

    logger.info('Checking for 7-Zip')
    check_exist(SZ_EXE, '7-Zip executable not found')

    logger.info('Checking for NSIS')
    check_exist(
        NSIS_EXE, 'NSIS executable not found: will try to build portable BleachBit')


def build_py2exe():
    """Build executables using py2exe's freeze API"""
    version_info = get_version_info()

    gui_version_info = version_info.copy()
    console_version_info = version_info.copy()
    console_version_info['internal_name'] = f'{bleachbit.APP_NAME} Console'

    # py2exe drops the template manifest. Use the same Windows version
    # and long path declarations as the GTK build for both executables.
    with open('windows/bleachbit.manifest', encoding='utf-8') as f:
        manifest = f.read()
    rt_manifest = 24
    gui_target = {
        'script': 'bleachbit-wx.py',
        'icon_resources': [(1, 'windows/bleachbit.ico')],
        'other_resources': [(rt_manifest, 1, manifest)],
        'version_info': gui_version_info
    }

    console_target = {
        'script': 'bleachbit_console_wx.py',
        'icon_resources': [(1, 'windows/bleachbit.ico')],
        'other_resources': [(rt_manifest, 1, manifest)],
        'version_info': console_version_info
    }

    options = {
        'bundle_files': 3,
        'compressed': 0,     # Stored, so imports skip inflate
        'optimize': 2,
        'includes': ['wx', 'win32api', 'win32con'],
        'packages': [
            'wx', 'bleachbit.markovify', 'bleachbit.GUIwx',
            'charset_normalizer', 'encodings', 'requests', 'psutil', 'plyer'
        ],
        'excludes': [
            'pyreadline', 'difflib', 'doctest', 'pickle', 'ftplib',
            'bleachbit.Unix'
        ],
        'dll_excludes': [
            'CRYPT32.DLL', 'DNSAPI.DLL', 'IPHLPAPI.DLL', 'MPR.dll',
            'MSIMG32.DLL', 'MSWSOCK.dll', 'NSI.dll', 'PDH.DLL',
            'PSAPI.DLL', 'POWRPROF.dll', 'USP10.DLL', 'WINNSI.DLL',
            'WTSAPI32.DLL',
            'api-ms-win-core-apiquery-l1-1-0.dll',
            'api-ms-win-core-crt-l1-1-0.dll',
            'api-ms-win-core-crt-l2-1-0.dll',
            'api-ms-win-core-debug-l1-1-1.dll',
            'api-ms-win-core-delayload-l1-1-1.dll',
            'api-ms-win-core-errorhandling-l1-1-0.dll',
            'api-ms-win-core-errorhandling-l1-1-1.dll',
            'api-ms-win-core-file-l1-1-0.dll',
            'api-ms-win-core-file-l1-2-1.dll',
            'api-ms-win-core-handle-l1-1-0.dll',
            'api-ms-win-core-heap-l1-1-0.dll',
            'api-ms-win-core-heap-l1-2-0.dll',
            'api-ms-win-core-heap-obsolete-l1-1-0.dll',
            'api-ms-win-core-io-l1-1-1.dll',
            'api-ms-win-core-kernel32-legacy-l1-1-0.dll',
            'api-ms-win-core-kernel32-legacy-l1-1-1.dll',
            'api-ms-win-core-libraryloader-l1-2-0.dll',
            'api-ms-win-core-libraryloader-l1-2-1.dll',
            'api-ms-win-core-localization-l1-2-1.dll',
            'api-ms-win-core-localization-obsolete-l1-2-0.dll',
            'api-ms-win-core-memory-l1-1-0.dll',
            'api-ms-win-core-memory-l1-1-2.dll',
            'api-ms-win-core-perfstm-l1-1-0.dll',
            'api-ms-win-core-processenvironment-l1-2-0.dll',
            'api-ms-win-core-processthreads-l1-1-0.dll',
            'api-ms-win-core-processthreads-l1-1-2.dll',
            'api-ms-win-core-profile-l1-1-0.dll',
            'api-ms-win-core-registry-l1-1-0.dll',
            'api-ms-win-core-registry-l2-1-0.dll',
            'api-ms-win-core-string-l1-1-0.dll',
            'api-ms-win-core-string-obsolete-l1-1-0.dll',
            'api-ms-win-core-synch-l1-1-0.dll',
            'api-ms-win-core-synch-l1-2-0.dll',
            'api-ms-win-core-sysinfo-l1-1-0.dll',
            'api-ms-win-core-sysinfo-l1-2-1.dll',
            'api-ms-win-core-threadpool-l1-2-0.dll',
            'api-ms-win-core-timezone-l1-1-0.dll',
            'api-ms-win-core-util-l1-1-0.dll',
            'api-ms-win-eventing-classicprovider-l1-1-0.dll',
            'api-ms-win-eventing-consumer-l1-1-0.dll',
            'api-ms-win-eventing-controller-l1-1-0.dll',
            'api-ms-win-eventlog-legacy-l1-1-0.dll',
            'api-ms-win-perf-legacy-l1-1-0.dll',
            'api-ms-win-security-base-l1-2-0.dll',
            'w9xpopen.exe',
        ],
    }

    freeze_executables(gui_target, console_target, options, version_info)


def build():
    """Build the application"""
    reset_build_dirs()

    logger.info('Running py2exe')
    copy_file('bleachbit-wx.py', 'bleachbit_console_wx.py')
    build_py2exe()
    assert_exist('dist\\bleachbit-wx.exe')
    assert_exist('dist\\bleachbit_console_wx.exe')
    os.remove('bleachbit_console_wx.py')

    if not os.path.exists('dist'):
        os.makedirs('dist')

    os.makedirs(os.path.join('dist', 'share'), exist_ok=True)

    logger.info('Copying BleachBit cleaners')
    os.makedirs('dist\\share\\cleaners', exist_ok=True)
    for file in recursive_glob('cleaners', ['*.xml']):
        shutil.copy(file, 'dist\\share\\cleaners')
    assert_exist('dist\\share\\cleaners\\internet_explorer.xml')

    logger.info('Copying share files')
    copy_file('share\\app-menu.ui', 'dist\\share\\app-menu.ui')
    copy_file('share\\protected_path.xml', 'dist\\share\\protected_path.xml')

    logger.info('Copying license and icons')
    copy_file('COPYING', 'dist\\COPYING')
    copy_file('windows\\bleachbit.ico', 'dist\\share\\bleachbit.ico')
    copy_file('bleachbit.png', 'dist\\share\\bleachbit.png')

    logger.info('Copying CA bundle')
    copy_file(certifi.where(), os.path.join('dist', 'cacert.pem'))

    logger.info('Copying BleachBit localizations')
    dist_locale_dir = r'dist\share\locale'
    os.makedirs(dist_locale_dir, exist_ok=True)
    copy_tree('locale', dist_locale_dir)
    assert_exist(os.path.join(dist_locale_dir, r'es\LC_MESSAGES\bleachbit.mo'))

    logger.info('Copying runtime DLL')
    python_version = sys.version_info[:2]
    if python_version >= (3, 10):
        dll_name = 'vcruntime140.dll'
    else:
        logger.error('Unsupported Python version')
        sys.exit(1)
    dll_dirs = (sys.prefix, r'c:\windows\system32')
    copy_runtime_dll(dll_name, dll_dirs)

    assert_execute_console()


@count_size_improvement
def delete_unnecessary():
    """Delete unnecessary files"""
    logger.info('Deleting unnecessary files')
    delete_paths = [
        r'_win32sysloader.pyd',
        r'perfmon.pyd',
        r'servicemanager.pyd',
        r'win32evtlog.pyd',
        r'win32pipe.pyd',
        r'win32wnet.pyd',
    ]
    for path in delete_paths:
        path = fr'dist\{path}'
        if not os.path.exists(path):
            logger.warning('Path does not exist: %s', path)
            continue
        if os.path.isdir(path):
            this_dir_size = get_dir_size(path)
            shutil.rmtree(path, ignore_errors=True)
            logger.info('Deleting directory %s saved %s B',
                        path, f'{this_dir_size:,}')
        else:
            file_size = os.path.getsize(path)
            logger.info('Deleting file %s saved %s B', path, f'{file_size:,}')
            os.remove(path)


@count_size_improvement
def clean_translations():
    """Clean translations (localizations)"""
    logger.info('Cleaning translations')
    if os.path.exists(r'dist\share\locale\locale.alias'):
        os.remove(r'dist\share\locale\locale.alias')
    else:
        logger.warning('locale.alias does not exist')
    dist_translations = os.listdir('dist/share/locale')
    supported_translations = [f[3:-3] for f in glob.glob('po/*.po')]
    for pt in dist_translations:
        if pt not in supported_translations:
            path = 'dist/share/locale/' + pt
            if os.path.exists(path):
                logger.info('Removing unsupported translation: %s', path)
                shutil.rmtree(path)


@count_size_improvement
def delete_foreign_cleaners():
    """Delete the cleaners that have nothing to do on Windows"""
    logger.info('Deleting cleaners for other operating systems')
    for fn in prune_cleaners('dist/share/cleaners', 'win32'):
        logger.info('Deleted cleaner: %s', fn)


@count_size_improvement
def repack_library(fast_build):
    """Prune library.zip and repack it stored, so imports skip inflate"""
    if fast_build:
        logger.warning('Fast mode: Skipped repacking of library.zip')
        return
    if not os.path.exists(SZ_EXE):
        logger.warning('%s does not exist', SZ_EXE)
        return
    logger.info('Repacking library.zip with 7-Zip')
    if not os.path.exists('dist\\library'):
        os.makedirs('dist\\library')
    cmd = SZ_EXE + ' x  dist\\library.zip' + ' -odist\\library  -y'
    run_7z(cmd)
    file_size_old = os.path.getsize('dist\\library.zip')
    os.remove('dist\\library.zip')
    prune_library(extra_paths=['distutils'])
    os.chdir('dist\\library')
    archive('.', '..\\library.zip', fast_build, store=True)
    os.chdir('..\\..')
    finish_repack(file_size_old)
    # Nothing else runs the exe after library.zip is rewritten
    assert_execute_console()


def shrink(fast_build):
    """After building, run all the applicable size optimizations"""
    delete_unnecessary()
    clean_translations()
    remove_empty_dirs('dist')
    delete_foreign_cleaners()
    repack_library(fast_build)
    logger.info('Final size of the dist folder: %s',
                f'{get_dir_size("dist"):,}')


def package_portable(fast_build):
    """Package the portable version"""
    logger.info('Building portable')
    copy_tree('dist', 'BleachBit-Portable')
    with open("BleachBit-Portable\\BleachBit.ini", "w", encoding=SetupEncoding) as text_file:
        text_file.write("[Portable]")
    archive('BleachBit-Portable',
            f'BleachBit-wx-{get_version()}-portable.zip', fast_build)


def nsis(opts, exe_name, nsi_path):
    """Run NSIS with the options to build exe_name"""
    if os.path.exists(exe_name):
        logger.info('Deleting old file: %s', exe_name)
        os.remove(exe_name)
    # /WX: treat NSIS warnings as errors
    cmd = f'{NSIS_EXE} /WX {opts} /DVERSION={get_version()} {nsi_path}'
    run_cmd(cmd)
    assert_exist(exe_name)


def package_installer(fast_build, nsi_path=r'windows\bleachbit-wx.nsi'):
    """Package the installer"""
    assert isinstance(fast_build, bool)
    assert isinstance(nsi_path, str)

    if not os.path.exists(NSIS_EXE):
        logger.warning('NSIS not found, so not building installer')
        return

    logger.info('Building installer')
    write_nsis_expressions_to_files()
    exe_name = f'windows\\BleachBit-wx-{get_version()}-setup.exe'
    opts = '' if fast_build else '/V3'
    nsis(opts, exe_name, nsi_path)

    if os.path.exists(SZ_EXE):
        logger.info('Zipping installer')
        outfile = f"{ROOT_DIR}\\windows\\BleachBit-wx-{get_version()}-setup.zip"
        infile = f"{ROOT_DIR}\\windows\\BleachBit-wx-{get_version()}-setup.exe"
        archive(infile, outfile, fast_build)
    else:
        logger.warning('%s does not exist', SZ_EXE)


def main():
    """Main function"""
    environment_check()
    fast_build = len(sys.argv) > 1 and sys.argv[1] == 'fast'
    build()
    shrink(fast_build)
    package_portable(fast_build)
    package_installer(fast_build)
    subprocess.run(
        ['cmd', '/c', 'dir', '*.zip', r'windows\*.exe', r'windows\*.zip'],
        check=False)


if __name__ == '__main__':
    run_build(main, __file__)
