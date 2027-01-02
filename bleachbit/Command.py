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
Command design pattern implementation for cleaning

Standard clean up commands are Delete, Truncate and Shred. Everything
else is counted as special commands: run any external process, edit
JSON or INI file, delete registry key, edit SQLite3 database, etc.
"""

import errno
import logging
import os
import types
import warnings

from bleachbit import FileUtilities, IS_WINDOWS
from bleachbit.Constant import clean_file_label
from bleachbit.Language import get_text as _

if IS_WINDOWS:
    import bleachbit.Windows
else:
    # pylint: disable-next=redefined-builtin
    from bleachbit.General import WindowsError

logger = logging.getLogger(__name__)


def ret_keep_list(path):
    """Return information that this file matched by keep list"""
    return {
        # TRANSLATORS: This is the label in the log indicating a path
        # was skipped because it matches the keep list
        'label': _('Skip'),
        'n_deleted': 0,
        'n_special': 0,
        'path': path,
        'size': 0}


def _is_missing(error):
    """Return whether a FileNotFoundError says that the file does not exist

    On Windows the same error stands for a share or a drive that cannot
    be reached, where the file may still be.
    """
    # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
    return getattr(error, 'winerror', None) in (None, 2, 3)


def _is_gone(path):
    """Return whether a file that a cleaner found no longer exists

    Ask before changing anything. Afterwards the path can be missing because
    of BleachBit, as when shredding renames the file.
    """
    try:
        os.lstat(FileUtilities.extended_path(path))
    except FileNotFoundError as e:
        if not _is_missing(e):
            return False
        logger.debug('Skipped, no longer exists: %s', path)
        return True
    except OSError:
        # Cannot tell, so let the command report the error
        pass
    return False


class Delete:

    """Delete a single file or directory.  Obey the user
    preference regarding shredding."""

    def __init__(self, path, shred=False, top=None, named=False):
        """Create a Delete instance to delete 'path'

        named: the user gave this path, so it is an error when missing
        """
        self.path = path
        self.shred = shred
        self.top = top
        self.named = named

    def __str__(self):
        return f'Command to {"shred" if self.shred else "delete"} {self.path}'

    def execute(self, really_delete):
        """Make changes and return results"""
        if FileUtilities.whitelisted(self.path):
            yield ret_keep_list(self.path)
            return
        # A directory scan on Windows already read the size
        size = getattr(self.path, 'scan_size', None)
        if size is None:
            try:
                size = FileUtilities.getsize(self.path)
            except FileNotFoundError as e:
                if self.named or not _is_missing(e):
                    # A missing file has a winerror too. Let the worker count it.
                    raise
                logger.debug('Skipped, no longer exists: %s', self.path)
                return
            except PermissionError:
                size = None
            except Exception as e:
                # Handle Windows-specific pywintypes.error
                # pywintypes.error: (5, 'FindFirstFileW', 'Access is denied.')
                # Use a truthy check rather than hasattr(): on Windows every
                # OSError carries a winerror attribute, sometimes None.
                if getattr(e, 'winerror', None):
                    size = None
                else:
                    raise
        elif really_delete and not self.named and _is_gone(self.path):
            return
        ret = {
            # TRANSLATORS: Label in the log indicating a path will be deleted
            # (for previews) or was actually deleted (clean mode).
            'label': _('Delete'),
            'n_deleted': 1,
            'n_special': 0,
            'path': self.path,
            'size': size}
        if really_delete:
            try:
                deleted = FileUtilities.delete(
                    self.path, self.shred, top=self.top)
            # pylint: disable-next=possibly-used-before-assignment
            except WindowsError as e:
                # WindowsError: [Error 32] The process cannot access the file because it is being
                # used by another process: 'C:\\Documents and
                # Settings\\username\\Cookies\\index.dat'
                if not e.winerror == 32:
                    raise

                # pylint: disable-next=possibly-used-before-assignment
                if not bleachbit.Windows.reboot_delete_allowed(self.path):
                    # Another user could redirect the path with a junction
                    # before SYSTEM deletes it at boot. Expected for system
                    # files in use, so not a warning.
                    logger.debug(
                        'Locked file outside the user profile or in a low '
                        'trust folder was not marked for deletion at reboot: '
                        '%s', self.path)
                    ret['label'] = _('Skip')
                    if bleachbit.Windows.untrusted_chain(self.path):
                        ret['message'] = _(
                            # TRANSLATORS: Log entry below a skipped file on
                            # Windows. Sandboxed programs run with restricted
                            # permissions. "It" refers to the file. Marking it
                            # for deletion means scheduling Windows to delete
                            # it the next time the computer starts.
                            'The file is in use. Sandboxed programs can write '
                            'to its folder, so it was not marked for deletion '
                            'at reboot.')
                    else:
                        ret['message'] = _(
                            # TRANSLATORS: Log entry below a skipped file.
                            # The user profile is the current user's home
                            # directory on Windows, e.g. C:\Users\Alex.
                            # Marking a file for deletion means scheduling
                            # Windows to delete it at the next restart.
                            'The file is in use. It is outside your user '
                            'profile, so it was not marked for deletion at '
                            'reboot.')
                    ret['n_deleted'] = 0
                    ret['size'] = 0
                    yield ret
                    return

                # Like delete(), use the \\?\ path so long paths work
                bleachbit.Windows.delete_locked_file(
                    FileUtilities.extended_path(self.path))

                # delete() also shreds when the global option is on
                from bleachbit.Options import options
                if self.shred or options.get('shred'):
                    warnings.warn(
                        # TRANSLATORS: Warning message shown in the progress log.
                        _('At least one file was locked by another process, '
                          'so its contents could not be overwritten. '
                          'It will be marked for deletion upon system reboot.'))
                # TRANSLATORS: Label in the log when the file will be deleted
                # when the system reboots. 'Mark' is a verb.
                ret['label'] = _('Mark for deletion')
            else:
                if not deleted:
                    return
        yield ret


class DeleteAfter(Delete):

    """Delete a dependent file only after its payload has disappeared."""

    def __init__(self, path, payload, top=None):
        super().__init__(path, top=top)
        self.payload = payload

    def execute(self, really_delete):
        if FileUtilities.whitelisted(self.payload):
            yield ret_keep_list(self.path)
            return
        if really_delete:
            try:
                os.lstat(FileUtilities.extended_path(self.payload))
            except FileNotFoundError:
                pass
            else:
                # This also preserves restore information for kept descendants
                # and for payloads whose deletion failed or awaits a reboot.
                return
        try:
            os.lstat(FileUtilities.extended_path(self.path))
        except FileNotFoundError:
            return
        yield from super().execute(really_delete)


class DeleteRecycleBinMetadata(DeleteAfter):

    """Preserve the recycle-bin record until its payload is gone."""


class Fail:

    """Report an action that cannot run, so the Worker counts an error"""

    def __init__(self, message):
        self.message = message

    def __str__(self):
        return self.message

    # pylint: disable-next=unused-argument
    def execute(self, really_delete):
        """Raise in both preview and clean mode"""
        raise RuntimeError(self.message)
        # pylint: disable-next=unreachable
        yield  # a generator like the other commands


class Function:

    """Execute a simple Python function"""

    def __init__(self, path, func, label, preview_func=None, top=None):
        """Initialize a Function command

        Parameters:
            path (str or None): Path to file or None if function doesn't operate on a file
            func (function): Function to execute that takes path or returns size
            label (str): Label for display in the UI
            preview_func (function, optional): Function to call in preview mode

        func takes the path when path is set and no arguments when it is
        None. preview_func always takes no arguments. Both return an integer.
        """
        self.path = path
        self.func = func
        self.top = top
        self.label = label
        self.preview_func = preview_func
        assert isinstance(path, (str, type(None)))
        if not isinstance(func, types.FunctionType):
            raise TypeError(
                f'Expected FunctionType for func but got {type(func)}')
        assert isinstance(label, str)
        if not isinstance(preview_func, (types.FunctionType, type(None))):
            raise TypeError(
                f'Expected FunctionType or None for preview_func but got {type(preview_func)}')

    def __str__(self):
        if self.path:
            return f'Function: {self.label}: {self.path}'
        return f'Function: {self.label}'

    def execute(self, really_delete):
        """Execute the function and return results"""

        # In FreeBSD, sqlite3 is a separate package
        import sqlite3
        if self.path is not None and FileUtilities.whitelisted(self.path):
            yield ret_keep_list(self.path)
            return

        ret = {
            'label': self.label,
            'n_deleted': 0,
            'n_special': 1,
            'path': self.path,
            'size': None}

        if not really_delete and self.preview_func is not None:
            # Preview mode: call preview function to get list of items that would be deleted
            try:
                preview_items = self.preview_func()
                if isinstance(preview_items, int):
                    ret['size'] = preview_items
            except Exception as e:
                logger.warning('Preview function failed: %s', e)
                ret['size'] = 0
        elif really_delete:
            if self.path is None:
                # Function takes no path.  It returns the size.
                func_ret = self.func()
                if isinstance(func_ret, types.GeneratorType):
                    # function returned generator
                    for func_ret in func_ret:
                        if func_ret is True or isinstance(func_ret, tuple):
                            # Return control to GTK idle loop.
                            # If tuple, then display progress.
                            yield func_ret
                # either way, func_ret should be an integer
                assert isinstance(func_ret, int)
                ret['size'] = func_ret
            else:
                if os.path.isdir(self.path):
                    raise RuntimeError(
                        f'Attempting to run file function {self.func.__name__} on directory {self.path}')
                if _is_gone(self.path):
                    return
                # Function takes a path.  We check the size.
                oldsize = FileUtilities.getsize(self.path)
                if self.top is not None:
                    # func opens the path by name
                    FileUtilities.check_below(self.top, self.path)
                path, dir_fd = FileUtilities.stable_path_below(
                    self.top, self.path)
                try:
                    self.func(path)
                except sqlite3.DatabaseError as e:
                    # Firefox version 140 added a collation sequence that
                    # cannot be vacuumed.
                    # https://github.com/bleachbit/bleachbit/issues/1866
                    if 'no such collation sequence' in str(e):
                        logger.debug(str(e))
                        return
                    raise
                finally:
                    if dir_fd is not None:
                        os.close(dir_fd)
                try:
                    newsize = FileUtilities.getsize(self.path)
                except OSError as e:
                    if e.errno == errno.ENOENT:
                        # file does not exist
                        newsize = 0
                    else:
                        raise
                ret['size'] = oldsize - newsize
        yield ret


class ConfigFile:

    """Base for commands that shrink a configuration file in place"""

    def _clean(self, path):
        """Rewrite the file without the targeted content"""
        raise NotImplementedError

    def same_file(self, other):
        """Return whether other edits this file below the same pinned top

        execute() checks the path against one top, so a command pinned
        to another top keeps its own check.
        """
        return other.path == self.path and (
            other.top, getattr(other.top, 'ident', None)) == (
            self.top, getattr(self.top, 'ident', None))

    def execute(self, really_delete):
        """Make changes and return results"""

        if FileUtilities.whitelisted(self.path):
            yield ret_keep_list(self.path)
            return

        ret = {
            'label': clean_file_label(),
            'n_deleted': 0,
            'n_special': 1,
            'path': self.path,
            'size': None}
        if really_delete:
            if _is_gone(self.path):
                return
            oldsize = FileUtilities.getsize(self.path)
            if self.top is not None:
                # _clean() opens the path by name
                FileUtilities.check_below(self.top, self.path)
            path, dir_fd = FileUtilities.stable_path_below(
                self.top, self.path)
            try:
                self._clean(path)
            finally:
                if dir_fd is not None:
                    os.close(dir_fd)
            newsize = FileUtilities.getsize(self.path)
            ret['size'] = oldsize - newsize
        yield ret


class Ini(ConfigFile):

    """Remove sections or parameters from a .ini file"""

    def __init__(self, path, section, parameter, top=None):
        """Create the instance"""
        self.path = path
        self.section = section
        self.parameter = parameter
        self.top = top

    def __str__(self):
        return f'Command to clean .ini path={self.path}, section={self.section}, parameter={self.parameter} '

    def _clean(self, path):
        FileUtilities.clean_ini(path, self.section, self.parameter)


class Json(ConfigFile):

    """Remove keys from a JSON configuration file"""

    def __init__(self, path, address, top=None):
        """Create the instance"""
        self.path = path
        self.addresses = [address]
        self.top = top

    def __str__(self):
        return f'Command to clean JSON file, path={self.path}, addresses={self.addresses} '

    def merge(self, other):
        """Take over the keys of another command for the same file"""
        if not self.same_file(other):
            raise ValueError(
                f'cannot merge {other.path!r} below {other.top!r} '
                f'into {self.path!r} below {self.top!r}')
        self.addresses.extend(other.addresses)

    def _clean(self, path):
        FileUtilities.clean_json(path, self.addresses)


class Shred(Delete):

    """Shred a single file"""

    def __init__(self, path, top=None, named=False):
        """Create an instance to shred 'path'"""
        Delete.__init__(self, path, shred=True, top=top, named=named)

    def __str__(self):
        return f'Command to shred {self.path}'


class Truncate(Delete):

    """Truncate a single file"""

    def __str__(self):
        return f'Command to truncate {self.path}'

    def execute(self, really_delete):
        """Make changes and return results"""

        if FileUtilities.whitelisted(self.path):
            yield ret_keep_list(self.path)
            return
        if _is_gone(self.path):
            return

        ret = {
            # TRANSLATORS: The file will be truncated to 0 bytes in length
            'label': _('Truncate'),
            'n_deleted': 1,
            'n_special': 0,
            'path': self.path,
            'size': FileUtilities.getsize(self.path)}
        if really_delete:
            FileUtilities.truncate_file(self.path, top=self.top)
        yield ret


class Winreg:

    """Clean Windows registry"""

    def __init__(self, keyname, valuename, excludekeys=None):
        """Create the Windows registry cleaner"""
        self.keyname = keyname
        self.valuename = valuename
        self.excludekeys = excludekeys or []

    def __str__(self):
        return f'Command to clean registry, key={self.keyname}, value={self.valuename}'

    def execute(self, really_delete):
        """Execute the Windows registry cleaner"""
        if not IS_WINDOWS:
            return
        if self.valuename:
            _str = f'{self.keyname}<{self.valuename}>'
            ret = bleachbit.Windows.delete_registry_value(self.keyname,
                                                          self.valuename, really_delete)
        else:
            ret = bleachbit.Windows.delete_registry_key(
                self.keyname, really_delete, self.excludekeys)
            _str = self.keyname
        if not ret:
            # Nothing to delete or nothing was deleted.  This return
            # makes the auto-hide feature work nicely.
            return

        ret = {
            # TRANSLATORS: A label of a command to delete a Windows registry key
            'label': _('Delete registry key'),
            'n_deleted': 0,
            'n_special': 1,
            'path': _str,
            'size': 0}

        yield ret
