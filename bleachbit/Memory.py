# vim: ts=4:sw=4:expandtab

# BleachBit
# Copyright (C) 2008-2025 Andrew Ziem
# https://www.bleachbit.org
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.


"""
Wipe memory
"""

import logging
import os
import re
import stat
import subprocess
import sys

from bleachbit import FileUtilities
from bleachbit import General
from bleachbit import IS_LINUX, IS_MAC, IS_WINDOWS
from bleachbit import Log
from bleachbit.Language import get_text as _
from bleachbit.Wipe import wipe_write

logger = logging.getLogger(__name__)

# Do not match "SwapCached".
_MEMINFO_FREE_RE = re.compile(r'^(MemFree|Cached):[ ]*([0-9]*) kB')


def count_swap_linux():
    """Count the number of swap devices in use"""
    count = 0
    try:
        with open("/proc/swaps", encoding="utf-8") as f:
            for line in f:
                if line[0] == '/':
                    count += 1
    except FileNotFoundError:
        # The kernel has no swap support, as on WSL 1
        return 0
    return count


def get_proc_swaps():
    """Return the output of 'swapon -s'"""
    # Usually 'swapon -s' is identical to '/proc/swaps'
    # Here is one exception:
    # https://bugs.launchpad.net/ubuntu/+source/bleachbit/+bug/1092792
    (rc, stdout, _stderr) = General.run_external(
        [General.resolve_exe('swapon'), '-s'])
    if 0 == rc:
        return stdout
    logger.debug(
        _("The command 'swapon -s' failed, so falling back to /proc/swaps for swap information."))
    try:
        with open("/proc/swaps", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        # The kernel has no swap support, as on WSL 1
        return ''


def disable_swap_linux(devices):
    """Disable only the swap entries that passed preflight."""
    if not devices:
        return
    logger.debug(_("Disabling swap."))
    args = [General.resolve_exe('swapoff'), '--', *devices]
    (rc, _stdout, stderr) = General.run_external(args)
    if 0 != rc:
        raise RuntimeError(stderr.strip() or f'swapoff failed (exit {rc})')


def _parse_swap_summary(proc_swaps):
    """Return (device, size_kb, priority) for each swap area in 'swapon -s' output"""
    if not proc_swaps:
        return []
    lines = proc_swaps.split('\n')
    if not re.search(r'Filename\s+Type\s+Size', lines[0]):
        raise RuntimeError(
            "Unexpected first line in swap summary '%s'" % lines[0])
    swap_re = re.compile(r'^(.+?)\s+\w+\s+([0-9]+)\s+[0-9]+\s+(-?[0-9]+)\s*$')
    swaps = []
    for line in lines[1:]:
        if not line.strip():
            continue
        ret = swap_re.search(line)
        if not ret:
            raise RuntimeError(
                "Unexpected line in swap summary '%s'" % line)
        # /proc/swaps writes a space in a name as \040
        device = re.sub(r'\\([0-7]{3})',
                        lambda m: chr(int(m.group(1), 8)), ret.group(1))
        swaps.append((device, int(ret.group(2)), int(ret.group(3))))
    return swaps


def _fstab_swap_options(fstab='/etc/fstab'):
    """Return the options of each swap area in fstab, by its real path"""
    try:
        with open(fstab, encoding='utf-8', errors='surrogateescape') as f:
            lines = f.readlines()
    except OSError:
        return {}
    options = {}
    for line in lines:
        fields = line.split()
        if len(fields) < 4 or fields[0][0] == '#' or fields[2] != 'swap':
            continue
        # fstab writes a space in a name as \040
        spec = re.sub(r'\\([0-7]{3})',
                      lambda m: chr(int(m.group(1), 8)), fields[0])
        tag, _sep, value = spec.partition('=')
        if tag in ('UUID', 'LABEL', 'PARTUUID', 'PARTLABEL'):
            spec = f'/dev/disk/by-{tag.lower()}/{value}'
        try:
            real_spec = os.path.realpath(spec)
        except ValueError:
            continue
        options[real_spec] = fields[3]
    return options


def enable_swap_linux(proc_swaps, identities=None):
    """Enable the Linux swap listed in proc_swaps that is now off

    'swapon -a' would miss swap that is not in /etc/fstab, such as zram
    started by systemd, and would turn on fstab swap that was off. The
    options of an fstab entry, such as discard, are passed along as it
    would.
    """
    logger.debug(_("Re-enabling swap."))
    active = {os.path.realpath(device) for device, _size_kb, _priority in
              _parse_swap_summary(get_proc_swaps())}
    fstab_options = _fstab_swap_options()
    errors = []
    for device, _size_kb, priority in _parse_swap_summary(proc_swaps):
        real_device = os.path.realpath(device)
        if real_device in active:
            continue
        try:
            identity = _check_swap_file(device)
            if identities is not None and identities[device] != identity:
                raise RuntimeError(f'swap path changed: {device}')
        except (RuntimeError, OSError) as e:
            errors.append(str(e))
            continue
        args = [General.resolve_exe('swapon')]
        # Negative priorities are assigned by the kernel and cannot be set
        if priority >= 0:
            args += ['-p', str(priority)]
        fallback_args = args + [device]
        if real_device in fstab_options:
            args += ['-o', fstab_options[real_device]]
        args.append(device)
        (rc, _stdout, stderr) = General.run_external(args)
        if rc != 0 and real_device in fstab_options:
            logger.warning(
                'Could not re-enable swap %s with fstab options: %s. '
                'Retrying without fstab options.', device, stderr.strip())
            (rc, _stdout, stderr) = General.run_external(fallback_args)
        if 0 != rc:
            err = stderr.replace("\n", "").strip()
            errors.append(f"{device}: {err}" if err else device)
    if errors:
        raise RuntimeError(' '.join(errors))


def make_self_oom_target_linux(uid=None):
    """Make the current process the primary target for Linux out-of-memory killer

    The optional ``uid`` lets the parent pass the real user ID it looked up.
    When ``uid`` is None, the current process looks it up.
    """
    path = f'/proc/{os.getpid()}/oom_score_adj'
    if os.path.exists(path):
        with open(path, 'w', encoding='utf-8') as f:
            f.write('1000')
    # OOM likes nice processes
    logger.debug(_("Setting nice value %d for this process."), os.nice(19))
    # OOM prefers non-privileged processes
    try:
        if uid is None:
            uid = General.get_real_uid()
        if uid > 0:
            drop_msg = _(
                # TRANSLATORS: Debug message when a process gives up root/admin privileges.
                # %(pid)d is the integer process ID; %(uid)d is the integer user ID to switch to.
                "Dropping privileges of process ID %(pid)d to user ID %(uid)d.")
            logger.debug(drop_msg, {'pid': os.getpid(), 'uid': uid})
            os.seteuid(uid)
    except Exception:
        logger.exception('Error when dropping privileges')


def fill_memory_linux():
    """Fill unallocated memory"""
    report_free()
    allocbytes = int(physical_free() * 0.4)
    if allocbytes < 1024:
        return
    bytes_str = FileUtilities.bytes_to_human(allocbytes)
    # TRANSLATORS: The variable is a quantity like 5kB
    logger.info(_("Allocating and wiping %s of memory."),
                bytes_str)
    try:
        buf = '\x00' * allocbytes
    except MemoryError:
        logger.debug('could not allocate %s, so stopping here', bytes_str)
    else:
        fill_memory_linux()
        # TRANSLATORS: The variable is a quantity like 5kB
        logger.debug(_("Freeing %s of memory."), bytes_str)
        del buf
    report_free()


def _memory_child_script(real_uid):
    """Return the Python source executed by the memory-wiping child process

    The first argument is the BleachBit package's parent directory, which
    isolated Python would not otherwise search in a source checkout or
    a share-directory install.
    """
    return (
        "import sys; "
        "sys.path.insert(0, sys.argv[1]); "
        "from bleachbit.Memory import make_self_oom_target_linux, "
        "fill_memory_linux; "
        f"make_self_oom_target_linux({real_uid!r}); "
        "fill_memory_linux()"
    )


def _run_memory_child_systemd_scope():
    """Run the memory-wiping child in its own transient systemd scope.

    The child is isolated via a separate scope so that systemd's default
    OOMPolicy=stop (see DefaultOOMPolicy in systemd-system.conf(5)) does
    not kill the parent (and the rest of the parent's session unit) when
    the kernel OOM-kills the child. Without this isolation the parent
    dies before it can re-enable swap, leaving the system without swap.

    Returns the child's exit status (0 on success, the signal number if
    killed by a signal such as the OOM killer, or None if the child could
    not be started this way -- in which case the caller should fall back
    to ``_run_memory_child_fork``).
    """
    systemd_run = General.resolve_exe('systemd-run')
    if not FileUtilities.exe_exists(systemd_run):
        return None
    try:
        real_uid = General.get_real_uid()
    except Exception:
        real_uid = None
    # Sanitize the environment for systemd-run itself. Use -I for the Python
    # child so it ignores PYTHON* settings, the user site, and the implicit cwd.
    pkg_parent = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = General.sanitize_root_env(os.environ.copy())
    # The child is launched via "python -c", so it cannot see --debug in
    # sys.argv. Forward the parent's debug state via an environment variable
    # so the child's logger (initialized on import) matches the parent's.
    if Log.is_debugging_enabled_via_cli():
        env['BLEACHBIT_DEBUG'] = '1'
    # Include the PID so concurrent runs do not collide on a fixed unit
    # name (systemd-run refuses to create a unit that already exists).
    args = [
        systemd_run, '--scope', '--collect', '--quiet',
        f'--unit=bleachbit-wipe-memory-{os.getpid()}',
        '--property=OOMPolicy=kill',
        '--', sys.executable, '-I', '-c', _memory_child_script(real_uid),
        pkg_parent,
    ]

    def run_scope(scope_args):
        logger.debug('Running command: %s', ' '.join(scope_args))
        try:
            return subprocess.run(
                scope_args, env=env, cwd=pkg_parent,
                capture_output=True, text=True, check=False)
        except FileNotFoundError:
            return None

    proc = run_scope(args)
    if proc is None:
        return None
    # Ubuntu 22.04 LTS (supported until April 2027) uses systemd 249, which
    # does not support OOMPolicy= for scope units. A separate scope still
    # isolates the child from the parent, so retry without that property.
    if proc.returncode != 0 and 'OOMPolicy' in (proc.stderr or ''):
        legacy_args = [
            arg for arg in args if arg != '--property=OOMPolicy=kill']
        proc = run_scope(legacy_args)
        if proc is None:
            return None
    rc = proc.returncode
    # subprocess.run reports -N when the child died from signal N (e.g. the
    # OOM killer sends SIGKILL, reported as -9). Normalize to the signal
    # number so the caller can recognize OOM death as 9.
    if rc < 0:
        return -rc
    # A non-zero, non-signal exit code means systemd-run itself failed to
    # create the scope (e.g. no systemd as PID 1, no D-Bus session, or a
    # permission error) -- the child never ran. Fall back to fork so
    # memory is still wiped in those environments.
    if rc != 0:
        err = (proc.stderr or '').strip()
        if err:
            logger.debug(
                'systemd-run returned %d (%s); falling back to fork()',
                rc, err)
        else:
            logger.debug(
                'systemd-run returned %d; falling back to fork()', rc)
        return None
    return rc


def _run_memory_child_fork():
    """Run the memory-wiping child via os.fork() (fallback used when
    systemd-run is unavailable). Returns the child's exit status."""
    try:
        real_uid = General.get_real_uid()
    except Exception:
        real_uid = None
    child_pid = os.fork()
    if 0 == child_pid:
        exit_code = 1
        try:
            make_self_oom_target_linux(real_uid)
            fill_memory_linux()
            exit_code = 0
        except Exception:
            logger.exception('Error in memory-wiping child process')
        finally:
            os._exit(exit_code)
    # TRANSLATORS: This is a debugging message that the parent process
    # is waiting for the child process. %(parent_pid)d is the parent
    # process ID; %(child_pid)d is the child process ID.
    logger.debug(_("The function wipe_memory() with process ID %(parent_pid)d is "
                   "waiting for child process ID %(child_pid)d."),
                 {'parent_pid': os.getpid(), 'child_pid': child_pid})
    status = os.waitpid(child_pid, 0)[1]
    if os.WIFSIGNALED(status):
        return os.WTERMSIG(status)
    return os.WEXITSTATUS(status)


def get_swap_size_linux(device, proc_swaps=None):
    """Return the size of the partition in bytes"""
    if proc_swaps is None:
        proc_swaps = get_proc_swaps()
    real_device = os.path.realpath(device)
    for swap_dev, size_kb, _priority in _parse_swap_summary(proc_swaps):
        if swap_dev == device or os.path.realpath(swap_dev) == real_device:
            return size_kb * 1024
    raise RuntimeError("error: cannot find size of swap device '%s'\n%s" %
                       (device, proc_swaps))


def swap_device_node(device):
    """Return the node behind a swap device, following a link only in /dev"""
    if not os.path.islink(device):
        return device
    if not device.startswith('/dev/'):
        raise RuntimeError(
            f'refusing to follow a swap link outside /dev: {device}')
    node = os.path.realpath(device)
    try:
        is_block = stat.S_ISBLK(os.stat(node).st_mode)
    except OSError:
        is_block = False
    if not node.startswith('/dev/') or not is_block:
        raise RuntimeError(
            f'swap link does not point to a block device: {device} -> {node}')
    return node


def _check_swap_file(device):
    """Validate a swap path and return the identity of a regular swap file.

    A block device needs no file identity check. A swap file must be
    root-owned and not replaceable by unprivileged users.
    """
    node = swap_device_node(device)
    try:
        st = os.lstat(node)
    except FileNotFoundError as e:
        raise RuntimeError(f'swap path is missing: {node}') from e
    if stat.S_ISBLK(st.st_mode):
        return None
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f'swap {node} is neither a file nor a device')
    if st.st_uid != 0 or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RuntimeError(f'swap file {node} is not root-owned and private')
    # pylint: disable-next=protected-access
    if not General._path_dir_is_root_safe(os.path.dirname(node)):
        raise RuntimeError(
            f'the directory of swap file {node} is writable by others')
    return (st.st_dev, st.st_ino, st.st_uid, stat.S_IMODE(st.st_mode))


