"""Cross-platform command launcher management."""

import json
import glob
import os
import shlex
import shutil
import sys
import tempfile
import time
from collections import namedtuple

from .errors import CommandConflictError, TransactionError
from .manifest import is_windows_reserved_command


MARKER = 'ENV_PLUGIN_LAUNCHER_V1'
RUNNING_PREFIX = '.env-plugin-launcher-'
RUNNING_SUFFIX = '.running'

# Windows process probe constants, matching the watcher embedded in the helper.
WINDOWS_SYNCHRONIZE = 0x00100000
WINDOWS_ERROR_ACCESS_DENIED = 5
WINDOWS_ERROR_INVALID_PARAMETER = 87
WINDOWS_WAIT_OBJECT_0 = 0x00000000
WINDOWS_WAIT_TIMEOUT = 0x00000102
MAX_PID = 0xFFFFFFFF

# The helper writes a single decimal pid into the marker. Content longer than
# this limit is rejected instead of being parsed from a truncated read.
MARKER_CONTENT_LIMIT = 64

_WINDOWS_KERNEL32 = None

_Marker = namedtuple('_Marker', ('identity', 'content', 'helper_pid', 'parent_pid'))


def _parse_pid(text):
    """Return a usable pid parsed from ``text`` or ``None`` when unusable."""
    text = (text or '').strip()
    if not text or len(text) > 10 or not text.isascii() or not text.isdigit():
        return None
    pid = int(text)
    return pid if 0 < pid <= MAX_PID else None


def _read_marker(path, command):
    """Return what a ``.running`` marker records, or ``None`` when unusable.

    The Windows helper names the marker after its own pid and writes the pid of
    the process that invoked it into the file, so a marker describes two
    processes and both have to be gone before the marker can be treated as
    stale. ``None`` means the marker proves nothing, which covers a foreign
    name, an unparsable pid, an unreadable file and content longer than
    ``MARKER_CONTENT_LIMIT``; callers must then keep waiting.
    """
    name = os.path.basename(path)
    prefix = '%s%s.' % (RUNNING_PREFIX, command)
    if not (name.startswith(prefix) and name.endswith(RUNNING_SUFFIX)):
        return None
    helper_pid = _parse_pid(name[len(prefix):len(name) - len(RUNNING_SUFFIX)])
    if helper_pid is None:
        return None
    try:
        identity = os.stat(path)
        with open(path, 'r', encoding='ascii') as marker:
            content = marker.read(MARKER_CONTENT_LIMIT + 1)
    except (OSError, UnicodeDecodeError):
        return None
    if len(content) > MARKER_CONTENT_LIMIT:
        return None
    parent_pid = _parse_pid(content)
    if parent_pid is None:
        return None
    return _Marker(identity, content, helper_pid, parent_pid)


def _marker_identity(marker):
    """Return the comparable file identity recorded for a marker."""
    identity = marker.identity
    return identity.st_ino, identity.st_dev, identity.st_size, identity.st_mtime_ns


def _marker_processes_are_gone(marker):
    """Return True only when both processes a marker records are provably dead.

    Anything else keeps the marker blocking: a live process, a pid whose state
    cannot be decided, and a marker that could not be read at all.
    """
    if marker is None:
        return False
    if _process_is_alive(marker.helper_pid) is not False:
        return False
    return _process_is_alive(marker.parent_pid) is False


def _windows_kernel32():
    global _WINDOWS_KERNEL32
    if _WINDOWS_KERNEL32 is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        _WINDOWS_KERNEL32 = kernel32
    return _WINDOWS_KERNEL32


