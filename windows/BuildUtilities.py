# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2008-2026 Andrew Ziem.
#
# This work is licensed under the terms of the GNU GPL, version 3 or
# later.  See the COPYING file in the top-level directory.

"""Shared helpers for the GTK and wxPython Windows builds."""

import fnmatch
import importlib.util
import logging
import os
import shutil
import subprocess
import sys
import time

import bleachbit
from bleachbit.FileUtilities import children_in_directory
from bleachbit.SystemInformation import get_version

SetupEncoding = sys.stdout.encoding or 'utf-8'
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)
ch = logging.StreamHandler()
ch.setLevel(logging.DEBUG)
formatter = logging.Formatter(
    "%(asctime)s - %(levelname)s - %(message)s", "%Y-%m-%d %H:%M:%S")
ch.setFormatter(formatter)
logger.addHandler(ch)

# Prevent propagation to root logger to avoid duplicate messages
logger.propagate = False

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
logger.info('ROOT_DIR %s', ROOT_DIR)
sys.path.append(ROOT_DIR)

NSIS_EXE = 'C:\\Program Files (x86)\\NSIS\\makensis.exe'
NSIS_ALT_EXE = 'C:\\Program Files\\NSIS\\makensis.exe'
if not os.path.exists(NSIS_EXE) and os.path.exists(NSIS_ALT_EXE):
    logger.info('NSIS found in alternate location: %s', NSIS_ALT_EXE)
    NSIS_EXE = NSIS_ALT_EXE
SZ_EXE = 'C:\\Program Files\\7-Zip\\7z.exe'


def recursive_glob(rootdir, patterns):
    """Recursively search for files matching the given patterns"""
    return [os.path.join(looproot, filename)
            for looproot, _, filenames in os.walk(rootdir)
            for filename in filenames
            if any(fnmatch.fnmatch(filename, pattern) for pattern in patterns)]


def assert_exist(path, msg=None):
    """Check if a path exists

    If not, log an error and exit."""
    if not os.path.exists(path):
        logger.error('%s not found', path)
        if msg:
            logger.error(msg)
        sys.exit(1)


def check_exist(path, msg=None):
    """Check if a path exists

    If not, log a warning and sleep for 5 seconds, except on CI."""
    if not os.path.exists(path):
        logger.warning('%s not found', path)
        if msg:
            logger.warning(msg)
        if not os.environ.get('GITHUB_ACTIONS'):
            time.sleep(5)


def assert_module(module):
    """Check if a module is available"""
    try:
        spec = importlib.util.find_spec(module)
    except ImportError:
        spec = None
    if spec is None:
        logger.error('Failed to import %s', module)
        logger.error('Process aborted because of error!')
        sys.exit(1)


def assert_execute(args, expected_output, timeout=120, log_output=True):
    """Run a command and check it returns the expected output.

    A timeout guards against hangs (e.g., a GUI main loop not quitting).
    On timeout, the child is killed and any captured output is logged
    to aid troubleshooting.
    """
    try:
        actual_output = subprocess.check_output(
            args, stderr=subprocess.STDOUT, timeout=timeout).decode(SetupEncoding)
    except subprocess.CalledProcessError as e:
        if log_output:
            output = (e.output or b'').decode(SetupEncoding, errors='replace')
            logger.error('Command %s failed with exit code %s. Output:\n%s',
                         args, e.returncode, output)
        raise
    except subprocess.TimeoutExpired as e:
        partial = (e.output or b'').decode(SetupEncoding, errors='replace')
        logger.error('Command %s timed out after %ss. Partial output:\n%s',
                     args, timeout, partial)
        raise RuntimeError(f'Timeout running {args} after {timeout}s') from e
    if log_output:
        logger.info(actual_output.rstrip())
    if -1 == actual_output.find(expected_output):
        raise RuntimeError(
            f'When running command {args} expected output {expected_output} but got {actual_output}')


def run_cmd(cmd, check=True, log_cmd=True, env=None):
    """Run a command and log the output

    Return the exit code. If check is true, a non-zero exit code aborts.
    When log_cmd is false, the command line itself is not logged (useful
    for tight loops that log their own summary).
    """
    if log_cmd:
        if isinstance(cmd, list):
            logger.info(subprocess.list2cmdline(cmd))
        else:
            logger.info(cmd)
    with subprocess.Popen(cmd, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=env) as p:
        stdout, stderr = p.communicate()
        if stdout:
            logger.info(stdout.decode(SetupEncoding))
        if stderr:
            logger.error(stderr.decode(SetupEncoding))
    if p.returncode and check:
        logger.error('Command exited with code %d', p.returncode)
        sys.exit(1)
    return p.returncode


def run_7z(cmd):
    """Run 7-Zip

    Exit code 1 is a warning, such as a locked file. Higher is fatal.
    """
    returncode = run_cmd(cmd, check=False)
    if returncode == 1:
        logger.warning('7-Zip exited with a warning')
    elif returncode:
        logger.error('7-Zip exited with code %d', returncode)
        sys.exit(1)


def get_dir_size(start_path='.'):
    """Get the size of a directory

    FileUtilities.getsizedir() is not used because it prepends the
    extended-length prefix, which Windows rejects on the relative paths
    used here.
    """
    return sum(os.path.getsize(fn) for fn in children_in_directory(start_path))