def swap_identities(proc_swaps):
    """Check all active swap paths and record identities before swapoff."""
    return {device: _check_swap_file(device)
            for device, _size_kb, _priority in _parse_swap_summary(proc_swaps)}


def get_swap_uuid(device):
    """Find the UUID for the swap device"""
    uuid = None
    args = [General.resolve_exe('blkid'),
            device, '-s', 'UUID']
    (_rc, stdout, _stderr) = General.run_external(args)
    uuid_re = re.compile(r"^%s: UUID=\"([a-z0-9-]+)\"" % re.escape(device))
    for line in stdout.split('\n'):
        # example: /dev/sda5: UUID="ee0e85f6-6e5c-42b9-902f-776531938bbf"
        ret = uuid_re.search(line)
        if ret is not None:
            uuid = ret.group(1)
    # TRANSLATORS: Debug message. 'Found' is a past tense verb (short for
    # "Found [that] the UUID for swap device ..."). %(device)s is the device
    # path (e.g., /dev/sda5); %(uuid)s is a UUID string
    # (e.g., ee0e85f6-6e5c-42b9-902f-776531938bbf). Do not translate variables.
    logger.debug(_("Found UUID for swap device %(device)s is %(uuid)s."),
                 {'device': device, 'uuid': uuid})
    return uuid