def _windows_process_is_alive(pid, kernel32=None, get_last_error=None):
    """Probe a Windows process without terminating or signalling it."""
    if pid is None or pid <= 0 or pid > MAX_PID:
        # ctypes would truncate a larger pid to a DWORD, and OpenProcess
        # reports error 87 for pid 0, which would look exactly like a dead
        # process.
        return None
    if kernel32 is None:
        import ctypes

        kernel32 = _windows_kernel32()
        if get_last_error is None:
            get_last_error = ctypes.get_last_error
    try:
        handle = kernel32.OpenProcess(WINDOWS_SYNCHRONIZE, False, pid)
    except (OSError, OverflowError, ValueError):
        return None
    if not handle:
        error = get_last_error() if get_last_error is not None else 0
        if error == WINDOWS_ERROR_INVALID_PARAMETER:
            return False
        if error == WINDOWS_ERROR_ACCESS_DENIED:
            return True
        return None
    try:
        state = kernel32.WaitForSingleObject(handle, 0)
    finally:
        kernel32.CloseHandle(handle)
    if state == WINDOWS_WAIT_OBJECT_0:
        return False
    if state == WINDOWS_WAIT_TIMEOUT:
        return True
    return None


def _process_is_alive(pid):
    """Return True when the process still runs, False when it is gone and
    None when liveness cannot be decided safely."""
    if pid is None or pid <= 0 or pid > MAX_PID:
        return None
    if os.name == 'nt':
        return _windows_process_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    except (OverflowError, ValueError):
        return None
    return True