def copy_file(src, dst):
    """Copy a file

    The dst must be a full path.
    """
    assert_exist(src)
    dst_dirname = os.path.dirname(dst)
    # If the destination directory is current directory, do not create it.
    if dst_dirname and not os.path.exists(dst_dirname):
        os.makedirs(dst_dirname)
    # shutil.copy() and .copyfile() do not preserve file date.
    # Check if target file exists and compare content
    if os.path.exists(dst):
        if os.path.getsize(src) == os.path.getsize(dst):
            with open(src, 'rb') as f1, open(dst, 'rb') as f2:
                if f1.read() == f2.read():
                    logger.debug(
                        'files identical, skipping copy: %s to %s', src, dst)
                    return
        logger.warning('target file exists with different content: %s', dst)
        delete_file(dst)

    shutil.copy2(src, dst)


def copy_tree(src, dst):
    """Copy a directory tree"""
    src = os.path.abspath(src)
    assert_exist(src)
    logger.info('copying %s to %s', src, dst)
    # copytree() preserves file date
    shutil.copytree(src, dst, dirs_exist_ok=True)


def count_size_improvement(func):
    """Decorator to count the size improvement of a function"""
    def wrapper(*args, **kwargs):
        t0 = time.time()
        size0 = get_dir_size('dist')
        func(*args, **kwargs)
        size1 = get_dir_size('dist')
        t1 = time.time()
        logger.info('Reduced size of the dist directory by %s B from %s B to %s B in %.1f s',
                    f'{size0 - size1:,}', f'{size0:,}', f'{size1:,}', t1 - t0)
    return wrapper


def delete_file(path, warn_if_exists=False):
    """Delete a file.

    If the file does not exist, silently skip.
    If it exists and ``warn_if_exists`` is True, log a warning before
    deleting.
    """
    if not os.path.exists(path):
        return
    if warn_if_exists:
        logger.warning('Deleting file that already exists: %s', path)
    os.remove(path)


def remove_empty_dirs(root):
    """Remove empty directories"""
    for entry in os.scandir(root):
        if entry.is_dir():
            remove_empty_dirs(entry.path)
            if not os.listdir(entry.path):
                logger.info('Deleting empty directory: %s', entry.path)
                os.rmdir(entry.path)


def reset_build_dirs():
    """Remove the previous build outputs."""
    logger.info('Deleting directories build and dist')
    shutil.rmtree('build', ignore_errors=True)
    shutil.rmtree('dist', ignore_errors=True)
    shutil.rmtree('BleachBit-Portable', ignore_errors=True)


def get_version_info():
    """Return the default py2exe version metadata for both targets."""
    # Keep the description short. See https://github.com/bleachbit/bleachbit/issues/1000
    app_description = 'Delete unwanted data'

    # Common version info for both GUI and console executables
    formatted_version = get_version(four_parts=True)
    return {
        'version': formatted_version,
        'product_version': formatted_version,
        'product_name': bleachbit.APP_NAME,
        'description': app_description,
        'company_name': bleachbit.APP_NAME,
        'internal_name': f'{bleachbit.APP_NAME} GUI',
        'copyright': bleachbit.APP_COPYRIGHT,
    }


def freeze_executables(gui_target, console_target, options, version_info):
    """Build both executables with a shared Python library."""
    from py2exe import freeze
    freeze(
        windows=[gui_target],
        console=[console_target],
        zipfile='library.zip',
        options=options,
        version_info=version_info
    )


def copy_runtime_dll(dll_name, dll_dirs):
    """Copy the runtime from the first matching directory."""
    for dll_dir in dll_dirs:
        dll_path = os.path.join(dll_dir, dll_name)
        if os.path.exists(dll_path):
            logger.info('Copying %s from %s', dll_name, dll_path)
            shutil.copy(dll_path, 'dist')
            return
    logger.error('%s not found', dll_name)
    sys.exit(1)


def prune_library(extra_paths=()):
    """Remove unused platform modules from the unpacked library."""
    paths = [os.path.join('plyer', 'platforms', platform)
             for platform in ('android', 'ios', 'linux', 'macosx')]
    for name in [*extra_paths, *paths]:
        path = os.path.join('dist', 'library', name)
        if os.path.exists(path):
            shutil.rmtree(path)


def finish_repack(file_size_old):
    """Report the size change and clean up the unpacked library."""
    file_size_new = os.path.getsize('dist\\library.zip')
    logger.info('library.zip changed size by %s from %s to %s',
                f'{file_size_new - file_size_old:+,}', f'{file_size_old:,}', f'{file_size_new:,}')
    shutil.rmtree('dist\\library', ignore_errors=True)
    assert_exist('dist\\library.zip')


def run_build(main, script):
    """Set up py2exe, run the build and report its duration."""
    # Allow python -m windows.setup and windows.setup_wx without a py2exe argument.
    if 'py2exe' not in sys.argv:
        sys.argv.append('py2exe')
    start_time = time.time()
    logger.info('BleachBit version %s', get_version())
    main()
    duration = time.time() - start_time
    minutes = int(duration // 60)
    seconds = int(duration % 60)
    logger.info('%s success! Duration: %d minutes, %d seconds',
                script, minutes, seconds)