def get_swap_label(device):
    """Find the label for the swap device, or None"""
    args = [General.resolve_exe('blkid'),
            '-o', 'value', '-s', 'LABEL', device]
    (_rc, stdout, _stderr) = General.run_external(args)
    return stdout.rstrip('\n') or None


def physical_free_darwin(run_vmstat=None):
    def parse_line(k, v):
        return k, int(v.strip(" ."))

    def get_page_size(line):
        m = re.match(
            r"Mach Virtual Memory Statistics: \(page size of (\d+) bytes\)",
            line)
        if m is None:
            raise RuntimeError("Can't parse vm_stat output")
        return int(m.groups()[0])
    if run_vmstat is None:
        def run_vmstat():
            # sanitize the env so a hostile inherited LD_*/DYLD_* cannot
            # redirect this child when BleachBit runs as root
            return subprocess.check_output(
                [General.resolve_exe('vm_stat')],
                text=True, env=General.sanitize_root_env(dict(os.environ)))
    output = iter(run_vmstat().split("\n"))
    page_size = get_page_size(next(output))
    vm_stat = dict(parse_line(*l.split(":")) for l in output if l != "")
    return vm_stat["Pages free"] * page_size


def _parse_meminfo_free(meminfo_text):
    """Parse the contents of /proc/meminfo and return the total free
    bytes (MemFree + Cached) plus the number of matched lines.

    Returns a tuple (free_bytes, num_matches).
    """
    free_bytes = 0
    num_matches = 0
    for line in meminfo_text.splitlines():
        ret = _MEMINFO_FREE_RE.search(line)
        if ret is not None:
            kb = int(ret.group(2))
            free_bytes += kb * 1024
            num_matches += 1
    return free_bytes, num_matches