class LauncherManager(object):
    def __init__(self, paths, system=None, python_executable=None, dispatcher_module=None, check_host_path=True):
        self.paths = paths
        self.system = (system or ('windows' if os.name == 'nt' else 'posix')).lower()
        self.python_executable = os.path.abspath(python_executable or sys.executable)
        self.check_host_path = check_host_path
        package_dir = os.path.dirname(os.path.abspath(__file__))
        # Source checkouts import ``plugins`` directly; installed wheels expose
        # the same files below the ``env.plugins`` package.
        package_name = __package__ or 'plugins'
        if package_name.startswith('env.'):
            default_dispatcher = 'env.plugins.dispatcher'
            self.module_root = os.path.dirname(os.path.dirname(package_dir))
        else:
            default_dispatcher = 'plugins.dispatcher'
            self.module_root = os.path.dirname(package_dir)
        self.dispatcher_module = dispatcher_module or default_dispatcher

    def path(self, command):
        suffix = '.cmd' if self.system == 'windows' else ''
        return os.path.join(self.paths.launchers, command + suffix)

    def helper_path(self, command):
        return os.path.join(self.paths.launchers, '.env-plugin-launcher-%s.py' % command)

    def exists(self, command):
        return os.path.exists(self.path(command))

    def is_managed(self, command):
        return self._is_managed_file(self.path(command))

    def _is_managed_file(self, path):
        try:
            with open(path, 'rb') as launcher:
                content = launcher.read(1024)
                if content.startswith((b'\xff\xfe', b'\xfe\xff')):
                    try:
                        text = content.decode('utf-16')
                    except UnicodeDecodeError:
                        return False
                else:
                    try:
                        text = content.decode('utf-8')
                    except UnicodeDecodeError:
                        return False
                return MARKER in text
        except OSError:
            return False

    def ensure_available(self, command, owned=False):
        if is_windows_reserved_command(command):
            raise CommandConflictError("launcher name is reserved on Windows: %s" % command)
        path = self.path(command)
        if os.path.exists(path) and not (owned and self.is_managed(command)):
            raise CommandConflictError("launcher path already exists: %s" % path)
        if self.system == 'windows':
            helper = self.helper_path(command)
            if os.path.exists(helper) and not (owned and self._is_managed_file(helper)):
                raise CommandConflictError("launcher helper path already exists: %s" % helper)
        discovered = shutil.which(command) if self.check_host_path else None
        if discovered and os.path.normcase(os.path.abspath(discovered)) != os.path.normcase(os.path.abspath(path)):
            raise CommandConflictError("command already exists on PATH: %s (%s)" % (command, discovered))

    def snapshot(self, commands):
        result = {}
        for command in set(commands):
            paths = [self.path(command)]
            if self.system == 'windows':
                paths.append(self.helper_path(command))
            for path in paths:
                if os.path.exists(path):
                    try:
                        with open(path, 'rb') as launcher:
                            result[path] = (launcher.read(), os.stat(path).st_mode)
                    except OSError as exc:
                        raise TransactionError("cannot snapshot launcher %s: %s" % (path, exc))
                else:
                    result[path] = None
        return result

    def restore(self, snapshot):
        for path, saved in snapshot.items():
            if saved is None:
                try:
                    if os.path.exists(path):
                        os.unlink(path)
                except OSError:
                    pass
                continue
            content, mode = saved
            self._atomic_write(path, content, mode & 0o777)

    def write(self, command):
        self.paths.ensure()
        if self.system == 'windows':
            helper = self.helper_path(command)
            helper_content = self._windows_helper_content(command).encode('ascii')
            self._atomic_write(helper, helper_content, 0o644)
            python_command = self.python_executable
            try:
                python_command.encode('ascii')
            except UnicodeEncodeError:
                python_command = 'python'
            if any(character in python_command for character in ('%', '!')):
                python_command = 'python'
            content = (
                '@"%s" "%%~dp0%s" %%* & rem %s\r\n'
                % (
                    python_command,
                    os.path.basename(helper),
                    MARKER,
                )
            ).encode('ascii')
            mode = 0o644
        else:
            content = (
                '#!/bin/sh\n'
                '# %s\n'
                'ENV_ROOT=%s PYTHONPATH=%s${PYTHONPATH:+:$PYTHONPATH} exec %s -m %s %s "$@"\n'
                % (
                    MARKER,
                    shlex.quote(self.paths.env_root),
                    shlex.quote(self.module_root),
                    shlex.quote(self.python_executable),
                    shlex.quote(self.dispatcher_module),
                    shlex.quote(command),
                )
            ).encode('utf-8')
            mode = 0o755
        self._atomic_write(self.path(command), content, mode)

    def remove(self, command):
        path = self.path(command)
        if not os.path.exists(path):
            return
        if not self.is_managed(command):
            raise TransactionError("refusing to remove unmanaged launcher: %s" % path)
        helper = self.helper_path(command) if self.system == 'windows' else None
        if helper and os.path.exists(helper) and not self._is_managed_file(helper):
            raise TransactionError("refusing to remove unmanaged launcher helper: %s" % helper)
        try:
            if self.system == 'windows':
                self._wait_for_running_command(command)
            if helper and os.path.exists(helper):
                os.unlink(helper)
            os.unlink(path)
        except OSError as exc:
            raise TransactionError("cannot remove launcher %s: %s" % (path, exc))

    def _wait_for_running_command(self, command):
        pattern = os.path.join(self.paths.launchers, '%s%s.*%s' % (RUNNING_PREFIX, command, RUNNING_SUFFIX))
        deadline = time.monotonic() + 10.0
        while True:
            blocked = False
            for marker in glob.glob(pattern):
                if not self._discard_stale_marker(marker, command):
                    blocked = True
            # Rescan after every pass: a marker removed above can be recreated
            # by a new instance, so only an empty rescan ends the wait.
            if not blocked and not glob.glob(pattern):
                return
            if time.monotonic() >= deadline:
                raise TransactionError("cannot remove launcher while it is running: %s" % command)
            time.sleep(0.05)

    def _discard_stale_marker(self, path, command):
        """Delete a marker whose helper and parent processes are both gone.

        The marker is read again right before it is unlinked, because a new
        launcher that reused the pid may have recreated the file in the
        meantime and deleting that marker would hide a running command. A
        marker that changed is kept; this shortens the race window, it cannot
        close it.
        """
        marker = _read_marker(path, command)
        if not _marker_processes_are_gone(marker):
            return False
        current = _read_marker(path, command)
        if current is None or current.content != marker.content:
            return False
        if _marker_identity(current) != _marker_identity(marker):
            return False
        try:
            os.unlink(path)
        except OSError:
            return False
        return True

    def _windows_helper_content(self, command):
        values = {
            'env_root': self.paths.env_root,
            'module_root': self.module_root,
            'python_executable': self.python_executable,
            'dispatcher_module': self.dispatcher_module,
            'command': command,
        }
        watcher = (
            'import ctypes\n'
            'import os\n'
            'import sys\n'
            'import time\n'
            'from ctypes import wintypes\n'
            '\n'
            'parent = int(sys.argv[1])\n'
            'marker = sys.argv[2]\n'
            'kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)\n'
            'kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]\n'
            'kernel32.OpenProcess.restype = wintypes.HANDLE\n'
            'kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]\n'
            'kernel32.WaitForSingleObject.restype = wintypes.DWORD\n'
            'kernel32.CloseHandle.argtypes = [wintypes.HANDLE]\n'
            'kernel32.CloseHandle.restype = wintypes.BOOL\n'
            'handle = kernel32.OpenProcess(0x00100000, False, parent)\n'
            'if handle:\n'
            '    kernel32.WaitForSingleObject(handle, 0xFFFFFFFF)\n'
            '    kernel32.CloseHandle(handle)\n'
            'else:\n'
            '    time.sleep(0.1)\n'
            'try:\n'
            '    os.unlink(marker)\n'
            'except OSError:\n'
            '    pass\n'
        )
        return (
            '# ENV_PLUGIN_LAUNCHER_V1\n'
            'import json\n'
            'import os\n'
            'import subprocess\n'
            'import sys\n'
            '\n'
            'CONFIG = json.loads(%s)\n'
            'WATCHER = %s\n'
            '\n'
            'def main():\n'
            '    environment = os.environ.copy()\n'
            '    environment["ENV_ROOT"] = CONFIG["env_root"]\n'
            '    existing = environment.get("PYTHONPATH")\n'
            '    environment["PYTHONPATH"] = os.pathsep.join(\n'
            '        item for item in (CONFIG["module_root"], existing) if item\n'
            '    )\n'
            '    marker = os.path.join(\n'
            '        os.path.dirname(__file__),\n'
            '        ".env-plugin-launcher-%%s.%%s.running" %% (CONFIG["command"], os.getpid()),\n'
            '    )\n'
            '    with open(marker, "w", encoding="ascii") as output:\n'
            '        output.write(str(os.getppid()))\n'
            '    try:\n'
            '        return subprocess.call(\n'
            '            [CONFIG["python_executable"], "-m", CONFIG["dispatcher_module"], CONFIG["command"]]\n'
            '            + sys.argv[1:],\n'
            '            env=environment,\n'
            '        )\n'
            '    finally:\n'
            '        try:\n'
            '            subprocess.Popen(\n'
            '                [sys.executable, "-c", WATCHER, str(os.getppid()), marker],\n'
            '                close_fds=True,\n'
            '                stdin=subprocess.DEVNULL,\n'
            '                stdout=subprocess.DEVNULL,\n'
            '                stderr=subprocess.DEVNULL,\n'
            '                cwd=os.path.dirname(CONFIG["python_executable"]),\n'
            '                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),\n'
            '            )\n'
            '        except OSError:\n'
            '            try:\n'
            '                os.unlink(marker)\n'
            '            except OSError:\n'
            '                pass\n'
            '\n'
            'if __name__ == "__main__":\n'
            '    sys.exit(main())\n'
        ) % (
            json.dumps(json.dumps(values, ensure_ascii=True), ensure_ascii=True),
            json.dumps(watcher, ensure_ascii=True),
        )

    def _atomic_write(self, path, content, mode):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        descriptor = None
        temporary = None
        try:
            descriptor, temporary = tempfile.mkstemp(prefix='.launcher-', dir=os.path.dirname(path))
            with os.fdopen(descriptor, 'wb') as launcher:
                descriptor = None
                launcher.write(content)
                launcher.flush()
                os.fsync(launcher.fileno())
            os.chmod(temporary, mode)
            os.replace(temporary, path)
            temporary = None
        except OSError as exc:
            raise TransactionError("cannot write launcher %s: %s" % (path, exc))
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