def physical_free_linux():
    """Return the physical free memory on Linux"""
    with open("/proc/meminfo", encoding="utf-8") as f:
        free_bytes, _ = _parse_meminfo_free(f.read())
    if free_bytes > 0:
        return free_bytes
    raise RuntimeError("unknown")


def physical_free_windows():
    """Return physical free memory on Windows"""

    from ctypes import c_ulong, c_ulonglong, Structure, sizeof, windll, byref

    class MEMORYSTATUSEX(Structure):
        _fields_ = [
            ('dwLength', c_ulong),
            ('dwMemoryLoad', c_ulong),
            ('ullTotalPhys', c_ulonglong),
            ('ullAvailPhys', c_ulonglong),
            ('ullTotalPageFile', c_ulonglong),
            ('ullAvailPageFile', c_ulonglong),
            ('ullTotalVirtual', c_ulonglong),
            ('ullAvailVirtual', c_ulonglong),
            ('ullExtendedVirtual', c_ulonglong),
        ]

    def GlobalMemoryStatusEx():
        x = MEMORYSTATUSEX()
        x.dwLength = sizeof(x)
        windll.kernel32.GlobalMemoryStatusEx(byref(x))
        return x

    z = GlobalMemoryStatusEx()
    return z.ullAvailPhys


def physical_free():
    if IS_LINUX:
        return physical_free_linux()
    if IS_WINDOWS:
        return physical_free_windows()
    if IS_MAC:
        return physical_free_darwin()
    raise RuntimeError('unsupported platform for physical_free()')


def report_free():
    """Report free memory"""
    bytes_free = physical_free()
    bytes_str = FileUtilities.bytes_to_human(bytes_free)
    # TRANSLATORS: The variable is a quantity like 5kB
    logger.debug(_("Physical free memory is %s."),
                 bytes_str)


def wipe_swap_linux(devices, proc_swaps):
    """Shred the Linux swap file and then reinitialize it"""
    if not devices:
        return
    if 0 < count_swap_linux():
        raise RuntimeError('Cannot wipe swap while it is in use')
    errors = []
    for device in devices:
        try:
            _wipe_swap_device(device, proc_swaps)
        except (OSError, RuntimeError) as e:
            # The other devices are still wiped and turned back on
            logger.error('Error wiping swap %s: %s', device, e)
            errors.append(f'{device}: {e}')
    if errors:
        raise RuntimeError(' '.join(errors))


def _read_swap_header(node):
    """Return the start of a swap area, with its version, UUID and label"""
    # pylint: disable-next=protected-access
    fd = FileUtilities._open_nofollow_fd(node, os.O_RDONLY)
    with os.fdopen(fd, 'rb') as f:
        return f.read(4096)


def _swap_header_damaged(node, header):
    """Whether a wipe zeroed the saved header, or only the start of it"""
    try:
        now = _read_swap_header(node)
    except OSError as e:
        logger.error('Error checking the header of swap %s: %s', node, e)
        return False
    zeros = len(now) - len(now.lstrip(b'\0'))
    # Anything else at this path does not match the rest of the header
    return now != header and now[zeros:] == header[zeros:]


def _make_swap(node, uuid, label):
    """Write a swap header with the given UUID and label"""
    # TRANSLATORS: The variable is a device like /dev/sda2
    logger.debug(_("Reinitializing the swap device %s."), node)
    args = [General.resolve_exe('mkswap'), node]
    if uuid:
        args.append("-U")
        args.append(uuid)
    if label:
        args.append("-L")
        args.append(label)
    (rc, _stdout, stderr) = General.run_external(args)
    if 0 != rc:
        raise RuntimeError(stderr.replace("\n", ""))


def _wipe_swap_device(device, proc_swaps):
    """Shred one swap device or file and reinitialize it"""
    # TRANSLATORS: The variable is a device like /dev/sda2
    logger.info(_("Wiping the swap device %s."), device)
    safety_limit_bytes = 29 * 1024 ** 3  # 29 gibibytes
    actual_size_bytes = get_swap_size_linux(device, proc_swaps)
    if actual_size_bytes > safety_limit_bytes:
        raise RuntimeError(
            f'swap device {device} is larger ({actual_size_bytes})'
            f' than expected ({safety_limit_bytes})')
    node = swap_device_node(device)
    _check_swap_file(node)
    uuid = get_swap_uuid(node)
    label = get_swap_label(node)
    header = _read_swap_header(node)
    # overwrite with zeros without truncating the device
    # The kernel bypasses the file system, so a file made with fallocate
    # still looks like a hole after being swapped to
    try:
        wipe_write(node, whole=True).close()
    except BaseException:
        # Also after Ctrl+C: only this process still knows the UUID and label
        if _swap_header_damaged(node, header):
            try:
                _make_swap(node, uuid, label)
            except (OSError, RuntimeError) as e:
                logger.error('Error reinitializing swap %s: %s', node, e)
        raise
    _make_swap(node, uuid, label)


def wipe_memory():
    """Wipe unallocated memory"""
    if not IS_LINUX:
        raise RuntimeError(
            'wipe_memory() requires Linux')
    for name in ('swapon', 'swapoff', 'blkid'):
        cmd = General.resolve_exe(name)
        if not FileUtilities.exe_exists(cmd):
            raise RuntimeError(f"wipe_memory: Command {cmd} not found")
    # cache the file because 'swapoff' changes it
    proc_swaps = get_proc_swaps()
    identities = swap_identities(proc_swaps)
    devices = tuple(identities)
    if devices:
        cmd = General.resolve_exe('mkswap')
        if not FileUtilities.exe_exists(cmd):
            raise RuntimeError(f"wipe_memory: Command {cmd} not found")
    # Turn swap back on also after an error, a partial swapoff or an abort
    try:
        disable_swap_linux(devices)
        yield True  # process GTK+ idle loop
        # TRANSLATORS: The variable is a device like /dev/sda2
        logger.debug(_("Detected these swap devices: %s"), str(devices))
        wipe_swap_linux(devices, proc_swaps)
        yield True
        # Prefer a separate systemd scope so that systemd's unit-level OOM
        # policy cannot kill the parent when the child is OOM-killed. Fall back
        # to a plain fork where systemd-run is unavailable.
        rc = _run_memory_child_systemd_scope()
        if rc is None:
            rc = _run_memory_child_fork()
        if rc not in (0, 9):
            logger.warning(
                _("The child memory-wiping process returned code %d."), rc)
    except BaseException:
        # Keep the original error if swapon fails too
        try:
            enable_swap_linux(proc_swaps, identities)
        except Exception as e:
            logger.error('Error when re-enabling swap: %s', e)
        raise
    enable_swap_linux(proc_swaps, identities)
    yield 0  # how much disk space was recovered
